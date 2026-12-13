"""FLOW-06 step 4 · The callback of one-time authorization, in the order the contract fixes.

Nothing calls Slack for a state that does not verify. A token that fails a check, or that cannot be
stored, is revoked at Slack and is never kept. The result is only the page the browser shows: the
bot never posts anything on its own after authorization (the member clicks Send again).
"""

from collections.abc import Awaitable, Callable, Collection
from typing import Final, Literal

from slack_translator.actions.translate_message import HomeWorkspace
from slack_translator.domain.authorization import (
    REQUIRED_SCOPE,
    AuthorizationLinks,
    OAuthExchangeFailed,
    OAuthGrant,
    SlackAuthorization,
)
from slack_translator.domain.boundary import membership
from slack_translator.domain.errors import FailureDetail, TokenStoreUnavailable
from slack_translator.domain.messages import UserFacts
from slack_translator.domain.ports import MemberDirectory, Telemetry, UserTokenStore

MAX_CODE_LENGTH: Final = 512

CallbackPage = Literal["authorized", "authorized_draft_gone", "cancelled", "expired", "failed"]
OAuthOutcome = Literal[
    "stored",
    "cancelled",
    "bad_state",
    "user_mismatch",
    "team_mismatch",
    "not_member",
    "exchange_failed",
    "store_failed",
]

# Re-shows the member's preview for the draft (20.6). True when it did, False when the draft is
# gone; None counts as shown. It never posts.
AfterAuthorization = Callable[[str], Awaitable[bool | None]]

# UI-28: the token could not be saved. Posts the private card that offers Authorize again (with a
# fresh link, because the callback consumed the old one) and Cancel. It never posts as the member.
AfterSaveFailure = Callable[[str], Awaitable[None]]


class CompleteAuthorization:
    def __init__(
        self,
        *,
        links: AuthorizationLinks,
        slack: SlackAuthorization,
        tokens: UserTokenStore,
        directory: MemberDirectory,
        home: HomeWorkspace,
        allowed_domains: Collection[str],
        telemetry: Telemetry,
        after_authorization: AfterAuthorization | None = None,
        after_save_failure: AfterSaveFailure | None = None,
    ) -> None:
        self._links = links
        self._slack = slack
        self._tokens = tokens
        self._directory = directory
        self._home = home
        self._allowed_domains = allowed_domains
        self._telemetry = telemetry
        self.after_authorization = after_authorization
        self.after_save_failure = after_save_failure

    async def run(self, *, state: str | None, code: str | None, error: str | None) -> CallbackPage:
        parsed = self._links.read_state(state or "")
        if parsed is None:
            self._telemetry.oauth_finished(outcome="bad_state", user_id=None)
            return "expired"
        user = parsed.user_id
        if error:
            self._telemetry.oauth_finished(outcome="cancelled", user_id=user)
            return "cancelled"

        self._links.mark_used(parsed)
        grant = await self._exchange(code)
        if isinstance(grant, OAuthExchangeFailed):
            return self._failed(
                "exchange_failed",
                user,
                slack_error=grant.slack_error,
                detail=FailureDetail(
                    component="slack",
                    operation="oauth.v2.access",
                    error_category="exchange_failed",
                    exception_type=grant.exception_type,
                ),
            )

        refusal = await self._refusal(grant, user)
        if refusal is not None:
            await self._slack.revoke(grant.token)
            return self._failed(refusal, user)

        failure: TokenStoreUnavailable | None = None
        try:
            await self._tokens.put(user, grant.token)
        except TokenStoreUnavailable as unavailable:
            failure = unavailable
        if failure is not None:
            await self._slack.revoke(grant.token)
            await self._explain_save_failure(parsed.draft_id)
            return self._failed("store_failed", user, detail=failure.detail)

        self._telemetry.token_changed(outcome="stored", reason="authorized", user_id=user)
        self._telemetry.oauth_finished(outcome="stored", user_id=user)
        return await self._resume(parsed.draft_id)

    async def _exchange(self, code: str | None) -> OAuthGrant | OAuthExchangeFailed:
        """The grant, or why there is none. A missing or oversized code costs no call."""
        if not code or len(code) > MAX_CODE_LENGTH:
            return OAuthExchangeFailed()
        try:
            return await self._slack.exchange(code)
        except OAuthExchangeFailed as error:
            return error

    async def _refusal(self, grant: OAuthGrant, user: str) -> OAuthOutcome | None:
        """Why a token Slack just issued must not be kept, or None when every check passes."""
        if grant.user_id != user:
            return "user_mismatch"
        home = self._home.team_id
        if home is None or grant.team_id != home:
            return "team_mismatch"
        if grant.token_type != "user" or REQUIRED_SCOPE not in grant.scope:
            return "exchange_failed"
        facts = await self._facts(user)
        if membership(facts, home, self._allowed_domains) != "member":
            return "not_member"
        return None

    async def _facts(self, user: str) -> UserFacts | None:
        facts: UserFacts | None = None
        try:
            facts = await self._directory.user_facts(user)
        except Exception:
            facts = None
        return facts

    async def _resume(self, draft_id: str) -> CallbackPage:
        if self.after_authorization is None:
            return "authorized"
        shown: bool | None = False
        try:
            shown = await self.after_authorization(draft_id)
        except Exception as error:
            self._telemetry.internal_error(exception_type=type(error).__name__, correlation_id=None)
        return "authorized_draft_gone" if shown is False else "authorized"

    async def _explain_save_failure(self, draft_id: str) -> None:
        if self.after_save_failure is None:
            return
        try:
            await self.after_save_failure(draft_id)
        except Exception as error:
            self._telemetry.internal_error(exception_type=type(error).__name__, correlation_id=None)

    def _failed(
        self,
        outcome: OAuthOutcome,
        user: str,
        *,
        slack_error: str | None = None,
        detail: FailureDetail | None = None,
    ) -> CallbackPage:
        self._telemetry.oauth_finished(
            outcome=outcome, user_id=user, slack_error=slack_error, detail=detail
        )
        return "failed"
