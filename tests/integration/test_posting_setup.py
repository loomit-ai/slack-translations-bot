"""B-01 · Send in development ended in `store_error` (Federico, 1 Dec 2026).

The real app, through Bolt and the fake Slack, with posting as a member switched off, an empty
or unreadable token file, and LOG_ERROR_DETAIL. Made-up identifiers and text only.
"""

import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from tests.integration.conftest import SETTINGS
from tests.integration.test_reply import KOREAN, REPLY, ReplyHarness, draft_click, preview
from tests.support.fake_ports import (
    FakeClock,
    RecordingTelemetry,
    ScriptedClassifier,
    ScriptedTranslator,
)
from tests.support.fake_slack import FakeSlackServer
from tests.support.payloads import CHANNEL, MEMBER

from slack_translator.delivery.app import Overrides, create_app
from slack_translator.delivery.settings import Settings, config_hints
from slack_translator.domain.detection import Detection
from slack_translator.domain.languages import LanguageCode
from slack_translator.domain.ports import Telemetry
from slack_translator.infrastructure.telemetry import LogTelemetry

OAUTH = {
    "SLACK_CLIENT_ID": "1111.2222",
    "SLACK_CLIENT_SECRET": "test-client-secret",
    "OAUTH_REDIRECT_URL": "https://localhost:8443/slack/oauth/callback",
    "OAUTH_STATE_SECRET": "s" * 40,
}
DETAIL_FIELDS = ("component", "backend", "object_exists")
POSTING_OFF_TEXT = (
    "Sending from this preview is turned off. To post your message, copy the translation under "
    "“Message to send” and send it in the conversation shown below."
)


async def harness(environ: Mapping[str, str], telemetry: Telemetry | None = None) -> ReplyHarness:
    slack = FakeSlackServer()
    await slack.start()
    slack.add_user(MEMBER)
    slack.add_channel(CHANNEL, is_member=True)
    recording = RecordingTelemetry()
    classifier = ScriptedClassifier(Detection(LanguageCode("en"), 0.95))
    translator = ScriptedTranslator(KOREAN)
    app = create_app(
        Settings.from_environ({**SETTINGS, **environ}),
        Overrides(
            classifier=classifier,
            translator=translator,
            telemetry=telemetry or recording,
            clock=FakeClock(),
            log_guard=lambda: None,
            slack_api_base_url=slack.api_base_url,
        ),
    )
    await app.prepare()
    return ReplyHarness(app, slack, classifier, translator, recording, FakeClock(), [])


@pytest.fixture(name="stop")
async def stopper() -> AsyncIterator[list[ReplyHarness]]:
    started: list[ReplyHarness] = []
    yield started
    for r in started:
        await r.app.close()
        await r.slack.stop()


def action_ids(message: dict[str, Any]) -> list[str]:
    return [
        element["action_id"]
        for block in message.get("blocks", [])
        if block["type"] == "actions"
        for element in block["elements"]
    ]


def sends(r: ReplyHarness) -> list[Any]:
    return [e.fields["outcome"] for e in r.telemetry.named("reply_send")]


# --- Cause 1 · posting as a member is not set up (TOKENS_URI unset) ---------------------------


async def test_without_a_token_store_the_preview_has_no_send_and_says_posting_is_off(
    stop: list[ReplyHarness],
) -> None:
    r = await harness({})
    stop.append(r)

    await preview(r)

    shown = r.ephemerals()[-1]
    assert "draft_send" not in action_ids(shown)
    assert POSTING_OFF_TEXT in shown["text"]
    assert any(b.get("text", {}).get("text") == POSTING_OFF_TEXT for b in shown.get("blocks", []))
    assert f"Message to send · Korean\n{KOREAN}" in shown["text"]


async def test_a_send_click_without_a_token_store_is_posting_disabled_not_store_error(
    stop: list[ReplyHarness],
) -> None:
    r = await harness({})
    stop.append(r)
    draft = await preview(r)

    await r.deliver_and_settle(draft_click(r, "draft_send", draft))

    assert sends(r) == ["posting_disabled"]
    assert r.slack.member_posts() == []
    shown = r.ephemerals()[-1]
    assert POSTING_OFF_TEXT in shown["text"]
    assert any(b.get("text", {}).get("text") == POSTING_OFF_TEXT for b in shown.get("blocks", []))
    assert "draft_send" not in action_ids(shown)


async def test_startup_says_posting_as_a_member_is_off_and_names_the_missing_settings(
    stop: list[ReplyHarness],
) -> None:
    r = await harness({})
    stop.append(r)

    (line,) = r.telemetry.named("startup_posting_off")
    assert line.fields == {
        "missing": (
            "TOKENS_URI",
            "SLACK_CLIENT_ID",
            "SLACK_CLIENT_SECRET",
            "OAUTH_REDIRECT_URL",
            "OAUTH_STATE_SECRET",
        ),
    }


def test_a_token_store_without_the_oauth_settings_is_refused_at_startup(tmp_path: Path) -> None:
    """B-01 L2: all or none. TOKENS_URI alone would leave members unable to ever authorize."""
    with pytest.raises(ValidationError) as caught:
        Settings.from_environ({**SETTINGS, "TOKENS_URI": f"file://{tmp_path / 'tokens.json'}"})

    (hint,) = config_hints(caught.value)
    assert hint.endswith("missing: " + ", ".join(OAUTH))
    assert str(tmp_path) not in hint


async def test_startup_says_nothing_when_posting_is_fully_set_up(
    tmp_path: Path, stop: list[ReplyHarness]
) -> None:
    r = await harness({"TOKENS_URI": f"file://{tmp_path / 'tokens.json'}", **OAUTH})
    stop.append(r)

    assert r.telemetry.named("startup_posting_off") == []


async def test_the_startup_line_carries_setting_names_and_never_values(
    stop: list[ReplyHarness],
) -> None:
    lines: list[str] = []
    telemetry = LogTelemetry(app_env="development", version="test", sink=lines.append)
    r = await harness({}, telemetry)
    stop.append(r)

    (line,) = [json.loads(x) for x in lines if '"startup.posting_off"' in x]
    assert line["level"] == "WARNING"
    assert line["missing_settings"] == ["TOKENS_URI", *OAUTH]
    assert "outcome" not in line


# --- Cause 2 · an empty token file ------------------------------------------------------------


async def test_an_empty_token_file_is_an_empty_store_so_send_offers_authorization(
    tmp_path: Path, stop: list[ReplyHarness]
) -> None:
    path = tmp_path / "tokens.json"
    path.write_bytes(b"")
    r = await harness({"TOKENS_URI": f"file://{path}", **OAUTH})
    stop.append(r)
    draft = await preview(r)

    await r.deliver_and_settle(draft_click(r, "draft_send", draft))

    assert sends(r) == ["auth_required"]
    assert "Authorize posting as" in r.ephemerals()[-1]["text"]
    assert r.telemetry.named("token_store_call")[0].fields["outcome"] == "ok"


# --- LOG_ERROR_DETAIL --------------------------------------------------------------------------


async def run_a_failing_send(
    tmp_path: Path, stop: list[ReplyHarness], detail: str, content: bytes
) -> list[dict[str, Any]]:
    path = tmp_path / "tokens.json"
    path.write_bytes(content)
    lines: list[str] = []
    telemetry = LogTelemetry(
        app_env="development",
        version="test",
        log_level="DEBUG",
        sink=lines.append,
        error_detail=detail == "on",
    )
    r = await harness(
        {"TOKENS_URI": f"file://{path}", "LOG_LEVEL": "DEBUG", "LOG_ERROR_DETAIL": detail, **OAUTH},
        telemetry,
    )
    stop.append(r)
    draft = await preview(r)
    await r.deliver_and_settle(draft_click(r, "draft_send", draft))
    joined = "\n".join(lines)
    for secret in (REPLY, KOREAN, str(path), path.name, "xoxp-", "test-client-secret"):
        assert secret not in joined
    return [json.loads(line) for line in lines]


async def test_with_log_error_detail_on_the_send_line_names_the_component_and_the_cause(
    tmp_path: Path, stop: list[ReplyHarness]
) -> None:
    lines = await run_a_failing_send(tmp_path, stop, "on", b"not a token object")

    (send,) = [line for line in lines if line["event"] == "reply.send"]
    assert send["outcome"] == "store_error"
    assert send["level"] == "WARNING"
    assert {k: send[k] for k in ("component", "operation", "error_category")} == {
        "component": "token_store",
        "operation": "read",
        "error_category": "invalid_object",
    }
    assert (send["backend"], send["object_exists"]) == ("file", True)
    assert send["exception_type"] == "JSONDecodeError"
    failed = [line for line in lines if line["event"] == "token_store.failed"]
    assert failed and all(line["component"] == "token_store" for line in failed)


async def test_with_log_error_detail_off_no_detail_field_is_logged(
    tmp_path: Path, stop: list[ReplyHarness]
) -> None:
    lines = await run_a_failing_send(tmp_path, stop, "off", b"not a token object")

    (send,) = [line for line in lines if line["event"] == "reply.send"]
    assert send["outcome"] == "store_error"
    for line in lines:
        assert not set(DETAIL_FIELDS) & set(line)
        assert line["event"] == "internal.error" or "exception_type" not in line


async def test_a_token_object_of_another_workspace_is_named_as_such(
    tmp_path: Path, stop: list[ReplyHarness]
) -> None:
    other = {"schemaVersion": 1, "teamId": "T0OTHER", "tokens": {}}
    lines = await run_a_failing_send(tmp_path, stop, "on", json.dumps(other).encode())

    (send,) = [line for line in lines if line["event"] == "reply.send"]
    assert send["error_category"] == "other_workspace"
    assert "T0OTHER" not in json.dumps(lines)
