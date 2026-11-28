"""CR-13 · The three translators the bot builds: one endpoint, three prompts, three purposes."""

from collections.abc import AsyncIterator

import pytest
from tests.integration.conftest import SETTINGS
from tests.support.fake_ports import FakeClock, RecordingTelemetry
from tests.support.fake_translator import FakeTranslatorServer

from slack_translator.delivery import adapters
from slack_translator.delivery.settings import Settings


@pytest.fixture
async def fake() -> AsyncIterator[FakeTranslatorServer]:
    async with FakeTranslatorServer() as server:
        yield server


def build(fake: FakeTranslatorServer) -> tuple[adapters.Translators, RecordingTelemetry]:
    telemetry = RecordingTelemetry()
    settings = Settings.from_environ({**SETTINGS, "TRANSLATOR_BASE_URL": fake.base_url})
    return adapters.build_translators(settings, telemetry, FakeClock()), telemetry


async def test_each_purpose_sends_its_own_prompt_and_is_recorded_under_its_own_purpose(
    fake: FakeTranslatorServer,
) -> None:
    translators, telemetry = build(fake)

    try:
        await translators.read.translate("파란 상자가 어디에 있어요?", "en")
        await translators.reply.translate("Thanks, we will fix it today.", "ko")
        await translators.verify.translate("오늘 수정하겠습니다.", "en")
    finally:
        await translators.aclose()

    reading, reply, verify = (request.system_message for request in fake.requests)
    assert "Keep the meaning and the register" not in reading
    assert "Keep the meaning and the register" in reply
    assert "Be faithful, not helpful" in verify
    records = [event.fields["record"] for event in telemetry.named("model_call")]
    assert [(r.purpose, r.prompt_version) for r in records] == [
        ("read", "step9-v2"),
        ("reply", "step15-v1"),
        ("verify", "verify-v1"),
    ]


async def test_the_request_format_is_the_same_for_every_purpose(
    fake: FakeTranslatorServer,
) -> None:
    translators, _ = build(fake)

    try:
        for translator in (translators.read, translators.reply, translators.verify):
            await translator.translate("hola", "en")
    finally:
        await translators.aclose()

    shapes = {
        (
            tuple(request.body),
            tuple(m["role"] for m in request.messages),
            request.body["model"],
            request.body["temperature"],
            request.headers["authorization"],
        )
        for request in fake.requests
    }
    assert len(shapes) == 1
