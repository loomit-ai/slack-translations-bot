"""FLOW-06 step 4 · The callback: its order, its checks, and what it does with a bad token."""

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import SecretStr
from tests.support.fake_ports import (
    FakeClock,
    FakeDirectory,
    FakeUserTokenStore,
    RecordingTelemetry,
)

from slack_translator.actions.complete_authorization import CompleteAuthorization
from slack_translator.actions.translate_message import HomeWorkspace
from slack_translator.domain.authorization import OAuthExchangeFailed, OAuthGrant
from slack_translator.domain.messages import UserFacts
from slack_translator.domain.tokens import UserToken
from slack_translator.infrastructure.authorization_links import SignedAuthorizationLinks

ANA = "U0ANA"
DRAFT = "q7Hc2mZ4T1yVb0sXw9KdLg"
SECRET = "xoxp-granted-secret"
MEMBER_FACTS = UserFacts(
    team_id="T0HOME", is_bot=False, deleted=False, is_stranger=False, email_domain="x3mads.com"
)


def grant(**changes: Any) -> OAuthGrant:
    values: dict[str, Any] = {
        "user_id": ANA,
        "team_id": "T0HOME",
        "token": UserToken(SECRET),
        "token_type": "user",
        "scope": ("chat:write",),
    }
    values.update(changes)
    return OAuthGrant(**values)


@dataclass
class FakeSlack:
    result: OAuthGrant | Exception = field(default_factory=grant)
    exchanged: list[str] = field(default_factory=list)
    revoked: list[UserToken] = field(default_factory=list)
    revoke_ok: bool = True

    async def exchange(self, code: str) -> OAuthGrant:
        self.exchanged.append(code)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def revoke(self, token: UserToken) -> bool:
        self.revoked.append(token)
        return self.revoke_ok


@dataclass
class Rig:
    action: CompleteAuthorization
    links: SignedAuthorizationLinks
    slack: FakeSlack
    tokens: FakeUserTokenStore
    telemetry: RecordingTelemetry
    directory: FakeDirectory
    resumed: list[str]
    save_failures: list[str] = field(default_factory=list)

    def state(self, user: str = ANA, draft: str = DRAFT) -> str:
        return parse_qs(urlsplit(self.links.link_for(user, draft)).query)["state"][0]

    def outcomes(self) -> list[tuple[str, str | None]]:
        return [
            (e.fields["outcome"], e.fields["user_id"])
            for e in self.telemetry.named("oauth_finished")
        ]


def make(*, resume: bool | Exception = True, on_save_failure: Exception | None = None) -> Rig:
    clock = FakeClock()
    links = SignedAuthorizationLinks(
        client_id="123.456",
        redirect_url="https://localhost:8443/slack/oauth/callback",
        state_secret=SecretStr("s" * 40),
        clock=clock,
        team_id=lambda: "T0HOME",
    )
    slack, tokens, telemetry = FakeSlack(), FakeUserTokenStore(), RecordingTelemetry()
    directory = FakeDirectory([], {ANA: MEMBER_FACTS})
    home = HomeWorkspace()
    home.team_id = "T0HOME"
    resumed: list[str] = []
    save_failures: list[str] = []

    async def failed_to_save(draft_id: str) -> None:
        save_failures.append(draft_id)
        if on_save_failure is not None:
            raise on_save_failure

    async def after(draft_id: str) -> bool:
        resumed.append(draft_id)
        if isinstance(resume, Exception):
            raise resume
        return resume

    action = CompleteAuthorization(
        links=links,
        slack=slack,
        tokens=tokens,
        directory=directory,
        home=home,
        allowed_domains={"x3mads.com", "loomit.ai"},
        telemetry=telemetry,  # type: ignore[arg-type]
        after_authorization=after,
        after_save_failure=failed_to_save,
    )
    return Rig(action, links, slack, tokens, telemetry, directory, resumed, save_failures)


class TestStateComesFirst:
    @pytest.mark.parametrize("state", [None, "", "garbage", "a.b", "x" * 3000])
    async def test_a_state_that_does_not_verify_costs_nothing(self, state: str | None) -> None:
        r = make()

        page = await r.action.run(state=state, code="code", error=None)

        assert page == "expired"
        assert r.slack.exchanged == [] and r.slack.revoked == [] and r.tokens.calls == []
        assert r.outcomes() == [("bad_state", None)]
        assert r.directory.lookups == []

    async def test_a_state_works_once(self) -> None:
        r = make()
        state = r.state()

        assert await r.action.run(state=state, code="c1", error=None) == "authorized"
        assert await r.action.run(state=state, code="c1", error=None) == "expired"

        assert r.slack.exchanged == ["c1"], "the replay never reached Slack"

    async def test_a_state_from_another_run_is_refused(self) -> None:
        old, new = make(), make()

        page = await new.action.run(state=old.state(), code="c", error=None)

        assert page == "expired" and new.slack.exchanged == []


class TestDeclined:
    async def test_the_member_declining_gives_the_cancelled_page_and_keeps_the_state(self) -> None:
        r = make()
        state = r.state()

        assert await r.action.run(state=state, code=None, error="access_denied") == "cancelled"
        assert r.slack.exchanged == [] and r.tokens.calls == []
        assert r.outcomes() == [("cancelled", ANA)]

        assert await r.action.run(state=state, code="c", error=None) == "authorized"


class TestSuccess:
    async def test_the_token_is_stored_for_the_member_and_the_draft_is_shown_again(self) -> None:
        r = make()

        page = await r.action.run(state=r.state(), code="the-code", error=None)

        assert page == "authorized"
        assert r.tokens.tokens[ANA].reveal() == SECRET
        assert r.slack.exchanged == ["the-code"] and r.slack.revoked == []
        assert r.resumed == [DRAFT]
        [changed] = r.telemetry.named("token_changed")
        assert changed.fields == {"outcome": "stored", "reason": "authorized", "user_id": ANA}
        assert r.outcomes() == [("stored", ANA)]

    async def test_after_the_draft_expired_the_page_says_so(self) -> None:
        r = make(resume=False)

        page = await r.action.run(state=r.state(), code="c", error=None)

        assert page == "authorized_draft_gone"
        assert ANA in r.tokens.tokens, "the permission is kept even if the draft is gone"

    async def test_a_failure_to_show_the_draft_does_not_undo_the_authorization(self) -> None:
        r = make(resume=RuntimeError("boom"))

        page = await r.action.run(state=r.state(), code="c", error=None)

        assert page == "authorized_draft_gone"
        assert ANA in r.tokens.tokens
        assert [e.fields["exception_type"] for e in r.telemetry.named("internal_error")] == [
            "RuntimeError"
        ]

    async def test_without_a_resume_hook_the_page_is_the_plain_success(self) -> None:
        r = make()
        r.action.after_authorization = None

        assert await r.action.run(state=r.state(), code="c", error=None) == "authorized"


class TestRefusedTokens:
    @pytest.mark.parametrize(
        ("changes", "outcome"),
        [
            ({"user_id": "U0OTHER"}, "user_mismatch"),
            ({"team_id": "T0OTHER"}, "team_mismatch"),
            ({"token_type": "bot"}, "exchange_failed"),
            ({"scope": ("channels:read",)}, "exchange_failed"),
            ({"scope": ()}, "exchange_failed"),
        ],
    )
    async def test_a_token_that_fails_a_check_is_revoked_and_never_stored(
        self, changes: dict[str, Any], outcome: str
    ) -> None:
        r = make()
        r.slack.result = grant(**changes)

        page = await r.action.run(state=r.state(), code="c", error=None)

        assert page == "failed"
        assert [t.reveal() for t in r.slack.revoked] == [SECRET]
        assert r.tokens.tokens == {} and r.tokens.calls == []
        assert r.outcomes() == [(outcome, ANA)]
        assert r.telemetry.named("token_changed") == []
        assert r.resumed == []

    @pytest.mark.parametrize(
        "facts",
        [
            UserFacts("T0HOME", False, False, False, "notx3mads.com"),
            UserFacts("T0HOME", False, True, False, "x3mads.com"),
            UserFacts("T0HOME", False, False, True, "x3mads.com"),
            UserFacts("T0OTHER", False, False, False, "x3mads.com"),
            UserFacts("T0HOME", False, False, False, None),
            None,
        ],
    )
    async def test_a_person_who_is_no_longer_a_member_gets_no_stored_token(
        self, facts: UserFacts | None
    ) -> None:
        r = make()
        r.directory.facts = {ANA: facts}

        page = await r.action.run(state=r.state(), code="c", error=None)

        assert page == "failed" and r.tokens.tokens == {}
        assert [t.reveal() for t in r.slack.revoked] == [SECRET]
        assert r.outcomes() == [("not_member", ANA)]

    async def test_a_failed_membership_lookup_fails_closed(self) -> None:
        r = make()
        r.directory.facts = {ANA: RuntimeError("down")}

        page = await r.action.run(state=r.state(), code="c", error=None)

        assert page == "failed" and r.tokens.tokens == {}
        assert r.outcomes() == [("not_member", ANA)]

    async def test_a_revoke_that_fails_changes_nothing_for_the_member(self) -> None:
        r = make()
        r.slack.result = grant(user_id="U0OTHER")
        r.slack.revoke_ok = False

        assert await r.action.run(state=r.state(), code="c", error=None) == "failed"
        assert r.tokens.tokens == {}


class TestExchangeFailures:
    async def test_slack_refusing_the_code_is_a_failure_with_nothing_to_revoke(self) -> None:
        r = make()
        r.slack.result = OAuthExchangeFailed()

        page = await r.action.run(state=r.state(), code="c", error=None)

        assert page == "failed"
        assert r.slack.revoked == [] and r.tokens.calls == []
        assert r.outcomes() == [("exchange_failed", ANA)]

    @pytest.mark.parametrize("code", [None, "", "x" * 513])
    async def test_a_missing_or_absurd_code_never_reaches_slack(self, code: str | None) -> None:
        r = make()

        page = await r.action.run(state=r.state(), code=code, error=None)

        assert page == "failed" and r.slack.exchanged == []
        assert r.outcomes() == [("exchange_failed", ANA)]

    async def test_a_state_whose_code_failed_cannot_be_tried_again(self) -> None:
        r = make()
        state = r.state()
        r.slack.result = OAuthExchangeFailed()
        await r.action.run(state=state, code="c", error=None)

        assert await r.action.run(state=state, code="c2", error=None) == "expired"


class TestTokenStoreFailure:
    async def test_a_token_that_cannot_be_stored_is_revoked_and_the_page_says_failed(self) -> None:
        r = make()
        r.tokens.fail_put = True

        page = await r.action.run(state=r.state(), code="c", error=None)

        assert page == "failed"
        assert [t.reveal() for t in r.slack.revoked] == [SECRET]
        assert r.tokens.tokens == {}
        assert r.outcomes() == [("store_failed", ANA)]
        assert r.telemetry.named("token_changed") == []
        assert r.resumed == []

    async def test_the_member_is_told_in_slack_once_and_only_for_a_save_failure(self) -> None:
        r = make()
        r.tokens.fail_put = True

        await r.action.run(state=r.state(), code="c", error=None)

        assert r.save_failures == [DRAFT]

    @pytest.mark.parametrize("failure", ["mismatch", "declined", "exchange", "bad_state"])
    async def test_no_slack_card_for_the_other_failures(self, failure: str) -> None:
        r = make()
        if failure == "mismatch":
            r.slack.result = grant(user_id="U0OTHER")
        if failure == "exchange":
            r.slack.result = OAuthExchangeFailed()
        state = "garbage" if failure == "bad_state" else r.state()

        await r.action.run(
            state=state, code="c", error="access_denied" if failure == "declined" else None
        )

        assert r.save_failures == [], "the existing Authorize notice stays as it is"

    async def test_a_card_that_cannot_be_posted_does_not_change_the_page(self) -> None:
        r = make(on_save_failure=RuntimeError("slack down"))
        r.tokens.fail_put = True

        page = await r.action.run(state=r.state(), code="c", error=None)

        assert page == "failed"
        assert [t.reveal() for t in r.slack.revoked] == [SECRET]
        assert [e.fields["exception_type"] for e in r.telemetry.named("internal_error")] == [
            "RuntimeError"
        ]


class TestNothingLeaks:
    async def test_no_secret_reaches_telemetry(self) -> None:
        r = make()
        state = r.state()

        await r.action.run(state=state, code="the-code-value", error=None)
        await r.action.run(state=state, code="the-code-value", error=None)

        text = repr(r.telemetry.events)
        assert SECRET not in text and "the-code-value" not in text and state not in text
