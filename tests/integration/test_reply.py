"""0.3 · Reply in the thread, end to end: the real app through Bolt, a fake Slack, fake models.

FF-10: every post in a member's name must match a claimed draft's channel, thread and text, and
one claim gives at most one post. Made-up identifiers and text only.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tests.integration.conftest import SETTINGS, Harness
from tests.support.fake_ports import (
    FakeClock,
    FakeUserTokenStore,
    RecordingTelemetry,
    ScriptedClassifier,
    ScriptedTranslator,
)
from tests.support.fake_slack import FakeSlackServer
from tests.support.payloads import CHANNEL, HOME, MEMBER, THREAD_ROOT, TS

from slack_translator.delivery.app import Overrides, create_app
from slack_translator.delivery.settings import Settings
from slack_translator.domain.action_values import ActionValue, encode
from slack_translator.domain.detection import Detection
from slack_translator.domain.drafts import Draft, encode_button
from slack_translator.domain.languages import LanguageCode
from slack_translator.domain.tokens import UserToken

REPLY = "The blue box arrives on Tuesday."
KOREAN = "파란 상자는 화요일에 도착합니다."
MEMBER_TOKEN = "xoxp-test-member"


class ReplyHarness(Harness):
    tokens: FakeUserTokenStore

    def draft(self) -> Draft:
        assert self.app.drafts is not None
        (draft_id,) = list(self.app.drafts._drafts)  # pyright: ignore[reportPrivateUsage]
        current = self.app.drafts.get(draft_id)
        assert isinstance(current, Draft)
        return current

    def ephemerals(self) -> list[dict[str, Any]]:
        return [c.payload for c in self.slack.calls_of("chat.postEphemeral")]


@pytest.fixture(name="r")
async def reply_harness() -> AsyncIterator[ReplyHarness]:
    timeline: list[str] = []
    slack = FakeSlackServer(timeline)
    await slack.start()
    slack.add_user(MEMBER)
    slack.add_user("U0OTHER")
    slack.add_channel(CHANNEL, is_member=True)
    classifier = ScriptedClassifier(Detection(LanguageCode("en"), 0.95), timeline=timeline)
    translator = ScriptedTranslator(KOREAN, timeline=timeline)
    telemetry = RecordingTelemetry(timeline)
    tokens = FakeUserTokenStore()
    tokens.tokens[MEMBER] = UserToken(MEMBER_TOKEN)
    app = create_app(
        Settings.from_environ(SETTINGS),
        Overrides(
            classifier=classifier,
            translator=translator,
            telemetry=telemetry,
            clock=FakeClock(),
            log_guard=lambda: None,
            slack_api_base_url=slack.api_base_url,
            tokens=tokens,
        ),
    )
    await app.prepare()
    slack.calls.clear()
    telemetry.events.clear()
    timeline.clear()
    harness = ReplyHarness(app, slack, classifier, translator, telemetry, FakeClock(), timeline)
    harness.tokens = tokens
    try:
        yield harness
    finally:
        await app.close()
        await slack.stop()


def reply_open(r: ReplyHarness, *, thread_root: str | None = THREAD_ROOT) -> dict[str, Any]:
    value = encode(ActionValue(CHANNEL, TS, thread_root, LanguageCode("ko")))
    return {
        "type": "block_actions",
        "team": {"id": HOME},
        "user": {"id": MEMBER, "team_id": HOME},
        "channel": {"id": CHANNEL},
        "container": {"type": "message", "channel_id": CHANNEL, "is_ephemeral": True},
        "trigger_id": "13345224609.738474920.8088930838d88f008e0",
        "response_url": r.slack.response_url("open"),
        "actions": [{"action_id": "reply_open", "type": "button", "value": value}],
    }


def submission(metadata: str, text: str = REPLY, target: str = "ko") -> dict[str, Any]:
    return {
        "type": "view_submission",
        "team": {"id": HOME},
        "user": {"id": MEMBER, "team_id": HOME},
        "view": {
            "id": "V0123",
            "type": "modal",
            "callback_id": "reply_modal",
            "private_metadata": metadata,
            "state": {
                "values": {
                    "reply_source": {"source_text": {"type": "plain_text_input", "value": text}},
                    "reply_target": {
                        "target_language": {
                            "type": "static_select",
                            "selected_option": {"value": target},
                        }
                    },
                }
            },
        },
    }


def draft_click(
    r: ReplyHarness, action: str, draft: Draft, *, user: str = MEMBER, token: str = "click"
) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "team": {"id": HOME},
        "user": {"id": user, "team_id": HOME},
        "channel": {"id": CHANNEL},
        "container": {
            "type": "message",
            "channel_id": CHANNEL,
            "is_ephemeral": True,
            "thread_ts": THREAD_ROOT,
        },
        "trigger_id": "13345224609.738474920.8088930838d88f008e1",
        "response_url": r.slack.response_url(token),
        "actions": [
            {
                "action_id": action,
                "type": "button",
                "value": encode_button(draft.draft_id, draft.version),
            }
        ],
    }


async def preview(r: ReplyHarness) -> Draft:
    await r.deliver_and_settle(reply_open(r))
    (opened,) = r.slack.calls_of("views.open")
    metadata = opened.payload["view"]["private_metadata"]
    await r.deliver_and_settle(submission(metadata))
    return r.draft()


async def test_reply_opens_the_dialog_after_the_acknowledgement(r: ReplyHarness) -> None:
    response, elapsed = await r.deliver(reply_open(r))
    await r.app.registry.drain()

    assert response is not None and response.status == 200 and elapsed < 1
    assert r.timeline.index("telemetry:ack_observed") < r.timeline.index("slack:views.open")
    (opened,) = r.slack.calls_of("views.open")
    assert opened.payload["view"]["callback_id"] == "reply_modal"


async def test_a_reply_in_a_thread_is_previewed_privately_then_posted_once_as_the_member(
    r: ReplyHarness,
) -> None:
    draft = await preview(r)

    (shown,) = r.ephemerals()
    assert (shown["user"], shown["thread_ts"]) == (MEMBER, THREAD_ROOT)
    assert f"Message to send · Korean\n{KOREAN}" in shown["text"]
    assert r.slack.member_posts() == []

    await r.deliver_and_settle(draft_click(r, "draft_send", draft))

    (post,) = r.slack.member_posts()
    assert post.payload["_token"] == MEMBER_TOKEN
    assert (post.payload["channel"], post.payload["thread_ts"], post.payload["text"]) == (
        CHANNEL,
        THREAD_ROOT,
        KOREAN,
    )
    assert "blocks" not in post.payload
    r.slack.assert_no_public_writes()
    assert r.ephemerals()[-1]["text"].startswith("Sent")
    assert r.slack.calls_of("chat.getPermalink")


async def test_a_double_click_on_send_posts_once(r: ReplyHarness) -> None:
    draft = await preview(r)
    hold = r.slack.hold("chat.postMessage")

    first = asyncio.ensure_future(r.deliver(draft_click(r, "draft_send", draft, token="one")))
    second = asyncio.ensure_future(r.deliver(draft_click(r, "draft_send", draft, token="two")))
    await asyncio.gather(first, second)
    for _ in range(20):
        await asyncio.sleep(0)
    hold.set()
    await r.app.registry.drain()

    assert len(r.slack.member_posts()) == 1
    sends = [e.fields["outcome"] for e in r.telemetry.named("reply_send")]
    assert sorted(sends) == ["busy", "posted"]


async def test_the_dialog_submission_answers_field_errors_inside_slacks_time(
    r: ReplyHarness,
) -> None:
    await r.deliver_and_settle(reply_open(r))
    metadata = r.slack.calls_of("views.open")[0].payload["view"]["private_metadata"]

    response = await r.deliver_and_settle(submission(metadata, text="   "))

    assert response is not None
    body = json.loads(response.body)
    assert body == {"response_action": "errors", "errors": {"reply_source": "Enter your reply."}}
    assert r.translator.calls == []


async def test_someone_elses_click_on_a_draft_gets_nothing(r: ReplyHarness) -> None:
    draft = await preview(r)
    calls = len(r.slack.calls)

    await r.deliver_and_settle(draft_click(r, "draft_send", draft, user="U0OTHER"))

    written = [c for c in r.slack.calls[calls:] if c.kind != "read"]
    assert written == []


async def test_a_timed_out_post_is_never_repeated_and_send_again_is_the_members_choice(
    r: ReplyHarness,
) -> None:
    draft = await preview(r)
    r.slack.drop_next("chat.postMessage")

    await r.deliver_and_settle(draft_click(r, "draft_send", draft))

    assert len(r.slack.member_posts()) == 1
    assert r.ephemerals()[-1]["text"].startswith("It may have been sent, check the thread.")
    assert r.draft().state == "unknown"

    await r.deliver_and_settle(draft_click(r, "draft_send_again", r.draft()))
    assert len(r.slack.member_posts()) == 2


async def test_the_authorize_button_is_only_acknowledged(r: ReplyHarness) -> None:
    draft = await preview(r)
    calls = len(r.slack.calls)

    response, elapsed = await r.deliver(draft_click(r, "draft_authorize", draft))

    assert response is not None and response.status == 200 and elapsed < 1
    await r.app.registry.drain()
    assert r.slack.calls[calls:] == []


async def test_nothing_the_member_wrote_reaches_a_log_line(r: ReplyHarness) -> None:
    draft = await preview(r)
    await r.deliver_and_settle(draft_click(r, "draft_verify", draft))
    await r.deliver_and_settle(draft_click(r, "draft_send", r.draft()))

    logged = repr([e.fields for e in r.telemetry.events])
    for secret in (REPLY, KOREAN, MEMBER_TOKEN):
        assert secret not in logged


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
async def test_the_real_log_carries_no_reply_text_or_token(level: str) -> None:
    from slack_translator.infrastructure.telemetry import LogTelemetry

    lines: list[str] = []
    telemetry = LogTelemetry(
        app_env="development", version="test", log_level=level, sink=lines.append
    )
    slack = FakeSlackServer()
    await slack.start()
    slack.add_user(MEMBER)
    slack.add_channel(CHANNEL, is_member=True)
    tokens = FakeUserTokenStore()
    tokens.tokens[MEMBER] = UserToken(MEMBER_TOKEN)
    app = create_app(
        Settings.from_environ({**SETTINGS, "LOG_LEVEL": level}),
        Overrides(
            classifier=ScriptedClassifier(Detection(LanguageCode("en"), 0.95)),
            translator=ScriptedTranslator(KOREAN),
            telemetry=telemetry,
            clock=FakeClock(),
            log_guard=lambda: None,
            slack_api_base_url=slack.api_base_url,
            tokens=tokens,
        ),
    )
    try:
        await app.prepare()
        r = ReplyHarness(
            app, slack, ScriptedClassifier(), ScriptedTranslator(), RecordingTelemetry(),
            FakeClock(), [],
        )  # fmt: skip
        draft = await preview(r)
        await r.deliver_and_settle(draft_click(r, "draft_verify", draft))
        await r.deliver_and_settle(draft_click(r, "draft_send", r.draft()))
    finally:
        await app.close()
        await slack.stop()

    events = [json.loads(line)["event"] for line in lines]
    assert "reply.send" in events and "reply.previewed" in events
    joined = "\n".join(lines)
    for secret in (REPLY, KOREAN, MEMBER_TOKEN, "response/click"):
        assert secret not in joined
    if level == "DEBUG":
        assert "draft_changed" in joined and "send_decided" in joined


async def test_the_private_translation_carries_a_reply_button_for_the_answered_message(
    r: ReplyHarness,
) -> None:
    from tests.support.payloads import shortcut_payload

    r.classifier.result = Detection(LanguageCode("ko"), 0.95)
    r.translator.script = ["Where is the blue box?"]
    payload = shortcut_payload(thread_ts=THREAD_ROOT, response_url=r.slack.response_url("shortcut"))

    await r.deliver_and_settle(payload)

    (result,) = r.ephemerals()
    button = result["blocks"][-1]["elements"][0]
    assert (button["action_id"], button["text"]["text"]) == ("reply_open", "Reply in Korean")
    assert json.loads(button["value"]) == {
        "v": 1,
        "c": CHANNEL,
        "ts": TS,
        "tr": THREAD_ROOT,
        "l": "ko",
    }
