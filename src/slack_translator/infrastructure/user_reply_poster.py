# pyright: basic
"""IF-08, ADR-012, REQ-16 · Post a claimed draft in the member's name, once.

This is the only module allowed to call `chat.postMessage` (FF-09). Its Slack client is built
with no retry handlers: the SDK would otherwise repeat a request whose connection failed, and a
repeated post in someone's name could put the reply in the thread twice. A 10-second limit and
no retry of any kind. Anything that is not a clear yes or a clear no is `Unknown`.

The token goes into the call and nowhere else; the text is never logged.
"""

import asyncio
from typing import Final

import aiohttp
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from slack_translator.domain.call_context import current_correlation_id
from slack_translator.domain.drafts import Draft, outbound_text
from slack_translator.domain.ports import Telemetry
from slack_translator.domain.posting import (
    AUTH_INVALID_ERRORS,
    AuthInvalid,
    Posted,
    PostOutcome,
    Rejected,
    Unknown,
)
from slack_translator.domain.tokens import UserToken

POST_TIMEOUT: Final = 10
METHOD: Final = "chat.postMessage"


def build_client(base_url: str) -> AsyncWebClient:
    """The client for posts in a member's name: no token of its own, no retry handlers."""
    return AsyncWebClient(base_url=base_url, timeout=POST_TIMEOUT, retry_handlers=[])


class SlackUserReplyPoster:
    def __init__(self, client: AsyncWebClient, telemetry: Telemetry) -> None:
        if client.retry_handlers:
            raise ValueError("the client that posts as a member must have no retry handlers")
        self._client = client
        self._telemetry = telemetry

    async def post(self, token: UserToken, claimed: Draft) -> PostOutcome:
        if claimed.state != "sending":
            raise ValueError("only a claimed draft can be posted")
        try:
            async with asyncio.timeout(POST_TIMEOUT):
                response = await self._client.chat_postMessage(
                    token=token.reveal(),
                    channel=claimed.channel,
                    thread_ts=claimed.thread_ts,
                    text=outbound_text(claimed),
                    parse="none",
                    link_names=False,
                    reply_broadcast=False,
                )
        except SlackApiError as error:
            return self._refused(error)
        except aiohttp.ClientConnectorError:
            # The connection was never opened, so the request never left (FLOW-07 step 8).
            self._count("error", "connection_failed")
            return Rejected("connection_failed")
        except TimeoutError:
            self._count("timeout", None)
            return Unknown()
        except Exception:
            # A dropped connection after the request left, or anything else unclear.
            self._count("error", "unknown")
            return Unknown()
        ts = response.get("ts")
        self._count("ok", None)
        return Posted(ts=ts if isinstance(ts, str) else "")

    def _refused(self, error: SlackApiError) -> PostOutcome:
        status = getattr(error.response, "status_code", None)
        code = _slack_error(error)
        if isinstance(status, int) and status >= 500:
            self._count("error", f"http_{status}")
            return Unknown()
        if status == 429:
            self._count("rate_limited", "ratelimited")
            return Rejected("ratelimited", _retry_after(error))
        if code in AUTH_INVALID_ERRORS:
            self._count("error", code)
            return AuthInvalid(code)
        if status != 200 or code == "unknown":
            # Not Slack's own "no": a proxy page, an odd status. The post may have happened.
            self._count("error", f"http_{status}")
            return Unknown()
        self._count("error", code)
        return Rejected(code)

    def _count(self, outcome: str, slack_error: str | None) -> None:
        self._telemetry.slack_call(
            method=METHOD,
            outcome=outcome,  # type: ignore[arg-type]
            slack_error=slack_error,
            correlation_id=current_correlation_id(),
        )


def _slack_error(error: SlackApiError) -> str:
    data = getattr(error.response, "data", None)
    if isinstance(data, dict):
        code = data.get("error")
        if isinstance(code, str) and code:
            return code
    return "unknown"


def _retry_after(error: SlackApiError) -> float | None:
    headers = getattr(error.response, "headers", None) or {}
    raw = headers.get("Retry-After")
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None
