"""FLOW-06 steps 4.3 to 4.5 · `oauth.v2.access` and `auth.revoke` against the fake Slack."""

import base64
from collections.abc import AsyncIterator

import pytest
from pydantic import SecretStr
from tests.support.fake_slack import FakeSlackServer

from slack_translator.domain.authorization import OAuthExchangeFailed
from slack_translator.domain.tokens import UserToken
from slack_translator.infrastructure.slack_oauth import SlackOAuth

REDIRECT = "https://localhost:8443/slack/oauth/callback"
CODE = "1234.5678.abcdef"
CLIENT_SECRET = "client-secret-value"
TOKEN = "xoxp-granted-secret"


@pytest.fixture
async def rig() -> AsyncIterator[tuple[SlackOAuth, FakeSlackServer]]:
    slack = FakeSlackServer()
    await slack.start()
    oauth = SlackOAuth(
        client_id="123.456",
        client_secret=SecretStr(CLIENT_SECRET),
        redirect_url=REDIRECT,
        api_base_url=slack.api_base_url,
    )
    yield oauth, slack
    await slack.stop()


async def test_a_good_code_gives_the_member_the_workspace_and_the_token(
    rig: tuple[SlackOAuth, FakeSlackServer],
) -> None:
    oauth, slack = rig
    slack.grant(CODE, user="U0ANA", token=TOKEN, scope="chat:write")

    grant = await oauth.exchange(CODE)

    assert (grant.user_id, grant.team_id, grant.token_type) == ("U0ANA", "T0HOME", "user")
    assert grant.scope == ("chat:write",)
    assert grant.token.reveal() == TOKEN
    [call] = slack.oauth_calls()
    assert call.payload["code"] == CODE and call.payload["redirect_uri"] == REDIRECT
    [basic] = slack.oauth_basic_auth
    assert base64.b64decode(basic.removeprefix("Basic ")).decode() == f"123.456:{CLIENT_SECRET}"


async def test_the_scope_list_is_split_on_commas(rig: tuple[SlackOAuth, FakeSlackServer]) -> None:
    oauth, slack = rig
    slack.grant(CODE, scope="chat:write,channels:history")

    assert (await oauth.exchange(CODE)).scope == ("chat:write", "channels:history")


async def test_an_unknown_code_fails_with_a_fixed_message(
    rig: tuple[SlackOAuth, FakeSlackServer],
) -> None:
    oauth, _ = rig

    with pytest.raises(OAuthExchangeFailed) as raised:
        await oauth.exchange(CODE)

    assert CODE not in str(raised.value) and CLIENT_SECRET not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


@pytest.mark.parametrize(
    "answer",
    [
        {"ok": True},
        {"ok": True, "authed_user": {"id": "U0ANA"}, "team": {"id": "T0HOME"}},
        {"ok": True, "authed_user": "U0ANA", "team": {"id": "T0HOME"}},
        {"ok": False, "error": "invalid_code"},
        {
            "ok": True,
            "authed_user": {"id": "", "access_token": "x", "token_type": "user", "scope": "a"},
            "team": {"id": "T0HOME"},
        },
    ],
)
async def test_an_answer_that_is_not_a_complete_grant_fails(
    rig: tuple[SlackOAuth, FakeSlackServer], answer: dict[str, object]
) -> None:
    oauth, slack = rig
    slack.oauth_codes[CODE] = answer

    with pytest.raises(OAuthExchangeFailed):
        await oauth.exchange(CODE)


async def test_a_server_error_and_a_dropped_connection_fail_without_a_retry(
    rig: tuple[SlackOAuth, FakeSlackServer],
) -> None:
    oauth, slack = rig
    slack.grant(CODE)
    slack.fail_next("oauth.v2.access", "fatal_error", status=500)
    with pytest.raises(OAuthExchangeFailed):
        await oauth.exchange(CODE)
    assert len(slack.oauth_calls()) == 1, "an exchange is never retried"

    slack.drop_next("oauth.v2.access")
    with pytest.raises(OAuthExchangeFailed):
        await oauth.exchange(CODE)
    assert len(slack.oauth_calls()) == 2


async def test_a_slow_answer_gives_up_after_the_limit(
    rig: tuple[SlackOAuth, FakeSlackServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    oauth, slack = rig
    slack.grant(CODE)
    slack.delay_next("oauth.v2.access", 1.0)
    monkeypatch.setattr("slack_translator.infrastructure.slack_oauth.CALL_LIMIT", 0.2)

    with pytest.raises(OAuthExchangeFailed):
        await oauth.exchange(CODE)


async def test_revoke_sends_the_token_as_the_bearer_and_reports_success(
    rig: tuple[SlackOAuth, FakeSlackServer],
) -> None:
    oauth, slack = rig

    assert await oauth.revoke(UserToken(TOKEN)) is True

    assert slack.revoked_tokens == [TOKEN]


async def test_revoke_that_fails_is_reported_not_raised(
    rig: tuple[SlackOAuth, FakeSlackServer],
) -> None:
    oauth, slack = rig
    slack.fail_next("auth.revoke", "invalid_auth")

    assert await oauth.revoke(UserToken(TOKEN)) is False
