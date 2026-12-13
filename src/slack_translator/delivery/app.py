# pyright: basic
"""ADR-002, ADR-003 · `create_app(settings)` builds everything; nothing happens at import time.

Start order (REQ-11): settings, models, `auth.test`, a membership check of each allowlisted
channel, the tokens and language settings objects (21.6), then connect. `/readyz` turns ready
only after all of it. On SIGTERM the bot stops receiving, gives in-flight work 10 seconds, and
exits 0.
"""

import asyncio
import contextlib
import signal
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

from aiohttp import web
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from slack_translator.actions.change_languages import ChangeLanguages, SettingsPolicy
from slack_translator.actions.classify_message import ClassifyMessage, IntakePolicy
from slack_translator.actions.complete_authorization import CompleteAuthorization
from slack_translator.actions.reply_to_draft import ReplyPolicy, ReplyToDraft
from slack_translator.actions.send_offers import SendOffers
from slack_translator.actions.translate_message import (
    HomeWorkspace,
    TranslateMessage,
    TranslationPolicy,
)
from slack_translator.delivery import adapters
from slack_translator.delivery.background import TaskRegistry
from slack_translator.delivery.http.health import Readiness, build_health_app
from slack_translator.delivery.http.oauth import oauth_routes
from slack_translator.delivery.listeners import home_tab, register_all, reply, token_events
from slack_translator.delivery.listeners.context import ListenerContext
from slack_translator.delivery.settings import Settings
from slack_translator.delivery.views.home_tab import SlackSettingsPresenter
from slack_translator.delivery.views.presenter import SlackReadPresenter
from slack_translator.delivery.views.reply_cards import SlackDraftPresenter
from slack_translator.domain.authorization import AuthorizationLinks
from slack_translator.domain.boundary import channel_is_allowed
from slack_translator.domain.ports import (
    Clock,
    LanguageClassifier,
    LanguageSettings,
    OfferSender,
    ServedChannels,
    Telemetry,
    Translator,
    UserTokenStore,
)
from slack_translator.infrastructure.authorization_links import SignedAuthorizationLinks
from slack_translator.infrastructure.dedupe import DuplicateGuard
from slack_translator.infrastructure.memory_draft_store import MemoryDraftStore
from slack_translator.infrastructure.permalinks import SlackPermalinks
from slack_translator.infrastructure.slack_gateway import SlackGateway
from slack_translator.infrastructure.slack_oauth import SlackOAuth
from slack_translator.infrastructure.system_clock import SystemClock
from slack_translator.infrastructure.telemetry import POSTING_SETTINGS, LogTelemetry
from slack_translator.infrastructure.user_reply_poster import SlackUserReplyPoster, build_client

SLACK_API = "https://slack.com/api/"
EMAIL_SCOPE = "users:read.email"
SHUTDOWN_GRACE = 10.0
# ADR-009: expired draft text is removed from memory within a minute.
DRAFT_SWEEP_INTERVAL = 30.0


@dataclass(frozen=True, slots=True)
class Overrides:
    """Replace adapters, for tests (TS-04) and for pointing at a fake Slack API."""

    classifier: LanguageClassifier | None = None
    translator: Translator | None = None
    telemetry: Telemetry | None = None
    clock: Clock | None = None
    log_guard: Callable[[], None] | None = None
    slack_api_base_url: str = SLACK_API
    tokens: UserTokenStore | None = None
    language_settings: LanguageSettings | None = None


class MissingScope(RuntimeError):
    """The Slack token lacks a scope the bot cannot work without."""


@runtime_checkable
class _Preloadable(Protocol):
    async def preload(self) -> None: ...


@runtime_checkable
class _Startable(Protocol):
    async def start(self, team_id: str) -> None: ...


@runtime_checkable
class _Refreshing(Protocol):
    """Language settings kept in storage (21.6): read before connecting, then refreshed."""

    async def start(self) -> None: ...

    async def refresh_forever(self) -> None: ...


@runtime_checkable
class _Closeable(Protocol):
    async def aclose(self) -> None: ...


class _Authorization:
    """What Bolt needs to authorize a request, known after `auth.test` at startup.

    Handing it over keeps Bolt from calling Slack before the acknowledgement (REQ-01).
    """

    def __init__(self, bot_token: str) -> None:
        self._bot_token = bot_token
        self.result: AuthorizeResult | None = None

    def set(self, team_id: str, bot_id: str | None, bot_user_id: str | None) -> None:
        self.result = AuthorizeResult(
            enterprise_id=None,
            team_id=team_id,
            bot_token=self._bot_token,
            bot_id=bot_id,
            bot_user_id=bot_user_id,
        )


class Application:
    def __init__(
        self,
        settings: Settings,
        bolt: AsyncApp,
        client: AsyncWebClient,
        gateway: SlackGateway,
        home: HomeWorkspace,
        registry: TaskRegistry,
        readiness: Readiness,
        telemetry: Telemetry,
        authorization: _Authorization,
        offers: OfferSender,
        served: ServedChannels,
        listener_names: tuple[str, ...],
        preloads: list[Callable[[], Awaitable[None]]],
        closers: list[Callable[[], Awaitable[None]]],
        log_guard: Callable[[], None],
        tokens: UserTokenStore | None = None,
        authorization_links: AuthorizationLinks | None = None,
        complete_authorization: CompleteAuthorization | None = None,
        extra_routes: Sequence[web.RouteDef] = (),
        reply: ReplyToDraft | None = None,
        drafts: MemoryDraftStore | None = None,
        language_settings: LanguageSettings | None = None,
    ) -> None:
        self.settings = settings
        self.language_settings = language_settings
        self.reply = reply
        self.drafts = drafts
        self.tokens = tokens
        self.authorization_links = authorization_links
        self.complete_authorization = complete_authorization
        self.extra_routes = tuple(extra_routes)
        self.bolt = bolt
        self.registry = registry
        self.readiness = readiness
        self.listener_names = listener_names
        self.offers = offers
        self.served = served
        self._client = client
        self._gateway = gateway
        self._home = home
        self._telemetry = telemetry
        self._authorization = authorization
        self._preloads = preloads
        self._closers = closers
        self._log_guard = log_guard

    async def prepare(self) -> None:
        """Load models, then `auth.test` and the channel checks. Fails if the workspace is unknown.

        Order follows REQ-11.
        """
        for preload in self._preloads:
            await preload()
        auth = await self._client.auth_test()
        self._require_email_scope(auth)
        self._home.team_id = str(auth["team_id"])
        self._home.bot_user_id = auth.get("user_id")
        self._authorization.set(self._home.team_id, auth.get("bot_id"), auth.get("user_id"))
        await self._learn_served_channels()
        if isinstance(self.tokens, _Startable):
            await self.tokens.start(self._home.team_id)
        if isinstance(self.language_settings, _Refreshing):
            # Never fails startup: on any problem the seed serves and the refresh keeps trying.
            await self.language_settings.start()

    @staticmethod
    def _require_email_scope(auth: object) -> None:
        """Without `users:read.email` every lookup lacks the email and every member is refused in
        silence, so the bot does not start (REQ-11). When Slack does not say which scopes the
        token has, it starts anyway and the runtime check still fails closed.
        """
        headers = getattr(auth, "headers", None) or {}
        scopes = {key.lower(): value for key, value in headers.items()}.get("x-oauth-scopes")
        if scopes is not None and EMAIL_SCOPE not in {s.strip() for s in str(scopes).split(",")}:
            raise MissingScope("the bot token lacks the users:read.email scope")

    async def _learn_served_channels(self) -> None:
        """With a list: warn about each listed channel the bot is not in. Without one: ask Slack
        which channels it is in. A failure of that call is counted and is not fatal (CR-11)."""
        if self.settings.channel_allowlist:
            for channel in self.settings.channel_allowlist:
                if await self._bot_is_member(channel):
                    self.served.note_event_from(channel)
                else:
                    self._telemetry.startup_channel_not_member(channel_id=channel)
            return
        try:
            channels = await self._gateway.joined_channels()
        except Exception:
            return
        for channel in channels:
            self.served.note_event_from(channel)
        self._telemetry.startup_serving(channel_count=len(channels))

    def mark_ready(self) -> None:
        """Ready means able to receive: only called once the transport is connected (REQ-11)."""
        self.readiness.ready = True
        self._telemetry.startup_ready()

    async def run(self) -> None:
        self._log_guard()
        await self.prepare()
        registry = getattr(self._telemetry, "registry", None)
        # No access log: the callback's query string carries the code and the state (REQ-18).
        runner = web.AppRunner(
            build_health_app(self.readiness, registry, self.extra_routes), access_log=None
        )
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", self.settings.port).start()
        handler = AsyncSocketModeHandler(
            self.bolt, self.settings.slack_app_token.get_secret_value()
        )
        await handler.connect_async()
        self.readiness.transport_connected = handler.client.is_connected
        self.mark_ready()
        sweeper = asyncio.ensure_future(self._sweep_drafts())
        refresher = (
            asyncio.ensure_future(self.language_settings.refresh_forever())
            if isinstance(self.language_settings, _Refreshing)
            else None
        )

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()

        self.readiness.ready = False
        sweeper.cancel()
        if refresher is not None:
            refresher.cancel()
        await handler.close_async()
        await self.registry.drain(within=SHUTDOWN_GRACE)
        await runner.cleanup()
        await self.close()
        self._telemetry.shutdown()

    async def _sweep_drafts(self) -> None:
        while self.drafts is not None:
            await asyncio.sleep(DRAFT_SWEEP_INTERVAL)
            self.drafts.sweep()
            self._telemetry.drafts_open(count=self.drafts.open_count())

    async def close(self) -> None:
        for closer in self._closers:
            with contextlib.suppress(Exception):
                await closer()

    async def _bot_is_member(self, channel: str) -> bool:
        try:
            info = await self._client.conversations_info(channel=channel)
        except SlackApiError:
            return False
        return bool((info.get("channel") or {}).get("is_member"))


def _log_guard_of(telemetry: Telemetry) -> Callable[[], None]:
    """The third-party log guard (LOG-03). Startup fails if the telemetry cannot provide one."""
    if isinstance(telemetry, LogTelemetry):
        return telemetry.guard_third_party_loggers
    raise TypeError("this telemetry adapter has no log guard; pass Overrides.log_guard")


def create_app(settings: Settings, overrides: Overrides | None = None) -> Application:
    overrides = overrides or Overrides()
    clock = overrides.clock or SystemClock()
    telemetry = overrides.telemetry or adapters.build_telemetry(settings)
    classifier = overrides.classifier or adapters.build_classifier(settings, telemetry, clock)
    translators = (
        adapters.Translators.of(overrides.translator)
        if overrides.translator is not None
        else adapters.build_translators(settings, telemetry, clock)
    )
    tokens = overrides.tokens or adapters.build_token_store(settings, telemetry, clock)
    language_settings = overrides.language_settings or adapters.build_language_settings(
        settings, telemetry, clock
    )
    if settings.settings_uri is None and overrides.language_settings is None:
        # 21.5: one line when the seed serves the whole run. The key's name only.
        telemetry.startup_settings_off()

    client = AsyncWebClient(
        token=settings.slack_bot_token.get_secret_value(),
        base_url=overrides.slack_api_base_url,
        timeout=5,
    )
    gateway = SlackGateway(client, telemetry, clock)

    home = HomeWorkspace()
    policy = TranslationPolicy(
        allowlist=settings.channel_allowlist,
        settings=language_settings,
        read_language=settings.read_language,
        min_confidence=settings.classifier_min_confidence,
        classifier_timeout=settings.classifier_timeout,
        translator_timeout=settings.translator_timeout,
        member_email_domains=settings.member_email_domains,
    )
    presenter = SlackReadPresenter(policy.read_language_name)
    translate_message = TranslateMessage(
        policy=policy,
        home=home,
        classifier=classifier,
        translator=translators.read,
        responder=gateway,
        reader=gateway,
        directory=gateway,
        served=gateway,
        presenter=presenter,
        telemetry=telemetry,
        clock=clock,
    )
    send_offers = SendOffers(
        policy=policy,
        home=home,
        directory=gateway,
        responder=gateway,
        presenter=presenter,
        telemetry=telemetry,
        clock=clock,
    )

    def accept_channel(channel: str) -> bool:
        """Intake's first filter (CR-11): an event proves the bot is in the channel. With a list,
        only its channels are read."""
        if not channel_is_allowed(channel, settings.channel_allowlist):
            return False
        gateway.note_event_from(channel)
        return True

    classify_message = ClassifyMessage(
        policy=IntakePolicy(
            settings=language_settings,
            min_confidence=settings.classifier_min_confidence,
            classifier_timeout=settings.classifier_timeout,
        ),
        classifier=classifier,
        telemetry=telemetry,
        seen=DuplicateGuard(clock),
        offers=send_offers,
        clock=clock,
        is_served=accept_channel,
    )

    registry = TaskRegistry()
    authorization = _Authorization(settings.slack_bot_token.get_secret_value())

    async def authorize() -> AuthorizeResult:
        if authorization.result is None:
            raise RuntimeError("the bot has not finished starting")
        return authorization.result

    bolt = AsyncApp(
        client=client,
        authorize=authorize,
        process_before_response=False,
        request_verification_enabled=False,
    )

    @bolt.error
    async def on_error(error: Exception) -> None:
        telemetry.internal_error(exception_type=type(error).__name__, correlation_id=None)

    links: SignedAuthorizationLinks | None = None
    complete: CompleteAuthorization | None = None
    oauth_paths: list[web.RouteDef] = []
    if tokens is not None and settings.slack_client_id is not None:
        assert settings.slack_client_secret is not None and settings.oauth_redirect_url
        assert settings.oauth_state_secret is not None
        links = SignedAuthorizationLinks(
            client_id=settings.slack_client_id,
            redirect_url=settings.oauth_redirect_url,
            state_secret=settings.oauth_state_secret,
            clock=clock,
            team_id=lambda: home.team_id,
        )
        complete = CompleteAuthorization(
            links=links,
            slack=SlackOAuth(
                client_id=settings.slack_client_id,
                client_secret=settings.slack_client_secret,
                redirect_url=settings.oauth_redirect_url,
                api_base_url=overrides.slack_api_base_url,
            ),
            tokens=tokens,
            directory=gateway,
            home=home,
            allowed_domains=settings.member_email_domains,
            telemetry=telemetry,
        )
        oauth_paths = oauth_routes(complete, urlsplit(settings.oauth_redirect_url).path)

    context = ListenerContext(
        translate_message=translate_message,
        classify_message=classify_message,
        offers=send_offers,
        served=gateway,
        home=home,
        registry=registry,
        telemetry=telemetry,
        clock=clock,
    )
    listener_names = register_all(bolt, context)
    # 0.3 · Reply in the thread (FLOW-04, FLOW-05, FLOW-07, FLOW-10). One adapter serves the
    # reading, reply and verification translations until each gets its own prompt (20.3).
    drafts = MemoryDraftStore(clock.now, settings.draft_ttl)
    reply_to_draft = ReplyToDraft(
        policy=ReplyPolicy(
            allowlist=settings.channel_allowlist,
            settings=language_settings,
            read_language=settings.read_language,
            member_email_domains=settings.member_email_domains,
            translator_timeout=settings.translator_timeout,
            min_confidence=settings.classifier_min_confidence,
            classifier_timeout=settings.classifier_timeout,
        ),
        home=home,
        directory=gateway,
        served=gateway,
        responder=gateway,
        store=drafts,
        tokens=tokens,
        poster=SlackUserReplyPoster(build_client(overrides.slack_api_base_url), telemetry),
        permalinks=SlackPermalinks(client, telemetry),
        classifier=classifier,
        reply_translator=translators.reply,
        verify_translator=translators.verify,
        presenter=SlackDraftPresenter(
            settings.language_seed,
            settings.read_language,
            verify_button=settings.back_translation,
            command=settings.slash_command,
            posting=tokens is not None,
        ),
        telemetry=telemetry,
        clock=clock,
        links=links,
    )
    if tokens is None:
        # B-01: one line at startup when posting as a member is off. Names only, never values.
        telemetry.startup_posting_off(missing=POSTING_SETTINGS)
    if complete is not None:
        complete.after_authorization = reply_to_draft.after_authorization
        complete.after_save_failure = reply_to_draft.after_save_failure
    reply.register(bolt, context, reply_to_draft, settings.slash_command)
    listener_names = (*listener_names, *reply.NAMES, settings.slash_command)
    # 0.5 · The Home tab: the language list for members, changes for admins (FLOW-12 to 14).
    change_languages = ChangeLanguages(
        policy=SettingsPolicy(
            read_language=settings.read_language,
            app_admins=settings.app_admins,
            member_email_domains=settings.member_email_domains,
        ),
        home=home,
        settings=language_settings,
        directory=gateway,
        responder=gateway,
        publisher=gateway,
        presenter=SlackSettingsPresenter(),
        telemetry=telemetry,
    )
    home_tab.register(bolt, context, change_languages)
    listener_names = (*listener_names, *home_tab.NAMES)
    if tokens is not None:
        token_events.register(bolt, tokens=tokens, telemetry=telemetry)
        listener_names = (*listener_names, token_events.REVOKED, token_events.UNINSTALLED)
    log_guard = overrides.log_guard or _log_guard_of(telemetry)
    preloads: list[Callable[[], Awaitable[None]]] = []
    if isinstance(classifier, _Preloadable):
        preloads.append(classifier.preload)
    closers: list[Callable[[], Awaitable[None]]] = [gateway.aclose]
    closers += [c.aclose for c in (classifier, translators.owner) if isinstance(c, _Closeable)]
    return Application(
        settings,
        bolt,
        client,
        gateway,
        home,
        registry,
        Readiness(),
        telemetry,
        authorization,
        send_offers,
        gateway,
        listener_names,
        preloads,
        closers,
        log_guard,
        tokens,
        links,
        complete,
        oauth_paths,
        reply_to_draft,
        drafts,
        language_settings,
    )
