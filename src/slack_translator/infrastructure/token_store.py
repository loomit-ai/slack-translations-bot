"""IF-07 · `UserTokenStore` over one versioned object (ADR-010, 20.10).

The bot loads the object once, keeps the tokens in memory, and writes the whole object back on
every change on top of the version it last read. Reading and offering never depend on it: a failed
load leaves the store unavailable, and a Send that needs a token tries again at most every 30
seconds. Storage calls run off the event loop. Nothing here logs a token, an ID or the storage's
answer: failures are counted and named by category only.
"""

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal, cast

from slack_translator.domain.errors import FailureDetail, TokenStoreUnavailable
from slack_translator.domain.ports import Clock, Telemetry
from slack_translator.domain.tokens import UserToken
from slack_translator.infrastructure.token_storage import (
    StorageFailure,
    StoredObject,
    TokenObjectStorage,
    VersionConflict,
)

SCHEMA_VERSION: Final = 1
GRANTED_SCOPE: Final = "chat:write"
RETRY_LOAD_AFTER: Final = 30.0
_USER_ID: Final = re.compile(r"[UW][A-Z0-9]{2,31}")
_TEAM_ID: Final = re.compile(r"T[A-Z0-9]{2,31}")


@dataclass(frozen=True, slots=True)
class _Entry:
    token: UserToken
    scope: str
    granted_at: str


class _InvalidObject(Exception):
    """`category` is `invalid_object`, or `other_workspace` for a valid object of another team.
    `cause` is the class name of the parser's exception, if one was raised."""

    def __init__(self, category: str = "invalid_object", cause: str | None = None) -> None:
        super().__init__(category)
        self.category = category
        self.cause = cause


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ObjectTokenStore:
    def __init__(
        self,
        *,
        storage: TokenObjectStorage,
        telemetry: Telemetry,
        clock: Clock,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._storage = storage
        self._telemetry = telemetry
        self._clock = clock
        self._now = now
        self._team_id: str | None = None
        self._entries: dict[str, _Entry] = {}
        self._version: str | None = None
        self._loaded = False
        self._failed_at: float | None = None
        self._last_failure: FailureDetail | None = None
        self._lock = asyncio.Lock()

    async def start(self, team_id: str) -> None:
        """Load at startup. A failure is counted and is not fatal (20.10)."""
        self._team_id = team_id
        async with self._lock:
            try:
                await self._load()
            except TokenStoreUnavailable:
                return

    async def get(self, user_id: str) -> UserToken | None:
        async with self._lock:
            await self._ensure_loaded()
            entry = self._entries.get(user_id)
        return entry.token if entry is not None else None

    async def put(self, user_id: str, token: UserToken) -> None:
        if not _USER_ID.fullmatch(user_id):
            raise ValueError("user_id must be a Slack user ID")
        granted_at = self._now().astimezone(UTC).isoformat(timespec="seconds")
        entry = _Entry(token, GRANTED_SCOPE, granted_at.replace("+00:00", "Z"))

        def change(entries: dict[str, _Entry]) -> bool:
            entries[user_id] = entry
            return True

        await self._write(change)

    async def delete(self, user_id: str) -> None:
        def change(entries: dict[str, _Entry]) -> bool:
            return entries.pop(user_id, None) is not None

        await self._write(change)

    async def delete_all(self) -> None:
        def change(entries: dict[str, _Entry]) -> bool:
            had = bool(entries)
            entries.clear()
            return had

        await self._write(change)

    async def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        now = self._clock.now()
        if self._failed_at is not None and now - self._failed_at < RETRY_LOAD_AFTER:
            # Inside the pause the cause is still the last read's (B-01).
            raise TokenStoreUnavailable("read", self._last_failure)
        await self._load()

    async def _load(self) -> None:
        try:
            version, entries = await self._read()
        except TokenStoreUnavailable as error:
            self._failed_at = self._clock.now()
            self._last_failure = error.detail
            raise
        self._version, self._entries = version, entries
        self._loaded = True
        self._failed_at = None
        self._last_failure = None
        self._telemetry.tokens_stored(count=len(entries))

    async def _read(self) -> tuple[str | None, dict[str, _Entry]]:
        """One read of the object. A missing object, or one with no content at all (an empty file
        someone created by hand, B-01), is an empty store. An object that fails validation or names
        another workspace is unreadable."""
        # Raised outside the handlers, so no storage exception rides along as context.
        failure: FailureDetail | None = None
        stored: StoredObject | None = None
        entries: dict[str, _Entry] = {}
        try:
            stored = await asyncio.to_thread(self._storage.read)
        except StorageFailure as error:
            failure = self._detail(
                "read", "storage_failed", error.exception_type, exists=error.exists
            )
        if failure is None and stored is not None and stored.data.strip():
            try:
                entries = self._parse(stored.data)
            except _InvalidObject as error:
                failure = self._detail("read", error.category, error.cause, exists=True)
        if failure is not None:
            self._telemetry.token_store_call(
                operation="read",
                outcome="error",
                error_category=failure.error_category,
                detail=failure,
            )
            raise TokenStoreUnavailable("read", failure)
        self._telemetry.token_store_call(operation="read", outcome="ok")
        return (stored.version if stored is not None else None), entries

    async def _write(self, change: Callable[[dict[str, _Entry]], bool]) -> None:
        """Apply `change` to a copy and write it on top of the version last read. On a conflict:
        read again, apply again, write once more. Memory changes only after a write is accepted."""
        async with self._lock:
            await self._ensure_loaded()
            for attempt in (1, 2):
                changed_entries = dict(self._entries)
                if not change(changed_entries):
                    return
                outcome = await self._try_write(changed_entries)
                if outcome == "ok":
                    return
                if attempt == 2:
                    break
                self._version, self._entries = await self._read()
            failure = self._detail("write", "conflict_twice", None, exists=True)
            self._telemetry.token_store_call(
                operation="write", outcome="error", error_category="conflict_twice", detail=failure
            )
            raise TokenStoreUnavailable("write", failure)

    async def _try_write(self, entries: dict[str, _Entry]) -> Literal["ok", "conflict"]:
        data = self._serialize(entries)
        conflict = False
        failure: FailureDetail | None = None
        version = ""
        try:
            version = await asyncio.to_thread(self._storage.write, data, self._version)
        except VersionConflict:
            conflict = True
        except StorageFailure as error:
            failure = self._detail(
                "write", "storage_failed", error.exception_type, exists=error.exists
            )
        if conflict:
            self._telemetry.token_store_call(operation="write", outcome="conflict")
            return "conflict"
        if failure is not None:
            self._telemetry.token_store_call(
                operation="write", outcome="error", error_category="storage_failed", detail=failure
            )
            raise TokenStoreUnavailable("write", failure)
        self._telemetry.token_store_call(operation="write", outcome="ok")
        self._entries, self._version = entries, version
        self._telemetry.tokens_stored(count=len(entries))
        return "ok"

    def _detail(
        self, operation: str, category: str, exception_type: str | None, *, exists: bool | None
    ) -> FailureDetail:
        return FailureDetail(
            component="token_store",
            operation=operation,
            error_category=category,
            exception_type=exception_type,
            backend=self._storage.backend,
            object_exists=exists,
        )

    def _serialize(self, entries: dict[str, _Entry]) -> bytes:
        document = {
            "schemaVersion": SCHEMA_VERSION,
            "teamId": self._team_id,
            "tokens": {
                user_id: {
                    "accessToken": entry.token.reveal(),
                    "scope": entry.scope,
                    "grantedAt": entry.granted_at,
                }
                for user_id, entry in sorted(entries.items())
            },
        }
        return json.dumps(document, separators=(",", ":"), sort_keys=True).encode()

    def _parse(self, data: bytes) -> dict[str, _Entry]:
        try:
            document = _as_object(json.loads(data))
        except ValueError as error:
            raise _InvalidObject(cause=type(error).__name__) from None
        if document is None or document.get("schemaVersion") != SCHEMA_VERSION:
            raise _InvalidObject
        team = document.get("teamId")
        if not isinstance(team, str) or not _TEAM_ID.fullmatch(team):
            raise _InvalidObject
        if team != self._team_id:
            # A valid object of another workspace: never read or overwritten, but named (B-01).
            raise _InvalidObject("other_workspace")
        tokens = _as_object(document.get("tokens"))
        if tokens is None:
            raise _InvalidObject
        entries: dict[str, _Entry] = {}
        for user_id, value in tokens.items():
            raw = _as_object(value)
            if not _USER_ID.fullmatch(user_id) or raw is None:
                raise _InvalidObject
            access, scope, granted = raw.get("accessToken"), raw.get("scope"), raw.get("grantedAt")
            if not (
                isinstance(access, str)
                and isinstance(scope, str)
                and isinstance(granted, str)
                and access.strip()
            ):
                raise _InvalidObject
            try:
                datetime.fromisoformat(granted)
            except ValueError:
                raise _InvalidObject from None
            entries[user_id] = _Entry(UserToken(access), scope, granted)
        return entries


def _as_object(value: object) -> dict[str, Any] | None:
    return cast(dict[str, Any], value) if isinstance(value, dict) else None
