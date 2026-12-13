"""IF-08, ADR-012 · The only way anything is posted in a member's name.

`UserReplyPoster.post` takes the draft that `DraftStore.claim` returned, never loose arguments, so
nothing can be posted that was not claimed. It never retries and has exactly four outcomes.
"""

from dataclasses import dataclass
from typing import Final, Protocol

from slack_translator.domain.drafts import Draft
from slack_translator.domain.tokens import UserToken

# Slack's answers that mean the stored token can no longer post (FLOW-07 step 8, 20.10).
AUTH_INVALID_ERRORS: Final = frozenset(
    {"token_revoked", "invalid_auth", "account_inactive", "not_authed", "missing_scope"}
)


@dataclass(frozen=True, slots=True)
class Posted:
    """Slack answered `ok: true`. `ts` is the posted reply's timestamp."""

    ts: str


@dataclass(frozen=True, slots=True)
class Rejected:
    """Slack said no, or the connection could not be opened at all. Nothing was posted."""

    slack_error: str
    retry_after: float | None = None


@dataclass(frozen=True, slots=True)
class AuthInvalid:
    """Slack refused the member's token. Nothing was posted."""

    slack_error: str


@dataclass(frozen=True, slots=True)
class Unknown:
    """No clear answer: the reply may be in the thread (decision 16). Never retried by the bot."""


PostOutcome = Posted | Rejected | AuthInvalid | Unknown


class UserReplyPoster(Protocol):
    async def post(self, token: UserToken, claimed: Draft) -> PostOutcome: ...


class Permalinks(Protocol):
    """`chat.getPermalink` for "View thread" and "View sent reply" (20.6): best effort, limited
    to 2 seconds, `None` on any failure."""

    async def permalink(self, channel: str, ts: str) -> str | None: ...
