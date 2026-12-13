"""21.5 to 21.7 with the real app: SETTINGS_URI builds the store, startup reads or seeds it before
Slack connects, every request reads the list from memory, and open work survives a removal."""

import json
import secrets
import stat
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import generate_latest
from tests.integration.conftest import SETTINGS
from tests.support.fake_ports import (
    FakeClock,
    RecordingTelemetry,
    ScriptedClassifier,
    ScriptedTranslator,
)
from tests.support.fake_slack import FakeSlackServer
from tests.support.payloads import CHANNEL, MEMBER, TS, offer_payload, shortcut_payload

from slack_translator.delivery.app import Application, Overrides, create_app
from slack_translator.delivery.settings import Settings
from slack_translator.domain.detection import Detection
from slack_translator.domain.language_settings import ChangeRequest, SettingsState
from slack_translator.domain.languages import LanguageCode
from slack_translator.infrastructure.language_settings_store import (
    SettingsOff,
    StoredLanguageSettings,
)
from slack_translator.infrastructure.telemetry import LogTelemetry

VIETNAMESE = "Hộp màu xanh ở đâu vậy bạn?"
ADMIN = "U0ADMIN01"


class Bot:
    def __init__(
        self,
        app: Application,
        slack: FakeSlackServer,
        telemetry: RecordingTelemetry,
        classifier: ScriptedClassifier,
        translator: ScriptedTranslator,
    ) -> None:
        self.app, self.slack, self.telemetry = app, slack, telemetry
        self.classifier, self.translator = classifier, translator

    async def deliver(self, payload: dict[str, Any]) -> None:
        from slack_bolt.request.async_request import AsyncBoltRequest

        await self.app.bolt.async_dispatch(AsyncBoltRequest(body=payload, mode="socket_mode"))
        await self.app.registry.drain()

    def private_texts(self) -> list[str]:
        return [
            str(call.payload.get("text"))
            for call in self.slack.calls
            if call.kind == "private_write" and "text" in call.payload
        ]

    async def stop(self) -> None:
        await self.app.close()
        await self.slack.stop()


async def start(environment: dict[str, str], *, prepare: bool = True) -> Bot:
    slack = FakeSlackServer()
    await slack.start()
    slack.add_user(MEMBER)
    slack.add_channel(CHANNEL, is_member=True)
    telemetry = RecordingTelemetry()
    classifier = ScriptedClassifier(Detection(LanguageCode("vi"), 0.95))
    translator = ScriptedTranslator("Where is the blue box?")
    app = create_app(
        Settings.from_environ({**SETTINGS, **environment}),
        Overrides(
            classifier=classifier,
            translator=translator,
            telemetry=telemetry,
            clock=FakeClock(),
            log_guard=lambda: None,
            slack_api_base_url=slack.api_base_url,
        ),
    )
    if prepare:
        await app.prepare()
    return Bot(app, slack, telemetry, classifier, translator)


def stored(*entries: str) -> bytes:
    return json.dumps(
        {
            "schemaVersion": 1,
            "languages": [
                {"code": e.split(":")[0], "name": "x", "role": e.split(":")[1]} for e in entries
            ],
            "updatedBy": None,
            "updatedAt": None,
            "history": [],
        }
    ).encode()


async def test_without_settings_uri_the_seed_serves_and_startup_says_so_once() -> None:
    bot = await start({"LANGUAGE_SEED": "en:team,vi:customer"})
    try:
        assert isinstance(bot.app.language_settings, SettingsOff)
        assert [e.name for e in bot.telemetry.events].count("startup_settings_off") == 1
        assert [lang.code for lang in bot.app.language_settings.current().languages] == ["en", "vi"]
    finally:
        await bot.stop()


async def test_an_absent_file_is_seeded_owner_only_before_slack_connects(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    bot = await start(
        {"SETTINGS_URI": f"file://{path}", "LANGUAGE_SEED": "en:team,ko:customer"}, prepare=False
    )
    try:
        assert not path.exists(), "nothing is read or written before startup"
        assert bot.telemetry.named("startup_settings_off") == []

        await bot.app.prepare()

        document = json.loads(path.read_bytes())
        assert [lang["code"] for lang in document["languages"]] == ["en", "ko"]
        assert document["history"][0]["action"] == "seed"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert isinstance(bot.app.language_settings, StoredLanguageSettings)
        [loaded] = bot.telemetry.named("settings_loaded")
        assert (loaded.fields["source"], loaded.fields["seeded"]) == ("startup", True)
    finally:
        await bot.stop()


async def test_the_file_decides_which_languages_a_message_is_checked_against(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings.json"
    path.write_bytes(stored("en:team", "vi:customer"))
    bot = await start({"SETTINGS_URI": f"file://{path}", "LANGUAGE_SEED": "en:team,ko:customer"})
    try:
        bot.slack.add_message(CHANNEL, TS, VIETNAMESE)

        await bot.deliver(shortcut_payload(text=VIETNAMESE, response_url=bot.slack.response_url()))

        assert (
            bot.private_texts()[-1] == "English translation from Vietnamese\nWhere is the blue box?"
        )
        assert bot.translator.calls[0].source_language_hint == "vi"
        bot.slack.assert_no_public_writes()
    finally:
        await bot.stop()


async def test_a_hand_edit_is_picked_up_by_the_next_refresh(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_bytes(stored("en:team", "ko:customer"))
    bot = await start({"SETTINGS_URI": f"file://{path}"})
    try:
        settings = bot.app.language_settings
        assert isinstance(settings, StoredLanguageSettings)

        path.write_bytes(stored("en:team", "ko:customer", "vi:customer"))
        await settings.refresh()

        assert [lang.code for lang in settings.current().languages] == ["en", "ko", "vi"]
    finally:
        await bot.stop()


async def test_an_offer_for_a_language_removed_since_still_translates(tmp_path: Path) -> None:
    """Flow specification: open offers keep their language; its name comes from the catalog."""
    path = tmp_path / "settings.json"
    path.write_bytes(stored("en:team", "vi:customer"))
    bot = await start({"SETTINGS_URI": f"file://{path}"})
    try:
        settings = bot.app.language_settings
        assert settings is not None
        outcome = await settings.change(
            ChangeRequest("remove", LanguageCode("vi")), by=ADMIN, correlation_id="c-1"
        )
        assert outcome == "saved"
        assert [lang["code"] for lang in json.loads(path.read_bytes())["languages"]] == ["en"]
        bot.slack.add_message(CHANNEL, TS, VIETNAMESE)

        await bot.deliver(offer_payload(language="vi", response_url=bot.slack.response_url()))

        assert (
            bot.private_texts()[-1] == "English translation from Vietnamese\nWhere is the blue box?"
        )
        assert bot.translator.calls[0].source_language_hint == "vi"
    finally:
        await bot.stop()


async def test_an_invalid_file_serves_the_seed_and_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    broken = b'{"schemaVersion": 1, "languages": [{"code": "xx"'
    path.write_bytes(broken)
    bot = await start({"SETTINGS_URI": f"file://{path}", "LANGUAGE_SEED": "en:team,vi:customer"})
    try:
        settings = bot.app.language_settings
        assert settings is not None
        assert settings.state() == SettingsState(origin="seed", health="invalid")
        assert [lang.code for lang in settings.current().languages] == ["en", "vi"]
        assert (
            await settings.change(ChangeRequest("add", LanguageCode("ko"), "customer"), by=ADMIN)
            == "not_editable"
        )
        assert path.read_bytes() == broken
        [invalid] = bot.telemetry.named("settings_invalid")
        assert invalid.fields == {"source": "startup", "reason": "json"}
    finally:
        await bot.stop()


@pytest.mark.parametrize("error_detail", [False, True], ids=["detail_off", "detail_on"])
async def test_ff11_no_admin_id_or_path_reaches_a_log_line_or_a_counter(
    tmp_path: Path, error_detail: bool
) -> None:
    """Canary: a settings change on every path (seed, save, conflict, refusal, invalid, outage)
    logs no user ID and no file path, with LOG_ERROR_DETAIL off and on."""
    admin = "U" + secrets.token_hex(6).upper()
    path = tmp_path / f"settings-{secrets.token_hex(4)}.json"
    lines: list[str] = []
    telemetry = LogTelemetry(
        app_env="development", version="0.5.0", log_level="DEBUG", sink=lines.append,
        error_detail=error_detail,
    )  # fmt: skip
    slack = FakeSlackServer()
    await slack.start()
    app = create_app(
        Settings.from_environ({**SETTINGS, "SETTINGS_URI": f"file://{path}"}),
        Overrides(
            classifier=ScriptedClassifier(),
            translator=ScriptedTranslator("x"),
            telemetry=telemetry,
            clock=FakeClock(),
            log_guard=lambda: None,
            slack_api_base_url=slack.api_base_url,
        ),
    )
    try:
        await app.prepare()
        settings = app.language_settings
        assert isinstance(settings, StoredLanguageSettings)
        await settings.change(ChangeRequest("add", LanguageCode("ja"), "customer"), by=admin)
        document = json.loads(path.read_bytes())
        document["languages"].append({"code": "th", "name": "Thai", "role": "customer"})
        path.write_text(json.dumps(document))
        await settings.change(ChangeRequest("add", LanguageCode("pl"), "customer"), by=admin)
        await settings.change(ChangeRequest("remove", LanguageCode("en")), by=admin)
        path.write_text("{broken")
        await settings.refresh()
        path.unlink()
        path.mkdir()
        await settings.refresh()
    finally:
        await app.close()
        await slack.stop()

    events = [json.loads(line)["event"] for line in lines]
    assert {"settings.loaded", "settings.changed", "settings.invalid",
            "settings.unavailable"} <= set(events)  # fmt: skip
    exposition = generate_latest(telemetry.registry).decode()
    for haystack in (*lines, exposition):
        assert admin not in haystack
        assert path.name not in haystack and str(tmp_path) not in haystack
