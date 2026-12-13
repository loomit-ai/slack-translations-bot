# pyright: basic
"""20.6 · "View thread" and "View sent reply" links: `chat.getPermalink`, best effort.

One lookup per link, limited to 2 seconds. Any failure means no link; the card still names the
member and the channel.
"""

import asyncio
from typing import Final

from slack_sdk.web.async_client import AsyncWebClient

from slack_translator.domain.call_context import current_correlation_id
from slack_translator.domain.ports import Telemetry

PERMALINK_TIMEOUT: Final = 2.0
METHOD: Final = "chat.getPermalink"


class SlackPermalinks:
    def __init__(self, client: AsyncWebClient, telemetry: Telemetry) -> None:
        self._client = client
        self._telemetry = telemetry

    async def permalink(self, channel: str, ts: str) -> str | None:
        try:
            async with asyncio.timeout(PERMALINK_TIMEOUT):
                response = await self._client.chat_getPermalink(channel=channel, message_ts=ts)
        except TimeoutError:
            self._count("timeout")
            return None
        except Exception:
            self._count("error")
            return None
        link = response.get("permalink")
        if not isinstance(link, str) or not link.startswith("https://"):
            self._count("error")
            return None
        self._count("ok")
        return link

    def _count(self, outcome: str) -> None:
        self._telemetry.slack_call(
            method=METHOD,
            outcome=outcome,  # type: ignore[arg-type]
            correlation_id=current_correlation_id(),
        )
