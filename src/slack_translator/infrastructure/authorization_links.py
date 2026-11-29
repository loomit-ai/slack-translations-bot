"""IF-09 · Authorization links with a signed state (ADR-011, FLOW-06 step 3).

The state is `base64url(payload).base64url(HMAC-SHA256)`. It is accepted only if the signature
matches (constant-time compare), it has not expired, it comes from this run of the bot and its
nonce has not completed an authorization. Nothing is logged here, and the state is never part of
an exception.
"""

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Callable
from typing import Any, Final, cast
from urllib.parse import urlencode

from pydantic import SecretStr

from slack_translator.domain.authorization import (
    REQUIRED_SCOPE,
    STATE_LIFETIME,
    AuthorizationState,
)
from slack_translator.domain.ports import Clock

AUTHORIZE_URL: Final = "https://slack.com/oauth/v2/authorize"
MAX_STATE_LENGTH: Final = 1024
_USER_ID: Final = re.compile(r"[UW][A-Z0-9]{2,31}")
_DRAFT_ID: Final = re.compile(r"[A-Za-z0-9_-]{22}")
_NONCE: Final = re.compile(r"[A-Za-z0-9_-]{22}")
_TEXT: Final = re.compile(r"[A-Za-z0-9_-]+")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes | None:
    if not _TEXT.fullmatch(text):
        return None
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        return None


class SignedAuthorizationLinks:
    def __init__(
        self,
        *,
        client_id: str,
        redirect_url: str,
        state_secret: SecretStr,
        clock: Clock,
        team_id: Callable[[], str | None],
    ) -> None:
        self._client_id = client_id
        self._redirect_url = redirect_url
        self._key = state_secret.get_secret_value().encode()
        self._clock = clock
        self._team_id = team_id
        self._run_id = secrets.token_urlsafe(16)
        self._used: dict[str, float] = {}

    def link_for(self, user_id: str, draft_id: str) -> str:
        if not _USER_ID.fullmatch(user_id) or not _DRAFT_ID.fullmatch(draft_id):
            raise ValueError("a link needs a Slack user ID and a draft ID")
        payload = {
            "u": user_id,
            "d": draft_id,
            "n": secrets.token_urlsafe(16),
            "e": self._clock.now() + STATE_LIFETIME,
            "r": self._run_id,
        }
        body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        query = {
            "client_id": self._client_id,
            "user_scope": REQUIRED_SCOPE,
            "redirect_uri": self._redirect_url,
            "state": f"{body}.{_b64(self._sign(body))}",
        }
        team = self._team_id()
        if team is not None:
            query["team"] = team
        return f"{AUTHORIZE_URL}?{urlencode(query)}"

    def read_state(self, state: str) -> AuthorizationState | None:
        if not state or len(state) > MAX_STATE_LENGTH:
            return None
        body, separator, signature = state.partition(".")
        given = _unb64(signature) if separator else None
        if given is None or not hmac.compare_digest(given, self._sign(body)):
            return None
        raw = _unb64(body)
        if raw is None:
            return None
        parsed = self._parse(raw)
        if parsed is None or parsed.expires_at <= self._clock.now():
            return None
        self._forget_old_nonces()
        return None if parsed.nonce in self._used else parsed

    def mark_used(self, state: AuthorizationState) -> None:
        self._forget_old_nonces()
        self._used[state.nonce] = state.expires_at

    def _sign(self, body: str) -> bytes:
        return hmac.new(self._key, body.encode(), hashlib.sha256).digest()

    def _parse(self, raw: bytes) -> AuthorizationState | None:
        try:
            decoded: object = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(decoded, dict):
            return None
        payload = cast(dict[str, Any], decoded)
        user, draft, nonce = payload.get("u"), payload.get("d"), payload.get("n")
        expires, run = payload.get("e"), payload.get("r")
        if not (
            isinstance(user, str)
            and isinstance(draft, str)
            and isinstance(nonce, str)
            and isinstance(expires, int | float)
            and not isinstance(expires, bool)
            and run == self._run_id
        ):
            return None
        if not (
            _USER_ID.fullmatch(user) and _DRAFT_ID.fullmatch(draft) and _NONCE.fullmatch(nonce)
        ):
            return None
        return AuthorizationState(user, draft, nonce, float(expires))

    def _forget_old_nonces(self) -> None:
        now = self._clock.now()
        for nonce in [n for n, expires in self._used.items() if expires <= now]:
            del self._used[nonce]
