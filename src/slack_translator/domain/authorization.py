"""IF-09 and ADR-011 · One-time authorization: the signed state and what the callback needs.

The state binds the link to one member and one draft, expires in ten minutes, belongs to one run
of the bot and works once. Nothing here holds a secret in a message, a repr or an exception.
"""

from dataclasses import dataclass
from typing import Final, Protocol

from slack_translator.domain.tokens import UserToken

STATE_LIFETIME: Final = 600.0
REQUIRED_SCOPE: Final = "chat:write"


@dataclass(frozen=True, slots=True)
class AuthorizationState:
    user_id: str
    draft_id: str
    nonce: str
    expires_at: float


class AuthorizationLinks(Protocol):
    def link_for(self, user_id: str, draft_id: str) -> str:
        """The Slack authorize address with a signed state for this member and draft."""
        ...

    def read_state(self, state: str) -> AuthorizationState | None:
        """None when the state is forged, expired, used or from before a restart."""
        ...

    def mark_used(self, state: AuthorizationState) -> None:
        """A state completes at most one authorization."""
        ...


@dataclass(frozen=True, slots=True)
class OAuthGrant:
    """What Slack answered to a valid code: who authorized and for which workspace."""

    user_id: str
    team_id: str
    token: UserToken
    token_type: str
    scope: tuple[str, ...]


class OAuthExchangeFailed(Exception):
    """Slack did not give a usable answer to the code. The message is fixed and carries nothing.

    B-01 M1: `slack_error` is Slack's own error code (`bad_redirect_uri`, `invalid_code`, …) when
    it sent one; `exception_type` is the class name of the cause. Neither carries the code, the
    client secret, a token or Slack's answer.
    """

    def __init__(
        self, *, slack_error: str | None = None, exception_type: str | None = None
    ) -> None:
        super().__init__("the authorization could not be completed")
        self.slack_error = slack_error
        self.exception_type = exception_type


class SlackAuthorization(Protocol):
    async def exchange(self, code: str) -> OAuthGrant:
        """`oauth.v2.access`: 5 seconds, no retry. Raises `OAuthExchangeFailed`."""
        ...

    async def revoke(self, token: UserToken) -> bool:
        """`auth.revoke` for a token that must not stay valid. True when Slack confirmed."""
        ...
