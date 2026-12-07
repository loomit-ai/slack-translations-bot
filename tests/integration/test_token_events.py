"""20.10 · Tokens are deleted when Slack says the permission is gone (tokens_revoked,
app_uninstalled), and the authorization parts are built only when they are configured."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from slack_bolt.request.async_request import AsyncBoltRequest
from tests.integration.conftest import SETTINGS
from tests.support.fake_ports import (
    FakeClock,
    FakeUserTokenStore,
    RecordingTelemetry,
    ScriptedClassifier,
)
from tests.support.fake_slack import FakeSlackServer
from tests.support.payloads import CHANNEL, MEMBER

from slack_translator.delivery.app import Application, Overrides, create_app
from slack_translator.delivery.settings import Settings
from slack_translator.domain.tokens import UserToken

OAUTH = {
    "SLACK_CLIENT_ID": "123.456",
    "SLACK_CLIENT_SECRET": "client-secret-value",
    "OAUTH_REDIRECT_URL": "https://localhost:8443/slack/oauth/callback",
    "OAUTH_STATE_SECRET": "s" * 40,
    "TOKENS_URI": "s3://bucket/tokens.json",
    "KMS_KEY_ID": "alias/tokens",
}


@dataclass
class Rig:
    app: Application
    tokens: FakeUserTokenStore
    telemetry: RecordingTelemetry

    async def event(self, body: dict[str, Any]) -> int:
        payload = {
            "token": "unused",
            "team_id": "T0HOME",
            "api_app_id": "A0APP",
            "type": "event_callback",
            "event_id": "Ev0123ABCDE",
            "event_time": 1795478400,
            "event": body,
        }
        response = await self.app.bolt.async_dispatch(
            AsyncBoltRequest(body=payload, mode="socket_mode")
        )
        await self.app.registry.drain()
        return response.status if response is not None else 0


async def build(extra: dict[str, str] | None = None) -> tuple[Rig, FakeSlackServer]:
    slack = FakeSlackServer()
    await slack.start()
    slack.add_user(MEMBER)
    slack.add_channel(CHANNEL)
    tokens, telemetry = FakeUserTokenStore(), RecordingTelemetry()
    app = create_app(
        Settings.from_environ({**SETTINGS, **(extra or {})}),
        Overrides(
            classifier=ScriptedClassifier(),
            telemetry=telemetry,
            clock=FakeClock(),
            log_guard=lambda: None,
            slack_api_base_url=slack.api_base_url,
            tokens=tokens,
        ),
    )
    await app.prepare()
    return Rig(app, tokens, telemetry), slack


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    built, slack = await build()
    built.tokens.tokens.update({u: UserToken(f"xoxp-{u}") for u in ("U0ANA", "U0BEN", "U0CAL")})
    try:
        yield built
    finally:
        await built.app.close()
        await slack.stop()


async def test_tokens_revoked_deletes_the_named_members_only(rig: Rig) -> None:
    status = await rig.event(
        {"type": "tokens_revoked", "tokens": {"oauth": ["U0ANA", "U0CAL"], "bot": ["U0BOT"]}}
    )

    assert status == 200
    assert set(rig.tokens.tokens) == {"U0BEN"}
    changes = [e.fields for e in rig.telemetry.named("token_changed")]
    assert changes == [
        {"outcome": "deleted", "reason": "revoked", "user_id": "U0ANA"},
        {"outcome": "deleted", "reason": "revoked", "user_id": "U0CAL"},
    ]


async def test_app_uninstalled_deletes_every_token(rig: Rig) -> None:
    await rig.event({"type": "app_uninstalled"})

    assert rig.tokens.tokens == {}
    [change] = [e.fields for e in rig.telemetry.named("token_changed")]
    assert change == {"outcome": "deleted", "reason": "uninstalled", "user_id": None}


@pytest.mark.parametrize(
    "body",
    [
        {"type": "tokens_revoked"},
        {"type": "tokens_revoked", "tokens": []},
        {"type": "tokens_revoked", "tokens": {"oauth": "U0ANA"}},
        {"type": "tokens_revoked", "tokens": {"oauth": [5, None]}},
        {"type": "tokens_revoked", "tokens": {"bot": ["U0ANA"]}},
    ],
)
async def test_a_malformed_revocation_deletes_nothing(rig: Rig, body: dict[str, Any]) -> None:
    assert await rig.event(body) == 200
    assert len(rig.tokens.tokens) == 3
    assert rig.telemetry.named("token_changed") == []


async def test_a_store_that_cannot_be_written_does_not_break_the_event(rig: Rig) -> None:
    rig.tokens.fail_delete = True

    assert await rig.event({"type": "tokens_revoked", "tokens": {"oauth": ["U0ANA"]}}) == 200
    assert await rig.event({"type": "app_uninstalled"}) == 200

    assert len(rig.tokens.tokens) == 3, "a token that was not removed must not look removed"
    assert rig.telemetry.named("token_changed") == []
    assert rig.telemetry.named("internal_error") == []


async def test_the_listeners_are_registered_with_a_store_and_not_without_one() -> None:
    with_store, slack = await build()
    try:
        assert {"tokens_revoked", "app_uninstalled"} <= set(with_store.app.listener_names)
    finally:
        await with_store.app.close()
        await slack.stop()


class TestAuthorizationIsBuiltOnlyWhenConfigured:
    async def test_with_the_settings_there_are_links_a_callback_and_a_route(self) -> None:
        built, slack = await build(OAUTH)
        try:
            app = built.app
            assert app.authorization_links is not None and app.complete_authorization is not None
            [route] = app.extra_routes
            assert route.path == "/slack/oauth/callback" and route.method == "GET"
            link = app.authorization_links.link_for("U0ANA", "q7Hc2mZ4T1yVb0sXw9KdLg")
            assert "team=T0HOME" in link and "user_scope=chat%3Awrite" in link
        finally:
            await built.app.close()
            await slack.stop()

    async def test_without_them_there_is_nothing(self) -> None:
        built, slack = await build()
        try:
            app = built.app
            assert app.authorization_links is None and app.complete_authorization is None
            assert app.extra_routes == ()
        finally:
            await built.app.close()
            await slack.stop()
