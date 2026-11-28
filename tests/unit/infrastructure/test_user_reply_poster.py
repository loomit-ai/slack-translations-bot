"""IF-08, ADR-012, REQ-16, FF-12 · Posting a claimed draft in the member's name, once."""

import asyncio
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from tests.support.fake_ports import RecordingTelemetry
from tests.unit.domain.test_drafts import draft

from slack_translator.domain.posting import AuthInvalid, Posted, Rejected, Unknown
from slack_translator.domain.tokens import UserToken
from slack_translator.infrastructure import user_reply_poster
from slack_translator.infrastructure.user_reply_poster import SlackUserReplyPoster, build_client

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
TOKEN = UserToken("xoxp-test-member")


class Stand:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.answer: Handler = self._ok

    async def handle(self, request: web.Request) -> web.StreamResponse:
        body: dict[str, Any] = await request.json()
        self.requests.append({"auth": request.headers.get("Authorization"), **body})
        return await self.answer(request)

    @staticmethod
    async def _ok(request: web.Request) -> web.StreamResponse:
        return web.json_response({"ok": True, "ts": "1795478999.000200"})


@pytest.fixture(name="stand")
async def stand_fixture() -> AsyncIterator[tuple[Stand, str]]:
    stand = Stand()
    app = web.Application()
    app.add_routes([web.post("/api/chat.postMessage", stand.handle)])
    server = TestServer(app)
    await server.start_server()
    try:
        yield stand, f"http://127.0.0.1:{server.port}/api/"
    finally:
        await server.close()


def poster(base_url: str) -> tuple[SlackUserReplyPoster, RecordingTelemetry]:
    telemetry = RecordingTelemetry()
    return SlackUserReplyPoster(build_client(base_url), telemetry), telemetry


def test_the_client_has_no_retry_handlers() -> None:
    assert build_client("http://127.0.0.1:9/api/").retry_handlers == []


def test_a_client_with_retry_handlers_is_refused() -> None:
    from slack_sdk.web.async_client import AsyncWebClient

    with pytest.raises(ValueError, match="retry"):
        SlackUserReplyPoster(AsyncWebClient(), RecordingTelemetry())


async def test_only_a_claimed_draft_is_posted(stand: tuple[Stand, str]) -> None:
    p, _ = poster(stand[1])
    with pytest.raises(ValueError, match="claimed"):
        await p.post(TOKEN, draft(state="ready"))
    assert stand[0].requests == []


async def test_the_post_carries_exactly_the_previewed_text_as_the_member(
    stand: tuple[Stand, str],
) -> None:
    p, telemetry = poster(stand[1])

    outcome = await p.post(TOKEN, draft(state="sending"))

    assert outcome == Posted("1795478999.000200")
    (sent,) = stand[0].requests
    assert sent["auth"] == "Bearer xoxp-test-member"
    assert sent["channel"] == "C0123ABCDE"
    assert sent["thread_ts"] == "1795478000.000050"
    assert sent["text"] == "파란 상자는 화요일에 도착합니다."
    assert (sent["parse"], sent["link_names"], sent["reply_broadcast"]) == ("none", False, False)
    assert "blocks" not in sent and "attachments" not in sent and "metadata" not in sent
    assert telemetry.named("slack_call")[0].fields["outcome"] == "ok"


async def test_a_top_level_post_has_no_thread(stand: tuple[Stand, str]) -> None:
    p, _ = poster(stand[1])
    await p.post(TOKEN, draft(state="sending", thread_ts=None, entry="command"))
    assert "thread_ts" not in stand[0].requests[0]


def answering(body: dict[str, Any], status: int = 200, **headers: str) -> Handler:
    async def answer(request: web.Request) -> web.StreamResponse:
        return web.json_response(body, status=status, headers=headers)

    return answer


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (answering({"ok": False, "error": "not_in_channel"}), Rejected("not_in_channel")),
        (answering({"ok": False, "error": "token_revoked"}), AuthInvalid("token_revoked")),
        (answering({"ok": False, "error": "missing_scope"}), AuthInvalid("missing_scope")),
        (
            answering({"ok": False, "error": "ratelimited"}, 429, **{"Retry-After": "7"}),
            Rejected("ratelimited", 7.0),
        ),
        (answering({"ok": False, "error": "fatal_error"}, 500), Unknown()),
        (answering({"ok": False}), Unknown()),
    ],
)
async def test_every_answer_has_one_outcome_and_one_request(
    stand: tuple[Stand, str], answer: Handler, expected: object
) -> None:
    stand[0].answer = answer
    p, _ = poster(stand[1])

    assert await p.post(TOKEN, draft(state="sending")) == expected
    assert len(stand[0].requests) == 1


async def test_a_dropped_connection_after_the_request_is_unknown_and_not_repeated(
    stand: tuple[Stand, str],
) -> None:
    async def drop(request: web.Request) -> web.StreamResponse:
        assert request.transport is not None
        request.transport.close()
        return web.Response()

    stand[0].answer = drop
    p, _ = poster(stand[1])

    assert await p.post(TOKEN, draft(state="sending")) == Unknown()
    assert len(stand[0].requests) == 1


async def test_no_answer_in_time_is_unknown(
    stand: tuple[Stand, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(request: web.Request) -> web.StreamResponse:
        await asyncio.sleep(1)
        return web.json_response({"ok": True, "ts": "1.1"})

    stand[0].answer = slow
    monkeypatch.setattr(user_reply_poster, "POST_TIMEOUT", 0.05)
    p, telemetry = poster(stand[1])

    assert await p.post(TOKEN, draft(state="sending")) == Unknown()
    assert telemetry.named("slack_call")[0].fields["outcome"] == "timeout"


async def test_a_connection_that_never_opens_is_rejected() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    p, _ = poster(f"http://127.0.0.1:{port}/api/")

    assert await p.post(TOKEN, draft(state="sending")) == Rejected("connection_failed")
