"""FLOW-04, FLOW-05, FLOW-07 · Reply in the thread after a private preview (0.3, US-04, US-10).

A member opens the reply dialog from a private translation, the bot translates their words into
the customer's language and shows a private preview, and only the member's Send posts the
reply, in their own name, once. Every listener has acknowledged before anything here runs
(REQ-01). The customer sees nothing but that ordinary reply.

How a card is shown or superseded depends on where the answered message is (20.6): outside a
thread the bot replaces the card through the click's response address; in a thread it posts a
new private message and removes the old card, and shows no interim status.
"""

import asyncio
import random
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from slack_translator.domain.action_values import ActionValue
from slack_translator.domain.boundary import channel_is_allowed, membership
from slack_translator.domain.call_context import attempt_scope
from slack_translator.domain.command import parse_command
from slack_translator.domain.detection import Detection
from slack_translator.domain.drafts import (
    MAX_INPUT_CHARS,
    MAX_TRANSLATION_CHARS,
    Draft,
    DraftButton,
    DraftRefusal,
    DraftStore,
    DraftValueError,
    EditMetadata,
    FailureReason,
    NewReplyMetadata,
    input_problem,
    outbound_text,
    parse_metadata,
    reply_targets,
    safe_translation,
    verification_seen,
    with_draft_target,
)
from slack_translator.domain.errors import (
    FailureDetail,
    ModelError,
    ModelErrorCategory,
    ResponseUrlUnusable,
    SlackDeliveryError,
    TokenStoreUnavailable,
)
from slack_translator.domain.languages import ConfiguredLanguage, LanguageCode, candidates_of
from slack_translator.domain.messages import PrivateMessage, ResponseUrl
from slack_translator.domain.ports import (
    Clock,
    LanguageClassifier,
    LanguageSettings,
    MemberDirectory,
    PrivateResponder,
    RefusalReason,
    ServedChannels,
    Telemetry,
    Translator,
    UserTokenStore,
)
from slack_translator.domain.posting import (
    AuthInvalid,
    Permalinks,
    Posted,
    Rejected,
    Unknown,
    UserReplyPoster,
)
from slack_translator.domain.reply_display import (
    Composer,
    DraftPresenter,
    Gone,
    Rejection,
    Status,
)
from slack_translator.domain.retry import retry_pause
from slack_translator.domain.text import clean_for_detection

# REQ-14: the membership and served-channel checks before a dialog opens share this limit.
DIALOG_CHECK_LIMIT: Final = 1.5
# Room beyond TRANSLATOR_TIMEOUT before the action stops waiting for one attempt (REQ-10).
ATTEMPT_MARGIN: Final = 3.0

DraftAction = Literal[
    "send", "send_again", "edit_source", "edit_translation", "cancel", "retry", "verify"
]
SendOutcome = Literal[
    "posted",
    "rejected",
    "unknown",
    "auth_required",
    "stale",
    "busy",
    "unavailable",
    "not_owner",
    "store_error",
    "posting_disabled",
]


class HomeTeam(Protocol):
    """The workspace the bot is installed in, known after `auth.test` (REQ-05)."""

    @property
    def team_id(self) -> str | None: ...


class AuthorizationLinkMaker(Protocol):
    """The part of IF-09 the reply flow uses: the Authorize link of UI-27."""

    def link_for(self, user_id: str, draft_id: str) -> str: ...


@dataclass(frozen=True, slots=True)
class ReplyPolicy:
    allowlist: tuple[str, ...]
    # CR-17: each request reads `languages()` once and keeps that snapshot.
    settings: LanguageSettings
    read_language: LanguageCode
    member_email_domains: frozenset[str]
    translator_timeout: float
    min_confidence: float
    classifier_timeout: float

    def languages(self) -> tuple[ConfiguredLanguage, ...]:
        return self.settings.current().languages


@dataclass(frozen=True, slots=True)
class ReplyOpen:
    """A click on the Reply button of a private translation (`reply_open`)."""

    correlation_id: str
    user_id: str
    team_id: str | None
    trigger_id: str
    response_url: ResponseUrl | None
    value: ActionValue


@dataclass(frozen=True, slots=True)
class DialogSubmission:
    """`view_submission` of `reply_modal`. Every field is untrusted (REQ-17)."""

    correlation_id: str
    user_id: str
    team_id: str | None
    metadata: str
    source_text: str
    target: str | None


@dataclass(frozen=True, slots=True)
class DraftClick:
    """A click on one of a draft's buttons (SLK-03)."""

    correlation_id: str
    action: DraftAction
    user_id: str
    team_id: str | None
    button: DraftButton
    response_url: ResponseUrl | None
    trigger_id: str | None
    channel: str
    card_thread_ts: str | None  # the thread the clicked card sits in, from the payload


@dataclass(frozen=True, slots=True)
class CommandInvocation:
    """`/translate "language" "message"` (FLOW-09). The text is the member's reply."""

    correlation_id: str
    user_id: str
    team_id: str | None
    channel: str
    text: str
    response_url: ResponseUrl | None


@dataclass(frozen=True, slots=True)
class Accepted:
    """The dialog closes; `prepare` runs after the acknowledgement. An edited translation is
    already prepared (`prepared`): there is no model call, only the new preview to show."""

    draft_id: str
    version: int
    first: bool
    prepared: bool = False


@dataclass(frozen=True, slots=True)
class Invalid:
    """The dialog stays open with these field errors (UI-22)."""

    errors: dict[str, str]


@dataclass(frozen=True, slots=True)
class Ignored:
    """Nothing to say: the person is not a verified member, or the input is not ours."""


SubmitResult = Accepted | Invalid | Ignored


class ReplyToDraft:
    def __init__(
        self,
        *,
        policy: ReplyPolicy,
        home: HomeTeam,
        directory: MemberDirectory,
        served: ServedChannels,
        responder: PrivateResponder,
        store: DraftStore,
        tokens: UserTokenStore | None,
        poster: UserReplyPoster,
        permalinks: Permalinks,
        classifier: LanguageClassifier,
        reply_translator: Translator,
        verify_translator: Translator,
        presenter: DraftPresenter,
        telemetry: Telemetry,
        clock: Clock,
        links: AuthorizationLinkMaker | None = None,
        new_id: Callable[[], str] = lambda: secrets.token_urlsafe(16),
        uniform: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._policy = policy
        self._home = home
        self._directory = directory
        self._served = served
        self._responder = responder
        self._store = store
        self._tokens = tokens
        self._poster = poster
        self._permalinks = permalinks
        self._classifier = classifier
        self._reply_translator = reply_translator
        self._verify_translator = verify_translator
        self._presenter = presenter
        self._telemetry = telemetry
        self._clock = clock
        self._links = links
        self._new_id = new_id
        self._uniform = uniform

    def set_links(self, links: AuthorizationLinkMaker) -> None:
        """For `create_app`, once the authorization side is built."""
        self._links = links

    # --- FLOW-04 step 1 · the Reply button ---------------------------------------------------

    async def open_reply(self, request: ReplyOpen) -> None:
        value = request.value
        if not await self._admitted_in_time(
            request.user_id, request.team_id, value.channel, request.correlation_id
        ):
            return
        in_thread = value.thread_root_ts is not None
        metadata = NewReplyMetadata(
            channel=value.channel,
            thread_ts=value.thread_root_ts or value.ts,
            source_ts=value.ts,
            preview_in_thread=in_thread,
        )
        targets = reply_targets(self._policy.languages(), value.script)
        if not targets:
            await self._notify(
                value.channel,
                request.user_id,
                value.thread_root_ts,
                request.response_url,
                self._presenter.notice("no_languages"),
            )
            return
        selected = None
        if value.language is not None:
            selected = next(
                (t.tag for t in targets if t.tag.partition("-")[0] == value.language), None
            )
        view = self._presenter.composer(
            Composer(metadata=metadata, channel=value.channel, targets=targets, selected=selected)
        )
        if not await self._open_dialog(request.trigger_id, view):
            await self._notify(
                value.channel,
                request.user_id,
                value.thread_root_ts,
                request.response_url,
                self._presenter.notice("dialog_not_opened_reply"),
            )

    # --- FLOW-04 step 3 and FLOW-05 Edit original · the dialog submission ----------------------

    async def submit(self, submission: DialogSubmission) -> SubmitResult:
        """Runs inside Slack's 3 seconds: checks, validation and one store call, no waiting on
        a model. A refused or malformed submission closes the dialog and shows nothing."""
        try:
            metadata = parse_metadata(submission.metadata)
        except DraftValueError:
            self._telemetry.internal_error(
                exception_type="InvalidDialogMetadata", correlation_id=submission.correlation_id
            )
            return Ignored()
        kept_target: str | None = None
        if isinstance(metadata, NewReplyMetadata):
            channel = metadata.channel
        else:
            owner = self._store.owner_of(metadata.draft_id)
            if owner is not None and owner != submission.user_id:
                self._refuse("not_owner", submission.correlation_id, None)
                return Ignored()
            current = self._store.get(metadata.draft_id)
            channel = current.channel if isinstance(current, Draft) else None
            kept_target = current.target if isinstance(current, Draft) else None
        if not await self._admitted_in_time(
            submission.user_id, submission.team_id, channel, submission.correlation_id
        ):
            return Ignored()

        problem = input_problem(submission.source_text)
        languages = self._policy.languages()
        allowed = {t.tag for t in reply_targets(languages, "Hans")} | {
            t.tag for t in reply_targets(languages, "Hant")
        }
        if kept_target is not None:
            # An open draft keeps its language after a removal (CR-17).
            allowed.add(kept_target)
        target_missing = submission.target not in allowed
        if problem is not None or target_missing:
            errors = self._presenter.input_errors(source=problem, target_missing=target_missing)
            return Invalid(dict(errors))
        assert submission.target is not None

        if isinstance(metadata, NewReplyMetadata):
            draft = Draft(
                draft_id=self._new_id(),
                version=1,
                state="preparing",
                owner_id=submission.user_id,
                entry="reply",
                channel=metadata.channel,
                thread_ts=metadata.thread_ts,
                source_ts=metadata.source_ts,
                preview_in_thread=metadata.preview_in_thread,
                target=submission.target,
                source_text=submission.source_text,
                source_language=None,
                translated_text=None,
                edited=False,
                verification=None,
                response_url=None,
                touched_at=self._clock.now(),
            )
            self._store.create(draft)
            self._drafts_changed()
            self._trace_draft("created", submission.correlation_id)
            return Accepted(draft.draft_id, 1, first=True)
        return self._accept_edit(submission, metadata)

    async def submit_translation(self, submission: DialogSubmission) -> SubmitResult:
        """FLOW-08 steps 2 and 3 (0.4), inside Slack's 3 seconds. The member's text becomes the
        translation exactly as typed, after REQ-13, with `edited` true. No model call of any
        kind; an earlier verification becomes stale. `source_text` carries the edited text."""
        try:
            metadata = parse_metadata(submission.metadata)
        except DraftValueError:
            metadata = None
        if not isinstance(metadata, EditMetadata):
            self._telemetry.internal_error(
                exception_type="InvalidDialogMetadata", correlation_id=submission.correlation_id
            )
            return Ignored()
        owner = self._store.owner_of(metadata.draft_id)
        if owner is not None and owner != submission.user_id:
            self._refuse("not_owner", submission.correlation_id, None)
            return Ignored()
        current = self._store.get(metadata.draft_id)
        channel = current.channel if isinstance(current, Draft) else None
        if not await self._admitted_in_time(
            submission.user_id, submission.team_id, channel, submission.correlation_id
        ):
            return Ignored()

        problem = input_problem(submission.source_text)
        if problem is not None:
            return Invalid(dict(self._presenter.translation_errors(problem=problem)))
        # From here to `complete` nothing waits: the check and the change are one step.
        current = self._store.get(metadata.draft_id)
        if not isinstance(current, Draft):
            return Invalid(dict(self._presenter.translation_errors(problem=None, dialog="gone")))
        if current.state != "ready" or current.version != metadata.version:
            return Invalid(dict(self._presenter.translation_errors(problem=None, dialog="stale")))
        changed = self._store.begin_change(metadata.draft_id, submission.user_id, metadata.version)
        if isinstance(changed, str):
            dialog: Literal["stale", "gone"] = (
                "gone" if changed in ("missing", "sent", "cancelled") else "stale"
            )
            return Invalid(dict(self._presenter.translation_errors(problem=None, dialog=dialog)))
        self._store.complete(
            changed.draft_id,
            changed.version,
            state="ready",
            translated_text=safe_translation(submission.source_text, changed.source_text),
            edited=True,
        )
        self._trace_draft("changed", submission.correlation_id)
        return Accepted(changed.draft_id, changed.version, first=False, prepared=True)

    async def show_edited(self, draft_id: str, version: int) -> None:
        """The preview of a saved translation edit, superseding the card (20.6)."""
        current = self._store.get(draft_id)
        if not isinstance(current, Draft) or current.version != version:
            return
        self._trace_draft("prepared", None)
        self._telemetry.reply_previewed(
            entry=current.entry,
            outcome="ready",
            target_language=current.target,
            edited=True,
            channel_id=current.channel,
        )
        message = self._presenter.preview(current, thread_link=await self._thread_link(current))
        await self._show_result(current, message, current.response_url, card_removed=False)

    def _accept_edit(self, submission: DialogSubmission, metadata: EditMetadata) -> SubmitResult:
        changed = self._store.begin_change(
            metadata.draft_id,
            submission.user_id,
            metadata.version,
            source_text=submission.source_text,
            target=submission.target,
        )
        if isinstance(changed, str):
            if changed == "not_owner":
                self._refuse("not_owner", submission.correlation_id, None)
                return Ignored()
            dialog = "stale" if changed in ("stale", "busy", "not_ready") else "gone"
            errors = self._presenter.input_errors(source=None, target_missing=False, dialog=dialog)
            return Invalid(dict(errors))
        self._trace_draft("changed", submission.correlation_id)
        return Accepted(changed.draft_id, changed.version, first=False)

    # --- FLOW-09 · /translate (0.4) ------------------------------------------------------------

    async def command(self, invocation: CommandInvocation) -> None:
        """A new top-level draft from the command. Outsiders get nothing; an unserved channel
        gets UI-09; anything that does not parse gets UI-34. Sends nothing until Send."""
        verdict = await self._member(
            invocation.user_id, invocation.team_id, invocation.correlation_id
        )
        if verdict != "member":
            self._refuse(verdict, invocation.correlation_id, invocation.channel, entry="command")
            return
        served = channel_is_allowed(
            invocation.channel, self._policy.allowlist
        ) and await self._served.is_served(invocation.channel)
        if not served:
            self._refuse("channel", invocation.correlation_id, invocation.channel, entry="command")
            await self._notify(
                invocation.channel,
                invocation.user_id,
                None,
                invocation.response_url,
                self._presenter.notice("not_allowed"),
            )
            return
        languages = self._policy.languages()
        parsed = parse_command(invocation.text, languages)
        if isinstance(parsed, str):
            targets = reply_targets(languages, None)
            await self._notify(
                invocation.channel,
                invocation.user_id,
                None,
                invocation.response_url,
                self._presenter.command_help(targets),
            )
            return
        draft = Draft(
            draft_id=self._new_id(),
            version=1,
            state="preparing",
            owner_id=invocation.user_id,
            entry="command",
            channel=invocation.channel,
            thread_ts=None,
            source_ts=None,
            preview_in_thread=False,
            target=parsed.target,
            source_text=parsed.text,
            source_language=None,
            translated_text=None,
            edited=False,
            verification=None,
            response_url=invocation.response_url,
            touched_at=self._clock.now(),
        )
        self._store.create(draft)
        self._drafts_changed()
        self._trace_draft("created", invocation.correlation_id)
        await self.prepare(draft.draft_id, 1, first=True)

    # --- FLOW-04 steps 4 to 6 · translate, check, show ---------------------------------------

    async def prepare(self, draft_id: str, version: int, *, first: bool) -> None:
        """Detect the member's language, translate, record the result for this version and show
        it. A result for an older version is dropped (UI-37). No automatic verification."""
        current = self._store.get(draft_id)
        if not isinstance(current, Draft) or current.version != version:
            return
        url = None if first else current.response_url
        if not first:
            await self._show_status(current, "translating", url)

        language = await self._detect_language(current.source_text)
        translated, failure = await self._translate_reply(current, language, url, first=first)
        state: Literal["ready", "failed"] = "failed" if translated is None else "ready"
        if not self._store.complete(
            draft_id,
            version,
            state=state,
            translated_text=translated,
            edited=False,
            failure=failure,
            source_language=language,
        ):
            return
        self._trace_draft("prepared", None)
        latest = self._store.get(draft_id)
        if not isinstance(latest, Draft):
            return
        self._telemetry.reply_previewed(
            entry=latest.entry,
            outcome=state,
            target_language=latest.target,
            edited=latest.edited,
            channel_id=latest.channel,
        )
        message = self._presenter.preview(latest, thread_link=await self._thread_link(latest))
        if first:
            await self._show_first(latest, message)
        else:
            await self._show_result(latest, message, url, card_removed=latest.preview_in_thread)

    async def _detect_language(self, text: str) -> LanguageCode | None:
        """FLOW-04 step 3: the member's language, when the local classifier is sure of a
        configured one. It is the hint for the reply and the target of a verification."""
        languages = self._policy.languages()
        configured = {lang.code for lang in languages}
        try:
            async with asyncio.timeout(self._policy.classifier_timeout):
                detection: Detection = await self._classifier.detect(
                    clean_for_detection(text), candidates_of(languages)
                )
        except Exception:
            return None
        if detection.language in configured and detection.confidence >= self._policy.min_confidence:
            return LanguageCode(detection.language)
        return None

    async def _translate_reply(
        self, draft: Draft, hint: LanguageCode | None, url: ResponseUrl | None, *, first: bool
    ) -> tuple[str | None, FailureReason | None]:
        """The reply translator with the one retry. Output over 12,000 characters is a failure."""
        note: asyncio.Future[None] | None = None
        try:
            try:
                translated = await self._attempt(
                    self._reply_translator, draft.source_text, draft.target, hint
                )
            except ModelError as error:
                pause = retry_pause(error, self._uniform)
                if pause is None:
                    return None, "error"
                if not first and not draft.preview_in_thread and url is not None:
                    note = asyncio.ensure_future(self._show_status(draft, "error", url))
                await self._clock.sleep(pause)
                with attempt_scope(2):
                    translated = await self._attempt(
                        self._reply_translator, draft.source_text, draft.target, hint
                    )
        except ModelError:
            return None, "error"
        finally:
            if note is not None:
                await asyncio.gather(note, return_exceptions=True)
        if len(translated) > MAX_TRANSLATION_CHARS:
            return None, "too_long"
        return safe_translation(translated, draft.source_text), None

    async def _attempt(
        self, translator: Translator, text: str, target: str, hint: LanguageCode | None
    ) -> str:
        deadline = self._policy.translator_timeout + ATTEMPT_MARGIN
        try:
            async with asyncio.timeout(deadline):
                result = await translator.translate(text, target, hint)
        except TimeoutError:
            raise ModelError(ModelErrorCategory.TIMEOUT, "translate") from None
        if not result.strip():
            raise ModelError(ModelErrorCategory.INVALID_RESPONSE, "translate")
        return result

    # --- FLOW-05 and FLOW-07 · the draft buttons --------------------------------------------

    async def click(self, click: DraftClick) -> None:
        draft = await self._common_steps(click)
        if draft is None:
            return
        handlers: dict[DraftAction, Callable[[DraftClick, Draft], Awaitable[None]]] = {
            "send": self._send,
            "send_again": self._send,
            "edit_source": self._edit_source,
            "edit_translation": self._edit_translation,
            "cancel": self._cancel,
            "retry": self._retry,
            "verify": self._verify,
        }
        await handlers[click.action](click, draft)

    async def _common_steps(self, click: DraftClick) -> Draft | None:
        """Membership, the owner, the draft's existence, the served channel; then remember this
        click's address. Someone else's click gets nothing and is counted (REQ-15)."""
        verdict = await self._member(click.user_id, click.team_id, click.correlation_id)
        if verdict != "member":
            self._refuse(verdict, click.correlation_id, click.channel)
            if click.action in ("send", "send_again"):
                self._send_counted("not_owner" if verdict == "not_owner" else "unavailable", None)
            return None
        draft_id = click.button.draft_id
        owner = self._store.owner_of(draft_id)
        if owner is not None and owner != click.user_id:
            self._refuse("not_owner", click.correlation_id, click.channel)
            if click.action in ("send", "send_again"):
                self._send_counted("not_owner", None)
            return None
        current = self._store.get(draft_id)
        if not isinstance(current, Draft):
            gone: Gone = "expired" if current is None else current
            if click.action in ("send", "send_again"):
                self._send_counted("unavailable", None)
            await self._show_gone(click, gone)
            return None
        if not channel_is_allowed(current.channel, self._policy.allowlist) or not (
            await self._served.is_served(current.channel)
        ):
            self._refuse("channel", click.correlation_id, current.channel)
            await self._show_result(
                current,
                self._presenter.notice("not_allowed"),
                click.response_url,
                card_removed=False,
            )
            return None
        if click.response_url is not None:
            self._store.note_response_url(draft_id, click.response_url)
            current.response_url = click.response_url
        return current

    async def _cancel(self, click: DraftClick, draft: Draft) -> None:
        outcome = self._store.cancel(draft.draft_id, click.user_id)
        if outcome == "cancelled":
            self._drafts_changed()
            self._trace_draft("cancelled", click.correlation_id)
            await self._remove_card(click.response_url)
            return
        if outcome in ("sent",):
            await self._show_gone(click, "sent")
        # busy: the draft is being sent; the outcome card follows and replaces this one.

    async def _edit_translation(self, click: DraftClick, draft: Draft) -> None:
        """FLOW-08 step 1 (0.4): the Edit translation dialog, for a ready draft whose translation
        fits the field. Anything else shows the draft as it is now."""
        if click.trigger_id is None:
            return
        if (
            draft.state != "ready"
            or draft.version != click.button.version
            or len(outbound_text(draft)) > MAX_INPUT_CHARS
        ):
            await self._refresh(click, draft, stale=draft.version != click.button.version)
            return
        if not await self._open_dialog(click.trigger_id, self._presenter.translation_editor(draft)):
            await self._show_result(
                draft,
                self._presenter.notice("dialog_not_opened_translation"),
                click.response_url,
                card_removed=False,
                keep_card=True,
            )

    async def _edit_source(self, click: DraftClick, draft: Draft) -> None:
        if click.trigger_id is None:
            return
        if draft.state in ("preparing", "sending") or draft.version != click.button.version:
            await self._refresh(click, draft, stale=draft.version != click.button.version)
            return
        targets = with_draft_target(
            reply_targets(self._policy.languages(), _script_of(draft.target)), draft.target
        )
        view = self._presenter.composer(
            Composer(
                metadata=EditMetadata(draft.draft_id, draft.version),
                channel=draft.channel,
                targets=targets,
                selected=draft.target,
                source_text=draft.source_text,
                edit=True,
                warn_edited=draft.edited,
                top_level=draft.entry == "command",
            )
        )
        if not await self._open_dialog(click.trigger_id, view):
            await self._show_result(
                draft,
                self._presenter.notice("dialog_not_opened_edit"),
                click.response_url,
                card_removed=False,
                keep_card=True,
            )

    async def _retry(self, click: DraftClick, draft: Draft) -> None:
        if draft.state != "failed" or draft.version != click.button.version:
            await self._refresh(click, draft, stale=draft.version != click.button.version)
            return
        changed = self._store.begin_change(draft.draft_id, click.user_id, click.button.version)
        if isinstance(changed, str):
            await self._answer_refusal(click, changed)
            return
        self._trace_draft("changed", click.correlation_id)
        await self.prepare(changed.draft_id, changed.version, first=False)

    async def _verify(self, click: DraftClick, draft: Draft) -> None:
        """FLOW-10: one translator call per accepted click, no automatic retry (decision 6).
        Send keeps working the whole time; a late result is dropped."""
        if draft.version != click.button.version:
            await self._refresh(click, draft, stale=True)
            return
        started = self._store.begin_verification(
            draft.draft_id, click.user_id, click.button.version
        )
        if isinstance(started, str):
            if started == "busy":
                self._verified("busy", draft, None, click)
            elif started != "not_owner":
                await self._answer_refusal(click, started)
            return
        if not started.preview_in_thread and click.response_url is not None:
            # Outside a thread the card shows "checking", with Send still on it.
            running = self._presenter.preview(started, thread_link=await self._thread_link(started))
            await self._via_url(click.response_url, running, "replace", None)

        language = started.source_language or self._policy.read_language
        text: str | None
        try:
            text = await self._attempt(
                self._verify_translator,
                outbound_text(started),
                str(language),
                _base_language(started.target),
            )
        except ModelError:
            text = None
        if not self._store.complete_verification(started.draft_id, started.version, text):
            self._verified("dropped", started, language, click)
            return
        self._verified("shown" if text is not None else "failed", started, language, click)
        latest = self._store.get(started.draft_id)
        if not isinstance(latest, Draft):
            return
        message = self._presenter.preview(latest, thread_link=await self._thread_link(latest))
        await self._show_result(latest, message, click.response_url, card_removed=False)

    async def _send(self, click: DraftClick, draft: Draft) -> None:
        from_state: Literal["ready", "unknown"] = (
            "unknown" if click.action == "send_again" else "ready"
        )
        if draft.version != click.button.version:
            self._send_decided("stale", click)
            self._send_counted("stale", draft)
            await self._refresh(click, draft, stale=True)
            return
        if draft.state != from_state:
            self._send_decided("busy", click)
            self._send_counted("busy", draft)
            await self._refresh(click, draft, stale=False)
            return

        if self._tokens is None:
            # B-01: posting as a member is not set up (TOKENS_URI unset). Nothing can ever be
            # posted, so this is not a store failure; the preview shows no Send and says so.
            self._send_counted("posting_disabled", draft)
            message = self._presenter.preview(draft, thread_link=await self._thread_link(draft))
            await self._show_result(draft, message, click.response_url, card_removed=False)
            return
        try:
            token = await self._tokens.get(draft.owner_id)
        except TokenStoreUnavailable as error:
            self._trace("token_checked", click.correlation_id, "store_error")
            self._send_counted("store_error", draft, detail=error.detail)
            # The preview, or UI-31 after Send again, stays usable with the notice (UI-29).
            message = self._presenter.preview(
                draft, thread_link=await self._thread_link(draft), permission_unchecked=True
            )
            await self._show_result(draft, message, click.response_url, card_removed=False)
            return
        if token is None:
            self._trace("token_checked", click.correlation_id, "absent")
            self._send_counted("auth_required", draft)
            await self._offer_authorization(draft, click.response_url)
            return
        self._trace("token_checked", click.correlation_id, "present")

        claimed = self._store.claim(draft.draft_id, click.user_id, click.button.version, from_state)
        if isinstance(claimed, str):
            self._send_decided("busy" if claimed == "busy" else "stale", click)
            self._send_counted("busy" if claimed == "busy" else "stale", draft)
            await self._answer_refusal(click, claimed)
            return
        self._send_decided("claimed", click)

        await self._show_status(claimed, "sending", click.response_url)
        outcome = await self._poster.post(token, claimed)
        await self._after_post(click, claimed, outcome)

    async def _after_post(
        self, click: DraftClick, claimed: Draft, outcome: Posted | Rejected | AuthInvalid | Unknown
    ) -> None:
        url = click.response_url
        in_thread = claimed.preview_in_thread
        if isinstance(outcome, Posted):
            self._trace("posted", click.correlation_id, "posted")
            self._store.finish(claimed.draft_id, "sent")
            self._drafts_changed()
            self._send_counted("posted", claimed, message_ts=outcome.ts or None)
            link = (
                await self._permalinks.permalink(claimed.channel, outcome.ts)
                if outcome.ts
                else None
            )
            await self._show_result(
                claimed, self._presenter.sent(claimed, link), url, card_removed=in_thread
            )
            return
        if isinstance(outcome, AuthInvalid):
            self._trace("posted", click.correlation_id, "auth_invalid")
            await self._forget_token(claimed.owner_id)
            self._store.release(claimed.draft_id, "ready")
            self._send_counted("auth_required", claimed, slack_error=outcome.slack_error)
            await self._offer_authorization(claimed, url, card_removed=in_thread)
            return
        if isinstance(outcome, Rejected):
            self._trace("posted", click.correlation_id, "rejected")
            self._store.release(claimed.draft_id, "ready")
            self._send_counted("rejected", claimed, slack_error=outcome.slack_error)
            current = self._store.get(claimed.draft_id)
            if isinstance(current, Draft):
                message = self._presenter.preview(
                    current,
                    thread_link=await self._thread_link(current),
                    rejection=Rejection(outcome.slack_error, outcome.retry_after),
                )
                await self._show_result(current, message, url, card_removed=in_thread)
            return
        self._trace("posted", click.correlation_id, "unknown")
        self._store.release(claimed.draft_id, "unknown")
        self._send_counted("unknown", claimed)
        current = self._store.get(claimed.draft_id)
        if isinstance(current, Draft):
            message = self._presenter.preview(current, thread_link=await self._thread_link(current))
            await self._show_result(current, message, url, card_removed=in_thread)

    async def _offer_authorization(
        self, draft: Draft, url: ResponseUrl | None, *, card_removed: bool = False
    ) -> None:
        """FLOW-06 step 1: UI-27 in place of the preview; the draft stays `ready`."""
        await self._show_result(
            draft,
            self._presenter.authorize(draft, self._link_for(draft)),
            url,
            card_removed=card_removed,
        )

    def _link_for(self, draft: Draft) -> str | None:
        if self._links is None:
            return None
        try:
            return self._links.link_for(draft.owner_id, draft.draft_id)
        except Exception as error:
            self._unexpected(error)
            return None

    async def _forget_token(self, owner: str) -> None:
        if self._tokens is None:
            return
        try:
            await self._tokens.delete(owner)
        except Exception as error:
            self._unexpected(error)
            return
        self._telemetry.token_changed(outcome="deleted", reason="refused_on_send", user_id=owner)

    # --- FLOW-06 step 4.7 · back from authorization -----------------------------------------

    async def after_authorization(self, draft_id: str) -> bool:
        """Show the preview again after the member authorized (FLOW-06 step 4.7). Never posts:
        the member clicks Send again. Uses the address stored with the draft, as the callback has
        none. `True` when the preview was shown again, `False` when the draft is gone or finished.
        """
        current = self._store.get(draft_id)
        if not isinstance(current, Draft):
            return False
        if current.state != "ready":
            return current.state in ("preparing", "sending", "failed", "unknown")
        message = self._presenter.preview(current, thread_link=await self._thread_link(current))
        await self._show_result(current, message, current.response_url, card_removed=False)
        return True

    async def after_save_failure(self, draft_id: str) -> None:
        """UI-28: the token could not be stored. Offer Authorize again, with a fresh link
        because the callback used up the old state, and Cancel. Nothing if the draft is gone."""
        current = self._store.get(draft_id)
        if not isinstance(current, Draft):
            return
        await self._show_result(
            current,
            self._presenter.save_failed(current, self._link_for(current)),
            current.response_url,
            card_removed=False,
        )

    # --- Showing cards (20.6) ----------------------------------------------------------------

    async def _show_first(self, draft: Draft, message: PrivateMessage) -> None:
        """The first preview: `chat.postEphemeral`, in the thread only when the answered message
        was a thread reply (flow step 17)."""
        # FLOW-09 step 3: through the command's response address, as a new private message.
        if (
            draft.entry == "command"
            and draft.response_url is not None
            and await self._via_url(draft.response_url, message, "new", None)
        ):
            return
        thread = draft.thread_ts if draft.preview_in_thread else None
        await self._ephemeral(draft.channel, draft.owner_id, message, thread)

    async def _show_status(self, draft: Draft, status: Status, url: ResponseUrl | None) -> None:
        """Outside a thread, a status replaces the card. In a thread there is no status: the old
        card is removed, which tells the member the click was taken."""
        if url is None:
            return
        if draft.preview_in_thread:
            await self._remove_card(url)
            return
        await self._via_url(url, self._presenter.status(status), "replace", None)

    async def _show_result(
        self,
        draft: Draft,
        message: PrivateMessage,
        url: ResponseUrl | None,
        *,
        card_removed: bool,
        keep_card: bool = False,
    ) -> None:
        """A newer version, a notice or a result.

        Outside a thread: replace the card through the address, else a new private message. In a
        thread: a new private message in the thread, else the address as a new message; then the
        old card is removed unless it is gone already. With `keep_card` the old card stays usable
        everywhere and the message is a new one beside it (UI-37).
        """
        if keep_card and not draft.preview_in_thread:
            await self._ephemeral(draft.channel, draft.owner_id, message, None)
            return
        if not draft.preview_in_thread:
            if url is not None and await self._via_url(url, message, "replace", None):
                return
            await self._ephemeral(draft.channel, draft.owner_id, message, None)
            return
        shown = await self._ephemeral(draft.channel, draft.owner_id, message, draft.thread_ts)
        if not shown and url is not None:
            shown = await self._via_url(url, message, "new", draft.thread_ts)
        if shown and not card_removed and not keep_card:
            await self._remove_card(url)

    async def _refresh(self, click: DraftClick, draft: Draft, *, stale: bool) -> None:
        """FLOW-07 steps 2 and 3: show the draft as it is now; post nothing."""
        if draft.state in ("preparing", "sending"):
            if draft.state == "sending":
                await self._show_status(draft, "sending", click.response_url)
            return
        message = self._presenter.preview(
            draft, thread_link=await self._thread_link(draft), stale_note=stale
        )
        await self._show_result(draft, message, click.response_url, card_removed=False)

    async def _answer_refusal(self, click: DraftClick, refusal: DraftRefusal) -> None:
        if refusal in ("sent", "cancelled", "missing"):
            await self._show_gone(click, "expired" if refusal == "missing" else refusal)
            return
        current = self._store.get(click.button.draft_id)
        if isinstance(current, Draft):
            await self._refresh(click, current, stale=refusal == "stale")

    async def _show_gone(self, click: DraftClick, gone: Gone) -> None:
        """UI-33 for a click on a finished or forgotten draft, where the clicked card is."""
        # A finished draft is remembered with its entry; a forgotten one has none (UI-33).
        entry = self._store.entry_of(click.button.draft_id)
        message = self._presenter.gone(
            gone, entry=entry, in_thread=click.card_thread_ts is not None
        )
        if click.card_thread_ts is None:
            if click.response_url is not None and await self._via_url(
                click.response_url, message, "replace", None
            ):
                return
            await self._ephemeral(click.channel, click.user_id, message, None)
            return
        if await self._ephemeral(click.channel, click.user_id, message, click.card_thread_ts):
            await self._remove_card(click.response_url)

    async def _notify(
        self,
        channel: str,
        user: str,
        thread_ts: str | None,
        url: ResponseUrl | None,
        message: PrivateMessage,
    ) -> None:
        """A new private message that stays (UI-37): in a thread by `chat.postEphemeral` first."""
        if thread_ts is not None:
            if not await self._ephemeral(channel, user, message, thread_ts) and url is not None:
                await self._via_url(url, message, "new", thread_ts)
            return
        if url is not None and await self._via_url(url, message, "new", None):
            return
        await self._ephemeral(channel, user, message, None)

    async def _ephemeral(
        self, channel: str, user: str, message: PrivateMessage, thread_ts: str | None
    ) -> bool:
        try:
            await self._responder.ephemeral(channel, user, message, thread_ts)
            return True
        except SlackDeliveryError:
            return False
        except Exception as error:
            self._unexpected(error)
            return False

    async def _via_url(
        self,
        url: ResponseUrl,
        message: PrivateMessage,
        mode: Literal["new", "replace"],
        thread_ts: str | None,
    ) -> bool:
        try:
            await self._responder.via_response_url(url, message, mode, thread_ts)
            return True
        except (ResponseUrlUnusable, SlackDeliveryError):
            return False
        except Exception as error:
            self._unexpected(error)
            return False

    async def _remove_card(self, url: ResponseUrl | None) -> None:
        if url is None:
            return
        try:
            await self._responder.via_response_url(url, PrivateMessage("", ()), "delete")
        except (ResponseUrlUnusable, SlackDeliveryError):
            pass
        except Exception as error:
            self._unexpected(error)

    async def _open_dialog(self, trigger_id: str, view: dict[str, object]) -> bool:
        try:
            await self._responder.open_modal(trigger_id, view)
            return True
        except SlackDeliveryError:
            return False
        except Exception as error:
            self._unexpected(error)
            return False

    async def _thread_link(self, draft: Draft) -> str | None:
        if draft.thread_ts is None:
            return None
        return await self._permalinks.permalink(draft.channel, draft.thread_ts)

    # --- Admission (REQ-05, REQ-04, REQ-14) ----------------------------------------------------

    async def _admitted_in_time(
        self, user_id: str, team_id: str | None, channel: str | None, correlation_id: str
    ) -> bool:
        """Membership, then the served channel, together within 1.5 seconds; if they do not
        finish, the person is treated as unverified and nothing is shown (REQ-14)."""
        try:
            async with asyncio.timeout(DIALOG_CHECK_LIMIT):
                verdict = await self._member(user_id, team_id, correlation_id)
                if verdict != "member":
                    self._refuse(verdict, correlation_id, channel)
                    return False
                if channel is None:
                    return True
                served = channel_is_allowed(
                    channel, self._policy.allowlist
                ) and await self._served.is_served(channel)
        except TimeoutError:
            self._refuse("unverified", correlation_id, channel)
            return False
        if not served:
            self._refuse("channel", correlation_id, channel)
        return served

    async def _member(
        self, user_id: str, team_id: str | None, correlation_id: str
    ) -> Literal["member"] | RefusalReason:
        home = self._home.team_id
        if home is None:
            return "unverified"
        if team_id is not None and team_id != home:
            return "workspace"
        try:
            facts = await self._directory.user_facts(user_id)
        except Exception as error:
            self._unexpected(error, correlation_id)
            return "unverified"
        return membership(facts, home, self._policy.member_email_domains)

    # --- Telemetry ------------------------------------------------------------------------------

    def _refuse(
        self,
        reason: RefusalReason,
        correlation_id: str,
        channel: str | None,
        *,
        entry: Literal["reply", "command"] = "reply",
    ) -> None:
        self._telemetry.request_refused(
            reason=reason,
            entry=entry,
            correlation_id=correlation_id,
            team_id=None,
            channel_id=channel or "",
        )

    def _send_counted(
        self,
        outcome: SendOutcome,
        draft: Draft | None,
        *,
        message_ts: str | None = None,
        slack_error: str | None = None,
        detail: FailureDetail | None = None,
    ) -> None:
        self._telemetry.reply_send(
            outcome=outcome,
            edited=draft.edited if draft is not None else False,
            verification=verification_seen(draft) if draft is not None else "none",
            entry=draft.entry if draft is not None else "reply",
            channel_id=draft.channel if draft is not None else None,
            user_id=draft.owner_id if draft is not None else None,
            message_ts=message_ts,
            slack_error=slack_error,
            detail=detail,
        )

    def _verified(
        self,
        outcome: Literal["shown", "failed", "dropped", "busy"],
        draft: Draft,
        language: LanguageCode | None,
        click: DraftClick,
    ) -> None:
        self._trace("verified", click.correlation_id, outcome)
        self._telemetry.reply_verified(
            outcome=outcome,
            entry=draft.entry,
            language=language,
            target_language=draft.target,
            edited=draft.edited,
            channel_id=draft.channel,
        )

    def _drafts_changed(self) -> None:
        """MET-15 `translator_drafts_open` (CR-14), after every create and finish."""
        self._telemetry.drafts_open(count=self._store.open_count())

    def _send_decided(self, outcome: str, click: DraftClick) -> None:
        self._trace("send_decided", click.correlation_id, outcome)

    def _trace_draft(self, outcome: str, correlation_id: str | None) -> None:
        self._trace("draft_changed", correlation_id, outcome)

    def _trace(self, step: str, correlation_id: str | None, outcome: str) -> None:
        self._telemetry.trace(
            step,  # type: ignore[arg-type]
            correlation_id=correlation_id,
            entry="reply",
            outcome=outcome,
        )

    def _unexpected(self, error: Exception, correlation_id: str | None = None) -> None:
        self._telemetry.internal_error(
            exception_type=type(error).__name__, correlation_id=correlation_id
        )


def _base_language(target: str) -> LanguageCode:
    return LanguageCode(target.partition("-")[0])


def _script_of(target: str) -> Literal["Hans", "Hant"] | None:
    _, _, script = target.partition("-")
    return "Hant" if script == "Hant" else "Hans" if script == "Hans" else None
