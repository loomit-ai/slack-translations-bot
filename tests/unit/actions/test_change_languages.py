"""FLOW-12 to FLOW-14 · who sees which Home tab, and what each settings action does (CR-20)."""

from dataclasses import dataclass, field
from typing import Any

import pytest
from tests.support.fake_ports import RecordingTelemetry

from slack_translator.actions.change_languages import (
    AddAccepted,
    AddRejected,
    ChangeLanguages,
    SettingsPolicy,
)
from slack_translator.actions.translate_message import HomeWorkspace
from slack_translator.domain.errors import SlackDeliveryError
from slack_translator.domain.home_tab import AddError, HomeTab
from slack_translator.domain.language_settings import (
    ChangeRequest,
    LanguageList,
    SettingsState,
)
from slack_translator.domain.languages import (
    SUPPORTED_LANGUAGES,
    ConfiguredLanguage,
    LanguageCode,
)
from slack_translator.domain.messages import UserFacts
from slack_translator.domain.ports import ChangeOutcome, PublishOutcome

HOME = "T0HOME"
ADMIN = "U0ADMIN01"
LEAD = "U0LEAD001"
MEMBER = "U0MEMBER1"
OUTSIDER = "U0OUTSIDE"
CONNECT = "U0CONNECT"
EN = LanguageCode("en")
KO = LanguageCode("ko")
JA = LanguageCode("ja")
CID = "corr-1"


def facts(**overrides: Any) -> UserFacts:
    values: dict[str, Any] = {
        "team_id": HOME,
        "is_bot": False,
        "deleted": False,
        "is_stranger": False,
        "email_domain": "x3mads.com",
    }
    values.update(overrides)
    return UserFacts(**values)


def listed(*pairs: tuple[str, str]) -> LanguageList:
    languages = tuple(
        ConfiguredLanguage(
            LanguageCode(code), SUPPORTED_LANGUAGES[code], "team" if role == "team" else "customer"
        )
        for code, role in pairs
    )
    return LanguageList(languages=languages, updated_by=None, updated_at=None, history=())


class Directory:
    def __init__(self) -> None:
        self.facts: dict[str, UserFacts | None] = {
            ADMIN: facts(is_workspace_admin=True),
            LEAD: facts(),
            MEMBER: facts(),
            OUTSIDER: facts(email_domain="example.com"),
            CONNECT: facts(team_id="T0OTHER", is_stranger=True),
        }
        self.lookups: list[tuple[str, bool]] = []

    async def user_facts(self, user_id: str, *, fresh: bool = False) -> UserFacts | None:
        self.lookups.append((user_id, fresh))
        return self.facts.get(user_id)

    def is_cached(self, user_id: str) -> bool:
        return False

    async def channel_members(self, channel_id: str) -> list[str]:
        return []


@dataclass
class Settings:
    languages: LanguageList = field(
        default_factory=lambda: listed(("en", "team"), ("es", "team"), ("ko", "customer"))
    )
    health: str = "ok"
    outcome: ChangeOutcome = "saved"
    changes: list[tuple[ChangeRequest, str, str | None]] = field(default_factory=list)

    def current(self) -> LanguageList:
        return self.languages

    def state(self) -> SettingsState:
        return SettingsState("stored", self.health)  # type: ignore[arg-type]

    async def change(
        self, request: ChangeRequest, *, by: str, correlation_id: str | None = None
    ) -> ChangeOutcome:
        self.changes.append((request, by, correlation_id))
        return self.outcome


class Responder:
    def __init__(self) -> None:
        self.opened: list[tuple[str, dict[str, object]]] = []
        self.fail = False

    async def via_response_url(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("the Home tab never answers through a response URL")

    async def ephemeral(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("the Home tab never posts in a channel")

    async def open_modal(self, trigger_id: str, view: dict[str, object]) -> None:
        if self.fail:
            raise SlackDeliveryError("expired_trigger_id")
        self.opened.append((trigger_id, view))


class Publisher:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, object]]] = []
        self.answer: tuple[PublishOutcome, str | None] = ("ok", None)

    async def publish_home(
        self, user_id: str, view: dict[str, object]
    ) -> tuple[PublishOutcome, str | None]:
        self.published.append((user_id, view))
        return self.answer


class Presenter:
    """Hands the inputs back, so tests read what the view was built from."""

    def home(self, tab: HomeTab) -> dict[str, object]:
        return {"tab": tab}

    def empty_home(self) -> dict[str, object]:
        return {"empty": True}

    def add_dialog(self, languages: LanguageList) -> dict[str, object]:
        return {"dialog": "add"}

    def remove_dialog(self, languages: LanguageList, code: LanguageCode) -> dict[str, object]:
        return {"dialog": "remove", "code": code}

    def add_errors(self, error: AddError, code: LanguageCode | None) -> dict[str, str]:
        return {"language_pick": f"{error}:{code}"}


@dataclass
class Rig:
    action: ChangeLanguages
    directory: Directory
    settings: Settings
    responder: Responder
    publisher: Publisher
    telemetry: RecordingTelemetry

    def tabs(self, user: str) -> list[HomeTab]:
        return [v["tab"] for u, v in self.publisher.published if u == user and "tab" in v]  # type: ignore[misc]

    def last_tab(self, user: str) -> HomeTab:
        tabs = self.tabs(user)
        assert tabs, f"no Home tab published for {user}"
        return tabs[-1]


@pytest.fixture(name="r")
def rig() -> Rig:
    home = HomeWorkspace()
    home.team_id = HOME
    directory, settings = Directory(), Settings()
    responder, publisher, telemetry = Responder(), Publisher(), RecordingTelemetry()
    action = ChangeLanguages(
        policy=SettingsPolicy(
            read_language=EN, app_admins=frozenset({LEAD}), member_email_domains={"x3mads.com"}
        ),
        home=home,
        settings=settings,
        directory=directory,
        responder=responder,
        publisher=publisher,
        presenter=Presenter(),
        telemetry=telemetry,
    )
    return Rig(action, directory, settings, responder, publisher, telemetry)


class TestShow:
    @pytest.mark.parametrize(("user", "admin"), [(ADMIN, True), (LEAD, True), (MEMBER, False)])
    async def test_members_get_their_view_from_cached_facts(
        self, r: Rig, user: str, admin: bool
    ) -> None:
        await r.action.show(user, correlation_id=CID)

        tab = r.last_tab(user)
        assert tab.admin is admin and tab.notice is None  # a plain open never has a notice
        assert tab.languages is r.settings.languages
        assert r.directory.lookups == [(user, False)]
        assert [e.fields for e in r.telemetry.named("home_published")] == [
            {"view": "admin" if admin else "read_only", "outcome": "ok", "slack_error": None}
        ]

    async def test_a_definite_refusal_gets_the_empty_view(self, r: Rig) -> None:
        await r.action.show(OUTSIDER, correlation_id=CID)

        assert r.publisher.published == [(OUTSIDER, {"empty": True})]
        assert r.telemetry.named("home_published")[0].fields["view"] == "empty"
        (refused,) = r.telemetry.named("request_refused")
        assert refused.fields == {
            "reason": "email_domain", "entry": "home", "correlation_id": CID,
            "team_id": HOME, "channel_id": None,
        }  # fmt: skip

    @pytest.mark.parametrize(
        ("user", "reason"), [(CONNECT, "workspace"), ("U0UNKNOWN", "unverified")]
    )
    async def test_other_refusals_get_nothing(self, r: Rig, user: str, reason: str) -> None:
        await r.action.show(user, correlation_id=CID)

        assert r.publisher.published == []
        assert [e.fields["reason"] for e in r.telemetry.named("request_refused")] == [reason]

    async def test_a_failed_publish_is_logged_with_slack_s_error(self, r: Rig) -> None:
        r.publisher.answer = ("rate_limited", "ratelimited")

        await r.action.show(ADMIN, correlation_id=CID)

        assert r.telemetry.named("home_published")[0].fields == {
            "view": "admin", "outcome": "rate_limited", "slack_error": "ratelimited"
        }  # fmt: skip


class TestAdd:
    async def test_an_admin_gets_the_dialog(self, r: Rig) -> None:
        await r.action.open_add(ADMIN, "trigger-1", correlation_id=CID)

        assert r.responder.opened == [("trigger-1", {"dialog": "add"})]
        assert r.publisher.published == []

    async def test_a_member_gets_the_read_only_view_instead(self, r: Rig) -> None:
        await r.action.open_add(MEMBER, "trigger-1", correlation_id=CID)

        assert r.responder.opened == []
        tab = r.last_tab(MEMBER)
        assert tab.admin is False
        assert tab.notice is not None and tab.notice.kind == "not_admin"

    async def test_an_outsider_gets_nothing(self, r: Rig) -> None:
        await r.action.open_add(OUTSIDER, "trigger-1", correlation_id=CID)

        assert r.responder.opened == [] and r.publisher.published == []
        assert r.telemetry.named("request_refused")

    async def test_an_expired_trigger_is_quiet(self, r: Rig) -> None:
        r.responder.fail = True

        await r.action.open_add(ADMIN, "trigger-1", correlation_id=CID)

        assert r.publisher.published == []

    async def test_a_good_choice_is_accepted_without_storage(self, r: Rig) -> None:
        result = await r.action.check_add(ADMIN, "ja", "team", correlation_id=CID)

        assert result == AddAccepted(ChangeRequest("add", JA, "team"))
        assert r.settings.changes == []
        assert r.directory.lookups == [(ADMIN, False)]

    @pytest.mark.parametrize(
        ("code", "error"),
        [
            ("ko", "already_listed:ko"),
            ("es", "already_listed:es"),
            ("en", "reading_language:en"),
            ("xx", "unknown_language:xx"),
            ("XX", "unknown_language:None"),
            (None, "unknown_language:None"),
        ],
    )
    async def test_refusals_from_memory_keep_the_dialog_open(
        self, r: Rig, code: object, error: str
    ) -> None:
        result = await r.action.check_add(ADMIN, code, "customer", correlation_id=CID)

        assert result == AddRejected({"language_pick": error})
        assert r.settings.changes == []

    async def test_a_cached_non_admin_is_told(self, r: Rig) -> None:
        result = await r.action.check_add(MEMBER, "ja", "customer", correlation_id=CID)

        assert result == AddRejected({"language_pick": "not_admin:None"})

    async def test_an_outsider_s_dialog_closes_with_nothing(self, r: Rig) -> None:
        assert await r.action.check_add(OUTSIDER, "ja", "customer", correlation_id=CID) is None
        assert r.telemetry.named("request_refused")

    async def test_a_tampered_role_is_counted_and_dropped(self, r: Rig) -> None:
        assert await r.action.check_add(ADMIN, "ja", "owner", correlation_id=CID) is None
        assert r.telemetry.named("internal_error")[0].fields["exception_type"] == "InvalidPayload"


class TestRemoveDialog:
    async def test_an_admin_gets_the_dialog_for_a_listed_language(self, r: Rig) -> None:
        await r.action.open_remove(ADMIN, KO, "trigger-1", correlation_id=CID)

        assert r.responder.opened == [("trigger-1", {"dialog": "remove", "code": KO})]
        assert r.settings.changes == []

    @pytest.mark.parametrize(
        ("code", "kind"), [("ja", "unchanged"), ("en", "reading_language"), ("xx", "not_listed")]
    )
    async def test_no_dialog_when_there_is_nothing_to_remove(
        self, r: Rig, code: str, kind: str
    ) -> None:
        await r.action.open_remove(ADMIN, LanguageCode(code), "trigger-1", correlation_id=CID)

        assert r.responder.opened == []
        notice = r.last_tab(ADMIN).notice
        assert notice is not None and notice.kind == kind
        assert notice.request == ChangeRequest("remove", LanguageCode(code))

    async def test_a_member_gets_the_read_only_view(self, r: Rig) -> None:
        await r.action.open_remove(MEMBER, KO, "trigger-1", correlation_id=CID)

        assert r.responder.opened == []
        tab = r.last_tab(MEMBER)
        assert tab.admin is False
        assert tab.notice is not None and tab.notice.kind == "not_admin"

    async def test_an_outsider_gets_nothing(self, r: Rig) -> None:
        await r.action.open_remove(OUTSIDER, KO, "trigger-1", correlation_id=CID)

        assert r.responder.opened == [] and r.publisher.published == []


class TestChange:
    async def test_an_admin_s_change_is_saved_after_a_fresh_lookup(self, r: Rig) -> None:
        request = ChangeRequest("to_team", KO)

        await r.action.change(ADMIN, request, correlation_id=CID)

        assert r.directory.lookups == [(ADMIN, True)]
        assert r.settings.changes == [(request, ADMIN, CID)]
        tab = r.last_tab(ADMIN)
        assert tab.admin and tab.notice is not None
        assert (tab.notice.kind, tab.notice.request) == ("saved", request)

    async def test_a_demoted_admin_changes_nothing_and_gets_the_read_only_view(
        self, r: Rig
    ) -> None:
        r.directory.facts[ADMIN] = facts(is_workspace_admin=False)
        request = ChangeRequest("remove", KO)

        await r.action.change(ADMIN, request, correlation_id=CID)

        assert r.settings.changes == []
        tab = r.last_tab(ADMIN)
        assert tab.admin is False
        assert tab.notice is not None and tab.notice.kind == "not_admin"
        assert r.telemetry.named("settings_changed")[0].fields == {
            "correlation_id": CID, "action": "remove", "language": "ko", "role": None,
            "outcome": "not_admin", "attempts": 0,
        }  # fmt: skip

    async def test_a_failed_fresh_lookup_is_not_an_admin(self, r: Rig) -> None:
        r.directory.facts[ADMIN] = None

        await r.action.change(ADMIN, ChangeRequest("remove", KO), correlation_id=CID)

        assert r.settings.changes == [] and r.publisher.published == []

    async def test_an_outsider_s_action_gets_nothing(self, r: Rig) -> None:
        await r.action.change(OUTSIDER, ChangeRequest("remove", KO), correlation_id=CID)

        assert r.settings.changes == [] and r.publisher.published == []
        assert r.telemetry.named("request_refused")[0].fields["reason"] == "email_domain"

    @pytest.mark.parametrize(
        ("outcome", "health", "kind"),
        [
            ("saved", "ok", "saved"),
            ("unchanged", "ok", "unchanged"),
            ("conflict", "ok", "not_saved"),
            ("unavailable", "unreachable", "not_saved"),
            ("not_editable", "invalid", "paused"),
            ("not_editable", "off", "not_set_up"),
            ("limit_reached", "ok", "limit_reached"),
            ("reading_language", "ok", "reading_language"),
            ("unknown_language", "ok", "not_listed"),
            ("not_listed", "ok", "not_listed"),
        ],
    )
    async def test_every_outcome_has_its_notice(
        self, r: Rig, outcome: ChangeOutcome, health: str, kind: str
    ) -> None:
        r.settings.outcome, r.settings.health = outcome, health

        await r.action.change(ADMIN, ChangeRequest("add", JA, "customer"), correlation_id=CID)

        tab = r.last_tab(ADMIN)
        assert tab.notice is not None and tab.notice.kind == kind
        assert tab.state.health == health
