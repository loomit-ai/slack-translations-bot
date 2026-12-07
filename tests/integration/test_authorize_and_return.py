"""US-05 · A member without a token authorizes once and is returned to the same preview (TS-11).

The whole path through the real app: Reply, the dialog, Send with no stored token, the Authorize
notice, the browser callback served by the real web application, and the preview shown again.
The token store is the real one on a fake object; Slack is the fake. Made-up text only.
"""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.test_utils import TestClient, TestServer
from tests.integration.conftest import SETTINGS
from tests.support.fake_ports import (
    FakeClock,
    RecordingTelemetry,
    ScriptedClassifier,
    ScriptedTranslator,
)
from tests.support.fake_slack import FakeSlackServer
from tests.support.fake_token_storage import FakeObjectStorage
from tests.support.payloads import CHANNEL, HOME, MEMBER, THREAD_ROOT, TS

from slack_translator.delivery.app import Application, Overrides, create_app
from slack_translator.delivery.http.health import build_health_app
from slack_translator.delivery.settings import Settings
from slack_translator.domain.action_values import ActionValue, encode
from slack_translator.domain.detection import Detection
from slack_translator.domain.drafts import Draft, encode_button
from slack_translator.domain.languages import LanguageCode
from slack_translator.infrastructure.token_store import ObjectTokenStore

KOREAN = "파란 상자는 화요일에 도착합니다."
REPLY = "The blue box arrives on Tuesday."
GRANTED = "xoxp-granted-for-the-member"
CALLBACK = "/slack/oauth/callback"
OAUTH = {
    "SLACK_CLIENT_ID": "123.456",
    "SLACK_CLIENT_SECRET": "client-secret-value",
    "OAUTH_REDIRECT_URL": f"https://localhost:8443{CALLBACK}",
    "OAUTH_STATE_SECRET": "s" * 40,
    "TOKENS_URI": "s3://bucket/tokens.json",
    "KMS_KEY_ID": "alias/tokens",
}


@dataclass
class Rig:
    app: Application
    slack: FakeSlackServer
    web: TestClient
    storage: FakeObjectStorage
    telemetry: RecordingTelemetry

    async def deliver(self, payload: dict[str, Any]) -> None:
        from slack_bolt.request.async_request import AsyncBoltRequest

        await self.app.bolt.async_dispatch(AsyncBoltRequest(body=payload, mode="socket_mode"))
        await self.app.registry.drain()

    def draft(self) -> Draft:
        assert self.app.drafts is not None
        (draft_id,) = list(self.app.drafts._drafts)  # pyright: ignore[reportPrivateUsage]
        found = self.app.drafts.get(draft_id)
        assert isinstance(found, Draft)
        return found

    def ephemerals(self) -> list[dict[str, Any]]:
        return [c.payload for c in self.slack.calls_of("chat.postEphemeral")]

    def authorize_link(self, card: dict[str, Any]) -> str:
        (button,) = [
            element
            for block in card["blocks"]
            if block["type"] == "actions"
            for element in block["elements"]
            if element["action_id"] == "draft_authorize"
        ]
        return button["url"]


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    slack = FakeSlackServer()
    await slack.start()
    slack.add_user(MEMBER)
    slack.add_channel(CHANNEL)
    telemetry = RecordingTelemetry()
    storage = FakeObjectStorage()
    clock = FakeClock()
    store = ObjectTokenStore(storage=storage, telemetry=telemetry, clock=clock)  # type: ignore[arg-type]
    app = create_app(
        Settings.from_environ({**SETTINGS, **OAUTH}),
        Overrides(
            classifier=ScriptedClassifier(Detection(LanguageCode("en"), 0.95)),
            translator=ScriptedTranslator(KOREAN),
            telemetry=telemetry,
            clock=clock,
            log_guard=lambda: None,
            slack_api_base_url=slack.api_base_url,
            tokens=store,
        ),
    )
    await app.prepare()
    web = TestClient(TestServer(build_health_app(app.readiness, None, app.extra_routes)))
    await web.start_server()
    slack.calls.clear()
    try:
        yield Rig(app, slack, web, storage, telemetry)
    finally:
        await web.close()
        await app.close()
        await slack.stop()


def reply_open(rig: Rig) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "team": {"id": HOME},
        "user": {"id": MEMBER, "team_id": HOME},
        "channel": {"id": CHANNEL},
        "container": {"type": "message", "channel_id": CHANNEL, "is_ephemeral": True},
        "trigger_id": "13345224609.738474920.8088930838d88f008e0",
        "response_url": rig.slack.response_url("open"),
        "actions": [
            {
                "action_id": "reply_open",
                "type": "button",
                "value": encode(ActionValue(CHANNEL, TS, THREAD_ROOT, LanguageCode("ko"))),
            }
        ],
    }


def submission(metadata: str) -> dict[str, Any]:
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
                    "reply_source": {"source_text": {"type": "plain_text_input", "value": REPLY}},
                    "reply_target": {
                        "target_language": {
                            "type": "static_select",
                            "selected_option": {"value": "ko"},
                        }
                    },
                }
            },
        },
    }


def click(rig: Rig, action: str, draft: Draft, token: str) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "team": {"id": HOME},
        "user": {"id": MEMBER, "team_id": HOME},
        "channel": {"id": CHANNEL},
        "container": {
            "type": "message",
            "channel_id": CHANNEL,
            "is_ephemeral": True,
            "thread_ts": THREAD_ROOT,
        },
        "trigger_id": "13345224609.738474920.8088930838d88f008e1",
        "response_url": rig.slack.response_url(token),
        "actions": [
            {
                "action_id": action,
                "type": "button",
                "value": encode_button(draft.draft_id, draft.version),
            }
        ],
    }


async def send_with_no_token(rig: Rig) -> Draft:
    await rig.deliver(reply_open(rig))
    metadata = rig.slack.calls_of("views.open")[0].payload["view"]["private_metadata"]
    await rig.deliver(submission(metadata))
    draft = rig.draft()
    await rig.deliver(click(rig, "draft_send", draft, "send1"))
    return draft


def callback_params(link: str, code: str = "code-1") -> dict[str, str]:
    return {"state": parse_qs(urlsplit(link).query)["state"][0], "code": code}


async def test_a_member_without_a_token_authorizes_and_is_returned_to_the_same_preview(
    rig: Rig,
) -> None:
    draft = await send_with_no_token(rig)

    notice = rig.ephemerals()[-1]
    assert "Authorize posting" in notice["text"] or "Allow loomit Translator" in notice["text"]
    assert rig.draft().state == "ready", "the draft is kept while the member authorizes"
    assert rig.slack.member_posts() == []
    link = rig.authorize_link(notice)
    assert urlsplit(link).netloc == "slack.com" and "user_scope=chat%3Awrite" in link

    rig.slack.grant("code-1", user=MEMBER, token=GRANTED)
    before = len(rig.slack.calls)
    response = await rig.web.get(CALLBACK, params=callback_params(link))
    await rig.app.registry.drain()

    assert response.status == 200
    assert "<h1>Authorization complete</h1>" in await response.text()
    stored = await rig.app.tokens.get(MEMBER) if rig.app.tokens else None
    assert stored is not None and stored.reveal() == GRANTED
    after = rig.slack.calls[before:]
    preview = [c.payload for c in after if c.method == "chat.postEphemeral"][-1]
    assert preview["thread_ts"] == THREAD_ROOT and preview["user"] == MEMBER
    assert f"Message to send · Korean\n{KOREAN}" in preview["text"]
    removed = [c.payload for c in after if c.method == "response_url"]
    assert {"delete_original": True} in removed, "the Authorize notice is removed after the preview"
    order = [c.method for c in after if c.kind == "private_write"]
    assert order.index("chat.postEphemeral") < order.index("response_url")
    assert rig.slack.member_posts() == [], "the bot never posts on its own after authorization"
    assert rig.draft().draft_id == draft.draft_id and rig.draft().state == "ready"

    await rig.deliver(click(rig, "draft_send", rig.draft(), "send2"))

    (post,) = rig.slack.member_posts()
    assert post.payload["_token"] == GRANTED
    assert (post.payload["channel"], post.payload["thread_ts"], post.payload["text"]) == (
        CHANNEL,
        THREAD_ROOT,
        KOREAN,
    )
    rig.slack.assert_no_public_writes()


async def test_a_token_that_cannot_be_stored_is_revoked_and_the_member_can_try_again(
    rig: Rig,
) -> None:
    await send_with_no_token(rig)
    first_link = rig.authorize_link(rig.ephemerals()[-1])
    rig.slack.grant("code-1", user=MEMBER, token=GRANTED)
    rig.storage.fail_writes = 5
    cards = len(rig.ephemerals())

    response = await rig.web.get(CALLBACK, params=callback_params(first_link))
    await rig.app.registry.drain()

    assert response.status == 400
    assert "<h1>Authorization failed</h1>" in await response.text()
    assert rig.slack.revoked_tokens == [GRANTED]
    card = rig.ephemerals()[cards]
    assert card["text"] == (
        "We couldn’t save your authorization. Your message is still a draft. "
        "Choose Authorize to try again or Cancel to discard it."
    )
    ids = [e["action_id"] for b in card["blocks"] if b["type"] == "actions" for e in b["elements"]]
    assert ids == ["draft_authorize", "draft_cancel"]
    fresh_link = rig.authorize_link(card)
    assert fresh_link != first_link, "the callback used up the first state"
    assert rig.draft().state == "ready"

    rig.storage.fail_writes = 0
    rig.slack.grant("code-2", user=MEMBER, token=GRANTED)
    again = await rig.web.get(CALLBACK, params=callback_params(fresh_link, "code-2"))
    await rig.app.registry.drain()

    assert again.status == 200
    stored = await rig.app.tokens.get(MEMBER) if rig.app.tokens else None
    assert stored is not None and stored.reveal() == GRANTED


async def test_the_old_link_cannot_be_used_twice(rig: Rig) -> None:
    await send_with_no_token(rig)
    link = rig.authorize_link(rig.ephemerals()[-1])
    rig.slack.grant("code-1", user=MEMBER, token=GRANTED)
    params = callback_params(link)

    first = await rig.web.get(CALLBACK, params=params)
    second = await rig.web.get(CALLBACK, params=params)

    assert (first.status, second.status) == (200, 400)
    assert len(rig.slack.oauth_calls()) == 1


async def test_after_the_draft_is_gone_the_page_says_so_and_nothing_is_shown(rig: Rig) -> None:
    draft = await send_with_no_token(rig)
    link = rig.authorize_link(rig.ephemerals()[-1])
    await rig.deliver(click(rig, "draft_cancel", draft, "cancel1"))
    rig.slack.grant("code-1", user=MEMBER, token=GRANTED)
    cards = len(rig.ephemerals())

    response = await rig.web.get(CALLBACK, params=callback_params(link))
    await rig.app.registry.drain()

    body = await response.text()
    assert "Authorization complete. Your draft has expired." in body
    assert len(rig.ephemerals()) == cards, "no preview is shown for a draft that is gone"
    assert json.dumps(GRANTED) not in body
