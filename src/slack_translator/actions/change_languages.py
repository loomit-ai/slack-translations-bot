"""FLOW-12 to FLOW-14 · The Home tab: show the languages, and let admins change them (CR-20).

Who sees what (21.8, UI-40): an X3M member who is an admin gets the admin view, any other member
the read-only view. A person the directory definitely places outside X3M (`email_domain`,
`guest`) gets an empty view, so a tab they saw as a member is wiped (D-3); anyone else outside
(`workspace`, `unverified`) gets nothing at all.

Every change looks the person up again, skipping the cache, whatever the view showed (REQ-18).
Results are shown by publishing the acting admin's Home tab again with one notice (UI-47): it is
the only private place the bot can answer outside a channel (FF-02).
"""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal

from slack_translator.actions.translate_message import HomeWorkspace
from slack_translator.domain.boundary import may_edit_languages, membership
from slack_translator.domain.errors import SlackDeliveryError
from slack_translator.domain.home_tab import (
    HomeTab,
    Notice,
    NoticeKind,
    ViewKind,
    check_add,
    parse_code,
    parse_role,
)
from slack_translator.domain.language_settings import ChangeRequest, SettingsState
from slack_translator.domain.languages import SUPPORTED_LANGUAGES, LanguageCode
from slack_translator.domain.messages import UserFacts
from slack_translator.domain.ports import (
    ChangeOutcome,
    HomeTabPublisher,
    LanguageSettings,
    MemberDirectory,
    PrivateResponder,
    RefusalReason,
    SettingsPresenter,
    Telemetry,
)

# D-3: refusals on a complete directory record. Only these wipe the person's Home tab.
DEFINITE_REFUSALS: frozenset[RefusalReason] = frozenset({"email_domain", "guest"})


@dataclass(frozen=True, slots=True)
class SettingsPolicy:
    read_language: LanguageCode
    app_admins: Collection[str]
    member_email_domains: Collection[str]


@dataclass(frozen=True, slots=True)
class AddRejected:
    """UI-45: keep the dialog open with these field errors."""

    errors: dict[str, str]


@dataclass(frozen=True, slots=True)
class AddAccepted:
    """Close the dialog; the save and its notice follow in the background (D-2)."""

    request: ChangeRequest


@dataclass(frozen=True, slots=True)
class _Person:
    verdict: Literal["member"] | RefusalReason
    facts: UserFacts | None
    admin: bool


class ChangeLanguages:
    def __init__(
        self,
        *,
        policy: SettingsPolicy,
        home: HomeWorkspace,
        settings: LanguageSettings,
        directory: MemberDirectory,
        responder: PrivateResponder,
        publisher: HomeTabPublisher,
        presenter: SettingsPresenter,
        telemetry: Telemetry,
    ) -> None:
        self._policy = policy
        self._home = home
        self._settings = settings
        self._directory = directory
        self._responder = responder
        self._publisher = publisher
        self._presenter = presenter
        self._telemetry = telemetry

    # FLOW-12

    async def show(self, user_id: str, *, correlation_id: str) -> None:
        """`app_home_opened` on the Home tab. Cached facts are fine for showing (21.8)."""
        person = await self._person(user_id, fresh=False, correlation_id=correlation_id)
        if person.verdict != "member":
            if person.verdict in DEFINITE_REFUSALS:
                await self._publish(user_id, self._presenter.empty_home(), "empty")
            return
        await self._publish_tab(user_id, admin=person.admin)

    # FLOW-13

    async def open_add(self, user_id: str, trigger_id: str, *, correlation_id: str) -> None:
        """**Add language**: the dialog opens first, while the trigger ID is valid (3 s)."""
        person = await self._member(user_id, fresh=False, correlation_id=correlation_id)
        if person is None:
            return
        if not person.admin:
            await self._publish_tab(user_id, admin=False, notice=Notice("not_admin"))
            return
        await self._open(trigger_id, self._presenter.add_dialog(self._settings.current()))

    async def check_add(
        self, user_id: str, code: object, role: object, *, correlation_id: str
    ) -> AddRejected | AddAccepted | None:
        """The Add dialog's submission, inside Slack's 3 seconds: memory and cached facts only,
        no storage call (D-2). None closes the dialog and does nothing more."""
        person = await self._member(user_id, fresh=False, correlation_id=correlation_id)
        if person is None:
            return None
        if not person.admin:
            return AddRejected(self._presenter.add_errors("not_admin", None))
        parsed_role = parse_role(role)
        if parsed_role is None:
            # Slack requires the field and offers two values: anything else is tampering.
            self._telemetry.internal_error(
                exception_type="InvalidPayload", correlation_id=correlation_id
            )
            return None
        parsed_code = parse_code(code)
        if parsed_code is None:
            return AddRejected(self._presenter.add_errors("unknown_language", None))
        error = check_add(
            self._settings.current(), parsed_code, read_language=self._policy.read_language
        )
        if error is not None:
            return AddRejected(self._presenter.add_errors(error, parsed_code))
        return AddAccepted(ChangeRequest(action="add", code=parsed_code, role=parsed_role))

    # FLOW-14

    async def open_remove(
        self, user_id: str, code: LanguageCode, trigger_id: str, *, correlation_id: str
    ) -> None:
        """**Remove** in a row menu opens UI-46, built from memory. Nothing changes yet (D-1)."""
        person = await self._member(user_id, fresh=False, correlation_id=correlation_id)
        if person is None:
            return
        if not person.admin:
            await self._publish_tab(user_id, admin=False, notice=Notice("not_admin"))
            return
        current = self._settings.current()
        request = ChangeRequest(action="remove", code=code)
        if code not in SUPPORTED_LANGUAGES:
            await self._publish_tab(user_id, admin=True, notice=Notice("not_listed", request))
        elif code == self._policy.read_language:
            await self._publish_tab(user_id, admin=True, notice=Notice("reading_language", request))
        elif all(lang.code != code for lang in current.languages):
            # UI-46: already gone when the dialog would open. No dialog, the unchanged line.
            await self._publish_tab(user_id, admin=True, notice=Notice("unchanged", request))
        else:
            await self._open(trigger_id, self._presenter.remove_dialog(current, code))

    async def change(self, user_id: str, request: ChangeRequest, *, correlation_id: str) -> None:
        """A role change, a submitted Add dialog or a confirmed Remove: fresh admin check, the
        change, then the acting admin's tab with one notice (FLOW-13 step 2, FLOW-14)."""
        person = await self._member(user_id, fresh=True, correlation_id=correlation_id)
        if person is None:
            return
        if not person.admin:
            # REQ-18 / UI-49: nothing changes; the read-only view says why (21.18).
            self._telemetry.settings_changed(
                correlation_id=correlation_id,
                action=request.action,
                language=request.code,
                role=request.role,
                outcome="not_admin",
                attempts=0,
            )
            await self._publish_tab(user_id, admin=False, notice=Notice("not_admin"))
            return
        outcome = await self._settings.change(request, by=user_id, correlation_id=correlation_id)
        state = self._settings.state()
        notice = Notice(_notice_kind(outcome, state), request)
        await self._publish_tab(user_id, admin=True, notice=notice)

    # Helpers

    async def _member(self, user_id: str, *, fresh: bool, correlation_id: str) -> _Person | None:
        """The person when they are an X3M member, else None: an action from outside gets an
        acknowledgement and nothing else (UI-49)."""
        person = await self._person(user_id, fresh=fresh, correlation_id=correlation_id)
        return person if person.verdict == "member" else None

    async def _person(self, user_id: str, *, fresh: bool, correlation_id: str) -> _Person:
        """The member check and the admin rule. A refusal is counted (REQ-05, entry `home`)."""
        facts = await self._directory.user_facts(user_id, fresh=fresh)
        team = self._home.team_id or ""
        verdict = membership(facts, team, self._policy.member_email_domains)
        if verdict != "member":
            self._telemetry.request_refused(
                reason=verdict,
                entry="home",
                correlation_id=correlation_id,
                team_id=facts.team_id if facts is not None else None,
                channel_id=None,
            )
            return _Person(verdict, facts, admin=False)
        admin = may_edit_languages(
            user_id,
            facts,
            self._policy.app_admins,
            home_team_id=team,
            allowed_domains=self._policy.member_email_domains,
        )
        return _Person(verdict, facts, admin)

    async def _publish_tab(
        self, user_id: str, *, admin: bool, notice: Notice | None = None
    ) -> None:
        # One snapshot of the list and its state for the whole view (CR-17).
        tab = HomeTab(
            languages=self._settings.current(),
            state=self._settings.state(),
            admin=admin,
            read_language=self._policy.read_language,
            notice=notice if admin or (notice is not None and notice.kind == "not_admin") else None,
        )
        await self._publish(user_id, self._presenter.home(tab), "admin" if admin else "read_only")

    async def _publish(self, user_id: str, view: dict[str, object], kind: ViewKind) -> None:
        outcome, slack_error = await self._publisher.publish_home(user_id, view)
        self._telemetry.home_published(view=kind, outcome=outcome, slack_error=slack_error)

    async def _open(self, trigger_id: str, view: dict[str, object]) -> None:
        try:
            await self._responder.open_modal(trigger_id, view)
        except SlackDeliveryError:
            # Counted by the gateway (MET-07). An expired trigger leaves the tab as it was.
            return


def _notice_kind(outcome: ChangeOutcome, state: SettingsState) -> NoticeKind:
    if outcome in ("saved", "unchanged", "limit_reached", "reading_language"):
        return outcome
    if outcome in ("conflict", "unavailable"):
        return "not_saved"
    if outcome == "not_editable":
        return "paused" if state.health == "invalid" else "not_set_up"
    return "not_listed"  # unknown_language, not_listed
