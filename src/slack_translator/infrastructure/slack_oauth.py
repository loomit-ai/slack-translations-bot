# pyright: basic
"""FLOW-06 steps 4.3 to 4.5 · The two Slack calls of authorization: `oauth.v2.access` and
`auth.revoke`.

Each call has a 5-second limit and no retry: a second exchange of the same code cannot succeed, and
a revoke that fails is reported to the caller, which counts it. No error carries the code, the
client secret, a token or Slack's answer.
"""

import asyncio
from typing import Any, Final, cast

from pydantic import SecretStr
from slack_sdk.web.async_client import AsyncWebClient

from slack_translator.domain.authorization import OAuthExchangeFailed, OAuthGrant
from slack_translator.domain.tokens import UserToken

CALL_LIMIT: Final = 5.0


class SlackOAuth:
    def __init__(
        self,
        *,
        client_id: str,
        client_secret: SecretStr,
        redirect_url: str,
        api_base_url: str,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_url = redirect_url
        self._api_base_url = api_base_url
        self._client = AsyncWebClient(
            base_url=api_base_url, timeout=int(CALL_LIMIT), retry_handlers=[]
        )

    async def exchange(self, code: str) -> OAuthGrant:
        failed = False
        answer: Any = None
        exception_type: str | None = None
        slack_error: str | None = None
        try:
            async with asyncio.timeout(CALL_LIMIT):
                answer = await self._client.oauth_v2_access(
                    client_id=self._client_id,
                    client_secret=self._client_secret.get_secret_value(),
                    code=code,
                    redirect_uri=self._redirect_url,
                )
        except Exception as error:
            failed = True
            exception_type = type(error).__name__
            # An `ok: false` answer: keep Slack's error code only (B-01 M1).
            slack_error = _error_code(getattr(getattr(error, "response", None), "data", None))
        # Raised outside the handler, so the library's exception never rides along.
        grant = None if failed else _grant_of(answer)
        if grant is None:
            if not failed:
                slack_error = _error_code(getattr(answer, "data", answer))
            raise OAuthExchangeFailed(slack_error=slack_error, exception_type=exception_type)
        return grant

    async def revoke(self, token: UserToken) -> bool:
        client = AsyncWebClient(
            token=token.reveal(), base_url=self._api_base_url, timeout=int(CALL_LIMIT),
            retry_handlers=[],
        )  # fmt: skip
        try:
            async with asyncio.timeout(CALL_LIMIT):
                answer = await client.auth_revoke()
            return bool(answer.get("ok")) and bool(answer.get("revoked", True))
        except Exception:
            return False


def _grant_of(answer: Any) -> OAuthGrant | None:
    data = _object(getattr(answer, "data", answer))
    if data is None or data.get("ok") is not True:
        return None
    user = _object(data.get("authed_user"))
    team = _object(data.get("team"))
    if user is None or team is None:
        return None
    user_id, token = user.get("id"), user.get("access_token")
    token_type, scope, team_id = user.get("token_type"), user.get("scope"), team.get("id")
    if not all(isinstance(v, str) and v for v in (user_id, token, token_type, scope, team_id)):
        return None
    return OAuthGrant(
        user_id=cast(str, user_id),
        team_id=cast(str, team_id),
        token=UserToken(cast(str, token)),
        token_type=cast(str, token_type),
        scope=tuple(part.strip() for part in cast(str, scope).split(",") if part.strip()),
    )


def _error_code(data: object) -> str | None:
    """Slack's `error` field when it is a short code; the telemetry checks its shape again."""
    found = _object(data)
    code = found.get("error") if found is not None else None
    return code if isinstance(code, str) and 0 < len(code) <= 80 else None


def _object(value: object) -> dict[str, Any] | None:
    return cast(dict[str, Any], value) if isinstance(value, dict) else None
