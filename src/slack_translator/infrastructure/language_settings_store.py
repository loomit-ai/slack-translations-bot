"""IF-11 · `LanguageSettings` over one versioned object (ADR-015, 21.5 to 21.7, CR-18).

Every reader gets the list from memory, so reading, offers and replies never wait for storage.
The object is read once at startup, then every `CONFIG_CACHE_TTL` by `refresh`. Changes go
through one writer at a time, on top of the version last read and validated, with one retry after
a conflict (FLOW-11). The bot never writes over an object it found invalid (never clobber): until
someone fixes it by hand, `state().health` is `invalid` and the last valid list keeps serving.

Storage calls run off the event loop. Nothing here logs a user ID, the object's text or the
storage's answer: events carry fixed categories and counts only.
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal

from slack_translator.domain.errors import FailureDetail
from slack_translator.domain.language_settings import (
    ChangeRequest,
    LanguageList,
    SettingsOrigin,
    SettingsState,
    seeded_list,
    with_catalog_names,
)
from slack_translator.domain.language_settings import apply_change as apply_rules
from slack_translator.domain.languages import ConfiguredLanguage, LanguageCode
from slack_translator.domain.ports import (
    ChangeOutcome,
    Clock,
    SettingsSource,
    Telemetry,
)
from slack_translator.infrastructure.object_storage import (
    ObjectStorage,
    StorageFailure,
    StoredObject,
    VersionConflict,
)
from slack_translator.infrastructure.settings_file import parse, serialize

_Read = Literal["ok", "invalid", "failed"]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class SettingsOff:
    """No `SETTINGS_URI` (21.5): the seed serves the whole run, nothing is read or written."""

    def __init__(self, seed: tuple[ConfiguredLanguage, ...], telemetry: Telemetry) -> None:
        self._list = with_catalog_names(
            LanguageList(languages=seed, updated_by=None, updated_at=None, history=())
        )
        self._telemetry = telemetry

    def current(self) -> LanguageList:
        return self._list

    def state(self) -> SettingsState:
        return SettingsState(origin="seed", health="off")

    async def change(
        self, request: ChangeRequest, *, by: str, correlation_id: str | None = None
    ) -> ChangeOutcome:
        self._telemetry.settings_changed(
            correlation_id=correlation_id,
            action=request.action,
            language=request.code,
            role=request.role,
            outcome="not_editable",
            attempts=1,
            health="off",
        )
        return "not_editable"


class StoredLanguageSettings:
    def __init__(
        self,
        *,
        storage: ObjectStorage,
        seed: tuple[ConfiguredLanguage, ...],
        read_language: LanguageCode,
        telemetry: Telemetry,
        clock: Clock,
        refresh_every: float,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._storage = storage
        self._seed = seed
        self._read_language = read_language
        self._telemetry = telemetry
        self._clock = clock
        self._refresh_every = refresh_every
        self._now = now
        # Until a valid object is read, the seed serves (21.6), and nothing is stored under it.
        self._list = with_catalog_names(
            LanguageList(languages=seed, updated_by=None, updated_at=None, history=())
        )
        self._version: str | None = None
        self._invalid_version: str | None = None
        self._invalid = False
        self._outage = False
        self._lock = asyncio.Lock()

    # LanguageSettings

    def current(self) -> LanguageList:
        return self._list

    def state(self) -> SettingsState:
        origin: SettingsOrigin = "stored" if self._version is not None else "seed"
        if self._invalid:
            return SettingsState(origin, "invalid")
        return SettingsState(origin, "unreachable" if self._outage else "ok")

    @property
    def stored(self) -> bool:
        """Whether memory holds a version that is in storage (false while unseeded or unread)."""
        return self._version is not None

    async def change(
        self, request: ChangeRequest, *, by: str, correlation_id: str | None = None
    ) -> ChangeOutcome:
        async with self._lock:
            outcome, attempts = await self._change(request, by)
        self._telemetry.settings_changed(
            correlation_id=correlation_id,
            action=request.action,
            language=request.code,
            role=request.role,
            outcome=outcome,
            attempts=attempts,
            health=self.state().health if outcome == "not_editable" else None,
        )
        return outcome

    # Startup and refresh (21.6)

    async def start(self) -> None:
        """Read once before Slack connects. Never raises: on any problem the seed serves and
        `refresh` keeps trying."""
        async with self._lock:
            await self._load("startup")

    async def refresh(self) -> None:
        async with self._lock:
            await self._load("refresh")

    async def refresh_forever(self) -> None:
        """Every `CONFIG_CACHE_TTL` until cancelled at shutdown. A failure never ends the loop."""
        while True:
            await self._clock.sleep(self._refresh_every)
            try:
                await self.refresh()
            except Exception as error:
                self._telemetry.internal_error(
                    exception_type=type(error).__name__, correlation_id=None
                )

    # Inside the lock

    async def _change(self, request: ChangeRequest, by: str) -> tuple[ChangeOutcome, int]:
        if self._invalid:
            return "not_editable", 1
        if self._version is None:
            # The last read failed, or the seed was never written: read (and seed) first.
            if await self._load("change") == "failed" or self._version is None:
                return "unavailable", 1
            if self._invalid:
                return "not_editable", 1
        for attempt in (1, 2):
            changed = apply_rules(
                self._list, request, read_language=self._read_language, by=by, at=self._now()
            )
            if changed is None:
                return "unchanged", attempt
            if isinstance(changed, str):
                return changed, attempt
            written = await self._write(changed, self._version, "change")
            if written == "ok":
                self._loaded("change", seeded=False)
                return "saved", attempt
            if written == "failed":
                return "unavailable", attempt
            if attempt == 2:
                return "conflict", attempt
            # Conflict: adopt what is stored now, then apply the change again on top of it.
            read = await self._load("conflict")
            if read == "failed":
                return "unavailable", attempt
            if read == "invalid":
                return "not_editable", attempt
        raise AssertionError("unreachable")  # pragma: no cover

    async def _load(self, source: SettingsSource) -> _Read:
        """One read. Adopts a new valid version, seeds an absent object, and refuses an invalid
        one. Logs an outage once when it starts and `settings.loaded` when it ends."""
        try:
            stored = await asyncio.to_thread(self._storage.read)
        except StorageFailure as error:
            self._telemetry.settings_read(source=source, outcome="error")
            if not self._outage:
                self._outage = True
                self._telemetry.settings_unavailable(
                    source=source, detail=self._detail("read", error)
                )
            return "failed"
        ended_outage, self._outage = self._outage, False

        if stored is None or not stored.data.strip():
            return await self._seed_object(source, stored)

        parsed = parse(stored.data, read_language=self._read_language)
        if isinstance(parsed, str):
            self._telemetry.settings_read(source=source, outcome="invalid")
            self._invalid = True
            if stored.version != self._invalid_version:
                self._invalid_version = stored.version
                self._telemetry.settings_invalid(source=source, reason=parsed)
            return "invalid"

        self._invalid = False
        self._invalid_version = None
        if stored.version == self._version:
            self._telemetry.settings_read(source=source, outcome="unchanged")
            if ended_outage:
                self._loaded(source, seeded=False)
            return "ok"
        self._list, self._version = parsed, stored.version
        self._telemetry.settings_read(source=source, outcome="loaded")
        self._loaded(source, seeded=False)
        return "ok"

    async def _seed_object(self, source: SettingsSource, stored: StoredObject | None) -> _Read:
        """An absent or empty object: write the seed (`If-None-Match: *`, or `If-Match` on the
        empty object's version). A conflict means another writer created it: read that once."""
        seeded = seeded_list(self._seed, at=self._now())
        written = await self._write(seeded, stored.version if stored is not None else None, source)
        if written == "ok":
            self._invalid = False
            self._telemetry.settings_read(source=source, outcome="seeded")
            self._loaded(source, seeded=True)
            return "ok"
        if written == "conflict" and source != "conflict":
            return await self._load("conflict")
        # Unseeded: the seed serves from memory and the next refresh tries again.
        self._telemetry.settings_read(source=source, outcome="error")
        return "failed"

    async def _write(
        self, list_: LanguageList, expected_version: str | None, source: SettingsSource
    ) -> Literal["ok", "conflict", "failed"]:
        data = serialize(list_)
        checked = parse(data, read_language=self._read_language)
        if isinstance(checked, str):
            # The same validator guards every write (21.4); a refusal here is a bug, not a save.
            self._telemetry.internal_error(
                exception_type="InvalidSettingsWrite", correlation_id=None
            )
            return "failed"
        try:
            version = await asyncio.to_thread(self._storage.write, data, expected_version)
        except VersionConflict:
            return "conflict"
        except StorageFailure as error:
            # Same rule as reads: one line when an outage starts; the next good read ends it.
            if not self._outage:
                self._outage = True
                self._telemetry.settings_unavailable(
                    source=source, detail=self._detail("write", error)
                )
            return "failed"
        self._list, self._version = checked, version
        self._outage = False
        return "ok"

    def _loaded(self, source: SettingsSource, *, seeded: bool) -> None:
        self._telemetry.settings_loaded(
            source=source,
            seeded=seeded,
            languages=tuple(lang.role for lang in self._list.languages),
        )

    def _detail(self, operation: str, error: StorageFailure) -> FailureDetail:
        return FailureDetail(
            component="settings",
            operation=operation,
            error_category="storage_failed",
            exception_type=error.exception_type,
            backend=self._storage.backend,
            object_exists=error.exists,
        )
