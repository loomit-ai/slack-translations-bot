"""20.10 with the real app: the store is built from TOKENS_URI and never stops the bot starting."""

import json
import stat
from pathlib import Path

import pytest
from tests.integration.conftest import SETTINGS
from tests.support.fake_ports import FakeClock, RecordingTelemetry, ScriptedClassifier
from tests.support.fake_slack import FakeSlackServer
from tests.support.payloads import CHANNEL, MEMBER

from slack_translator.delivery.app import Application, Overrides, create_app
from slack_translator.delivery.settings import Settings
from slack_translator.domain.errors import TokenStoreUnavailable
from slack_translator.domain.tokens import UserToken
from slack_translator.infrastructure.token_store import ObjectTokenStore

# B-01 L2: TOKENS_URI comes with the four OAuth settings, all or none.
OAUTH = {
    "SLACK_CLIENT_ID": "1111.2222",
    "SLACK_CLIENT_SECRET": "test-client-secret",
    "OAUTH_REDIRECT_URL": "https://localhost:8443/slack/oauth/callback",
    "OAUTH_STATE_SECRET": "s" * 40,
}


async def started(
    tmp_path: Path, content: bytes | None = None
) -> tuple[Application, Path, FakeSlackServer, RecordingTelemetry]:
    path = tmp_path / "tokens.json"
    if content is not None:
        path.write_bytes(content)
    slack = FakeSlackServer()
    await slack.start()
    slack.add_user(MEMBER)
    slack.add_channel(CHANNEL)
    telemetry = RecordingTelemetry()
    app = create_app(
        Settings.from_environ({**SETTINGS, **OAUTH, "TOKENS_URI": f"file://{path}"}),
        Overrides(
            classifier=ScriptedClassifier(),
            telemetry=telemetry,
            clock=FakeClock(),
            log_guard=lambda: None,
            slack_api_base_url=slack.api_base_url,
        ),
    )
    await app.prepare()
    return app, path, slack, telemetry


async def test_the_store_is_built_from_the_address_and_loaded_with_the_home_workspace(
    tmp_path: Path,
) -> None:
    app, path, slack, _ = await started(tmp_path)
    try:
        assert isinstance(app.tokens, ObjectTokenStore)
        await app.tokens.put("U0ANA", UserToken("xoxp-secret"))

        document = json.loads(path.read_text())
        assert document["teamId"] == "T0HOME"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        await app.close()
        await slack.stop()


async def test_tokens_stored_before_a_restart_are_there_after_it(tmp_path: Path) -> None:
    content = json.dumps(
        {
            "schemaVersion": 1,
            "teamId": "T0HOME",
            "tokens": {
                "U0ANA": {
                    "accessToken": "xoxp-secret",
                    "scope": "chat:write",
                    "grantedAt": "2026-11-28T20:10:00Z",
                }
            },
        }
    ).encode()
    app, _, slack, telemetry = await started(tmp_path, content)
    try:
        assert app.tokens is not None
        assert await app.tokens.get("U0ANA") == UserToken("xoxp-secret")
        assert telemetry.named("tokens_stored")[-1].fields["count"] == 1
    finally:
        await app.close()
        await slack.stop()


async def test_an_object_for_another_workspace_does_not_stop_the_bot_and_is_not_overwritten(
    tmp_path: Path,
) -> None:
    content = b'{"schemaVersion":1,"teamId":"T0OTHER","tokens":{}}'
    app, path, slack, _ = await started(tmp_path, content)
    try:
        assert app.tokens is not None
        with pytest.raises(TokenStoreUnavailable):
            await app.tokens.get("U0ANA")
        with pytest.raises(TokenStoreUnavailable):
            await app.tokens.put("U0ANA", UserToken("xoxp-secret"))
        assert path.read_bytes() == content
    finally:
        await app.close()
        await slack.stop()


async def test_without_an_address_there_is_no_token_store(tmp_path: Path) -> None:
    slack = FakeSlackServer()
    await slack.start()
    slack.add_user(MEMBER)
    slack.add_channel(CHANNEL)
    app = create_app(
        Settings.from_environ(SETTINGS),
        Overrides(
            classifier=ScriptedClassifier(),
            telemetry=RecordingTelemetry(),
            clock=FakeClock(),
            log_guard=lambda: None,
            slack_api_base_url=slack.api_base_url,
        ),
    )
    try:
        await app.prepare()
        assert app.tokens is None
    finally:
        await app.close()
        await slack.stop()
