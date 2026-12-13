# pyright: basic
"""20.10 · A member withdrew the permission, or the app was removed: the tokens go.

`tokens_revoked` names the members whose tokens Slack ended, so they are deleted from the store
(Slack has already ended them). `app_uninstalled` deletes every token. Both are acknowledged by
Bolt before this runs; a store that cannot be written is counted by the store and retried by the
next event, never raised into Slack.
"""

from typing import Any

from slack_bolt.async_app import AsyncApp

from slack_translator.domain.errors import TokenStoreUnavailable
from slack_translator.domain.ports import Telemetry, UserTokenStore

REVOKED = "tokens_revoked"
UNINSTALLED = "app_uninstalled"


def register(app: AsyncApp, *, tokens: UserTokenStore, telemetry: Telemetry) -> None:
    @app.event(REVOKED)
    async def revoked(event: dict[str, Any]) -> None:
        for user in _members(event):
            try:
                await tokens.delete(user)
            except TokenStoreUnavailable:
                continue
            telemetry.token_changed(outcome="deleted", reason="revoked", user_id=user)

    @app.event(UNINSTALLED)
    async def uninstalled(event: dict[str, Any]) -> None:
        try:
            await tokens.delete_all()
        except TokenStoreUnavailable:
            return
        telemetry.token_changed(outcome="deleted", reason="uninstalled", user_id=None)


def _members(event: dict[str, Any]) -> list[str]:
    block = event.get("tokens")
    users = block.get("oauth") if isinstance(block, dict) else None
    if not isinstance(users, list):
        return []
    return [user for user in users if isinstance(user, str)]
