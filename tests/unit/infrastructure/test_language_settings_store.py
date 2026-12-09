"""21.5 to 21.7 · The language settings store over one versioned object (TS-10, criterion 8)."""

import asyncio
import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tests.support.fake_object_storage import FakeObjectStorage
from tests.support.fake_ports import RecordingTelemetry
from tests.support.model_fakes import SteppingClock

from slack_translator.domain.language_settings import ChangeRequest, SettingsState
from slack_translator.domain.languages import LanguageCode, parse_language_seed
from slack_translator.infrastructure.language_settings_store import (
    SettingsOff,
    StoredLanguageSettings,
)
from slack_translator.infrastructure.object_storage import LocalFileStorage

SEED = parse_language_seed("en:team,es:team,ko:customer")
EN = LanguageCode("en")
ADMIN, OTHER = "U0ADMIN01", "U0ADMIN02"
NOW = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)


def make(
    storage: Any = None, *, refresh_every: float = 60
) -> tuple[StoredLanguageSettings, Any, RecordingTelemetry, SteppingClock]:
    storage = storage if storage is not None else FakeObjectStorage()
    telemetry = RecordingTelemetry()
    clock = SteppingClock()
    store = StoredLanguageSettings(
        storage=storage,
        seed=SEED,
        read_language=EN,
        telemetry=telemetry,  # type: ignore[arg-type]
        clock=clock,
        refresh_every=refresh_every,
        now=lambda: NOW,
    )
    return store, storage, telemetry, clock


def stored(*entries: str, history: list[dict[str, Any]] | None = None) -> bytes:
    return json.dumps(
        {
            "schemaVersion": 1,
            "languages": [
                {"code": e.split(":")[0], "name": "x", "role": e.split(":")[1]} for e in entries
            ],
            "updatedBy": None,
            "updatedAt": None,
            "history": history or [],
        }
    ).encode()


def codes(store: StoredLanguageSettings) -> list[tuple[str, str]]:
    return [(lang.code, lang.role) for lang in store.current().languages]


def in_storage(storage: FakeObjectStorage) -> dict[str, Any]:
    assert storage.data is not None
    return json.loads(storage.data)


def add(code: str, role: str = "customer") -> ChangeRequest:
    return ChangeRequest("add", LanguageCode(code), role)  # type: ignore[arg-type]


def reads(telemetry: RecordingTelemetry) -> list[tuple[str, str]]:
    return [(e.fields["source"], e.fields["outcome"]) for e in telemetry.named("settings_read")]


class TestStartup:
    async def test_an_absent_object_is_seeded_only_if_still_absent(self) -> None:
        store, storage, telemetry, _ = make()

        await store.start()

        document = in_storage(storage)
        assert [lang["code"] for lang in document["languages"]] == ["en", "es", "ko"]
        assert (document["updatedBy"], document["updatedAt"]) == (None, None)
        assert document["history"] == [
            {"at": "2026-12-09T10:00:00Z", "by": None, "action": "seed", "code": None, "role": None}
        ]
        assert storage.writes == 1 and store.state() == SettingsState("stored", "ok")
        assert reads(telemetry) == [("startup", "seeded")]
        [loaded] = telemetry.named("settings_loaded")
        assert loaded.fields == {
            "source": "startup",
            "seeded": True,
            "languages": ("team", "team", "customer"),
        }

    async def test_an_empty_object_is_seeded_on_top_of_its_version(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(b"  \n")
        store, _, _, _ = make(storage)

        await store.start()

        assert storage.writes == 1 and in_storage(storage)["schemaVersion"] == 1

    async def test_when_another_writer_seeds_first_its_list_is_used(self) -> None:
        storage = FakeObjectStorage(conflicts=1)
        storage.data, storage.version = None, None
        store, _, telemetry, _ = make(storage)

        # The fake's conflict writes `{}` first: make the other writer's object a real list.
        original = storage.external_write

        def other_writer(_: bytes) -> str:
            return original(stored("en:team", "vi:customer"))

        storage.external_write = other_writer  # type: ignore[method-assign]
        await store.start()

        assert codes(store) == [("en", "team"), ("vi", "customer")]
        assert reads(telemetry) == [("conflict", "loaded")]

    async def test_a_seed_that_cannot_be_written_serves_from_memory_and_is_retried(self) -> None:
        store, storage, telemetry, _ = make(FakeObjectStorage(fail_writes=1))

        await store.start()

        assert codes(store) == [("en", "team"), ("es", "team"), ("ko", "customer")]
        assert store.state() == SettingsState("seed", "unreachable"), "unseeded"
        assert len(telemetry.named("settings_unavailable")) == 1

        await store.refresh()

        assert store.stored and storage.writes == 1
        assert telemetry.named("settings_loaded")[-1].fields["seeded"] is True

    async def test_an_unreachable_object_never_fails_startup(self) -> None:
        store, storage, telemetry, _ = make(FakeObjectStorage(fail_reads=5))

        await store.start()

        assert codes(store) == [("en", "team"), ("es", "team"), ("ko", "customer")]
        assert storage.writes == 0
        [outage] = telemetry.named("settings_unavailable")
        assert outage.fields["source"] == "startup"
        assert outage.fields["detail"].component == "settings"

    async def test_a_valid_object_is_loaded_with_the_catalogs_names(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(stored("en:team", "ru:customer"))
        store, _, telemetry, _ = make(storage)

        await store.start()

        assert [lang.name for lang in store.current().languages] == ["English", "Russian"]
        assert storage.writes == 0, "a valid object is never rewritten at startup"
        assert reads(telemetry) == [("startup", "loaded")]


class TestInvalidObject:
    async def test_the_seed_serves_changes_are_paused_and_nothing_is_written(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(b'{"schemaVersion": 1, "languages": ')
        store, _, telemetry, _ = make(storage)

        await store.start()
        outcome = await store.change(add("vi"), by=ADMIN)

        assert codes(store) == [("en", "team"), ("es", "team"), ("ko", "customer")]
        assert store.state() == SettingsState("seed", "invalid") and outcome == "not_editable"
        assert storage.writes == 0 and storage.data == b'{"schemaVersion": 1, "languages": '
        [invalid] = telemetry.named("settings_invalid")
        assert invalid.fields == {"source": "startup", "reason": "json"}

    async def test_the_last_valid_list_keeps_serving_and_each_version_is_logged_once(
        self,
    ) -> None:
        storage = FakeObjectStorage()
        storage.external_write(stored("en:team", "vi:customer"))
        store, _, telemetry, _ = make(storage)
        await store.start()

        storage.external_write(stored("en:team", "xx:customer"))
        await store.refresh()
        await store.refresh()

        assert codes(store) == [("en", "team"), ("vi", "customer")]
        assert store.state() == SettingsState("stored", "invalid")
        assert [e.fields["reason"] for e in telemetry.named("settings_invalid")] == ["unknown_code"]

        storage.external_write(stored("es:team"))
        await store.refresh()
        assert [e.fields["reason"] for e in telemetry.named("settings_invalid")] == [
            "unknown_code",
            "read_language",
        ]

    async def test_a_fix_by_hand_makes_it_editable_again(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(b"[]")
        store, _, telemetry, _ = make(storage)
        await store.start()

        storage.external_write(stored("en:team", "ja:customer"))
        await store.refresh()

        assert store.state() == SettingsState("stored", "ok")
        assert codes(store) == [("en", "team"), ("ja", "customer")]
        assert await store.change(add("vi"), by=ADMIN) == "saved"
        assert reads(telemetry)[-1] == ("refresh", "loaded")


class TestRefresh:
    async def test_a_new_version_is_swapped_in_and_the_same_version_changes_nothing(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(stored("en:team", "ko:customer"))
        store, _, telemetry, _ = make(storage)
        await store.start()

        await store.refresh()
        storage.external_write(stored("en:team", "ko:customer", "ru:customer"))
        await store.refresh()

        assert codes(store)[-1] == ("ru", "customer")
        assert reads(telemetry) == [
            ("startup", "loaded"),
            ("refresh", "unchanged"),
            ("refresh", "loaded"),
        ]
        assert [e.fields["source"] for e in telemetry.named("settings_loaded")] == [
            "startup",
            "refresh",
        ]

    async def test_an_outage_is_logged_once_and_its_end_is_logged(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(stored("en:team", "ko:customer"))
        store, _, telemetry, _ = make(storage)
        await store.start()

        storage.fail_reads = 3
        for _ in range(3):
            await store.refresh()
        await store.refresh()

        assert codes(store) == [("en", "team"), ("ko", "customer")], "memory kept"
        assert len(telemetry.named("settings_unavailable")) == 1
        assert reads(telemetry).count(("refresh", "error")) == 3, "every failed read is counted"
        assert telemetry.named("settings_loaded")[-1].fields["source"] == "refresh"

    async def test_the_loop_waits_the_ttl_and_survives_a_failure(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(stored("en:team", "ko:customer"))
        store, _, telemetry, clock = make(storage, refresh_every=45)
        rounds = 0
        original = store.refresh

        async def counted() -> None:
            nonlocal rounds
            rounds += 1
            if rounds == 1:
                raise RuntimeError("boom")
            if rounds == 3:
                raise asyncio.CancelledError
            await original()

        store.refresh = counted  # type: ignore[method-assign]
        with contextlib.suppress(asyncio.CancelledError):
            await store.refresh_forever()

        assert clock.sleeps == [45, 45, 45]
        assert telemetry.named("internal_error")[0].fields["exception_type"] == "RuntimeError"


class TestChange:
    async def started(
        self, *entries: str, **storage_options: Any
    ) -> tuple[StoredLanguageSettings, FakeObjectStorage, RecordingTelemetry]:
        storage = FakeObjectStorage()
        storage.external_write(stored(*(entries or ("en:team", "ko:customer"))))
        store, _, telemetry, _ = make(storage)
        await store.start()
        for key, value in storage_options.items():
            setattr(storage, key, value)
        return store, storage, telemetry

    async def test_a_change_is_written_on_top_of_the_version_read(self) -> None:
        store, storage, telemetry = await self.started()
        version = storage.version

        outcome = await store.change(add("vi"), by=ADMIN, correlation_id="c-1")

        assert outcome == "saved"
        document = in_storage(storage)
        assert [lang["code"] for lang in document["languages"]] == ["en", "ko", "vi"]
        assert document["updatedBy"] == ADMIN and document["history"][-1]["code"] == "vi"
        assert storage.version != version and codes(store)[-1] == ("vi", "customer")
        [changed] = telemetry.named("settings_changed")
        assert changed.fields == {
            "correlation_id": "c-1",
            "action": "add",
            "language": "vi",
            "role": "customer",
            "outcome": "saved",
            "attempts": 1,
            "health": None,
        }
        assert telemetry.named("settings_loaded")[-1].fields["languages"] == (
            "team",
            "customer",
            "customer",
        ), "MET-19 follows a save"

    async def test_refusals_and_unchanged_write_nothing(self) -> None:
        store, storage, telemetry = await self.started()

        results = [
            await store.change(add("ko"), by=ADMIN),
            await store.change(ChangeRequest("remove", EN), by=ADMIN),
            await store.change(add("xx"), by=ADMIN),
            await store.change(ChangeRequest("to_team", LanguageCode("vi")), by=ADMIN),
        ]

        assert results == ["unchanged", "reading_language", "unknown_language", "not_listed"]
        assert storage.write_attempts == 0
        assert len(telemetry.named("settings_changed")) == 4, "one line per call"

    async def test_a_conflict_is_read_again_reapplied_and_both_changes_are_kept(self) -> None:
        store, storage, telemetry = await self.started()
        # Someone edits the file by hand between our read and our write.
        store_version = storage.version
        storage.external_write(stored("en:team", "ko:customer", "ru:customer"))
        assert storage.version != store_version

        outcome = await store.change(add("vi"), by=ADMIN)

        assert outcome == "saved"
        assert [lang["code"] for lang in in_storage(storage)["languages"]] == [
            "en",
            "ko",
            "ru",
            "vi",
        ]
        assert telemetry.named("settings_changed")[0].fields["attempts"] == 2
        assert ("conflict", "loaded") in reads(telemetry)

    async def test_after_a_conflict_the_same_change_by_someone_else_is_unchanged(self) -> None:
        store, storage, _ = await self.started()
        storage.external_write(stored("en:team", "ko:customer", "vi:customer"))

        assert await store.change(add("vi"), by=ADMIN) == "unchanged"
        assert storage.writes == 0

    async def test_a_second_conflict_gives_up(self) -> None:
        store, storage, telemetry = await self.started(conflicts=2)

        outcome = await store.change(add("vi"), by=ADMIN)

        assert outcome == "conflict"
        assert storage.write_attempts == 2
        assert telemetry.named("settings_changed")[0].fields["attempts"] == 2

    async def test_a_write_failure_is_unavailable_and_memory_keeps_the_last_version(
        self,
    ) -> None:
        store, _, _ = await self.started(fail_writes=1)
        before = codes(store)

        assert await store.change(add("vi"), by=ADMIN) == "unavailable"
        assert codes(store) == before

    async def test_a_reread_that_finds_the_object_broken_is_not_editable(self) -> None:
        store, storage, _ = await self.started()
        storage.external_write(b"{broken")

        assert await store.change(add("vi"), by=ADMIN) == "not_editable"
        assert storage.data == b"{broken", "never clobber"

    async def test_without_a_stored_version_it_reads_first(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(stored("en:team", "ko:customer"))
        store, _, _, _ = make(storage)
        storage.fail_reads = 1
        await store.start()
        assert not store.stored

        assert await store.change(add("vi"), by=ADMIN) == "saved"
        assert [lang["code"] for lang in in_storage(storage)["languages"]] == ["en", "ko", "vi"]

    async def test_without_a_stored_version_and_no_storage_it_is_unavailable(self) -> None:
        store, storage, _, _ = make(FakeObjectStorage(fail_reads=2))
        await store.start()

        assert await store.change(add("vi"), by=ADMIN) == "unavailable"
        assert storage.write_attempts == 0

    async def test_criterion_8_two_admins_at_once_in_one_process(self) -> None:
        store, storage, _ = await self.started()

        outcomes = await asyncio.gather(
            store.change(add("vi"), by=ADMIN),
            store.change(add("ru"), by=OTHER),
        )

        assert outcomes == ["saved", "saved"]
        document = in_storage(storage)
        assert {lang["code"] for lang in document["languages"]} == {"en", "ko", "vi", "ru"}
        assert [(h["by"], h["code"]) for h in document["history"][-2:]] == [
            (ADMIN, "vi"),
            (OTHER, "ru"),
        ]
        assert storage.write_attempts == 2, "one after the other: no conflict in one process"


async def test_criterion_8_two_processes_on_one_local_file(tmp_path: Path) -> None:
    """Two bots (or a bot and a hand edit) on the same real file: the conflict path reapplies."""
    path = tmp_path / "settings.json"
    first, _, _, _ = make(LocalFileStorage(path, prefix=".settings-"))
    second, _, telemetry, _ = make(LocalFileStorage(path, prefix=".settings-"))
    await first.start()
    await second.start()

    assert await first.change(add("vi"), by=ADMIN) == "saved"
    assert await second.change(add("ru"), by=OTHER) == "saved"

    document = json.loads(path.read_bytes())
    assert [lang["code"] for lang in document["languages"]] == ["en", "es", "ko", "vi", "ru"]
    assert telemetry.named("settings_changed")[0].fields["attempts"] == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["settings.json"]  # noqa: ASYNC240


class TestSettingsOff:
    async def test_the_seed_serves_and_nothing_can_change(self) -> None:
        telemetry = RecordingTelemetry()
        off = SettingsOff(SEED, telemetry)  # type: ignore[arg-type]

        assert off.current().languages == SEED
        assert off.state() == SettingsState("seed", "off") and not off.state().editable
        assert await off.change(add("vi"), by=ADMIN, correlation_id="c-9") == "not_editable"
        [changed] = telemetry.named("settings_changed")
        assert (changed.fields["outcome"], changed.fields["health"]) == ("not_editable", "off")


class TestState:
    """21.18 (D-4): origin and health, read from memory only."""

    async def test_an_unreachable_store_still_tries_a_save_and_a_good_write_heals_it(
        self,
    ) -> None:
        storage = FakeObjectStorage()
        storage.external_write(stored("en:team", "ko:customer"))
        store, _, _, _ = make(storage)
        await store.start()
        storage.fail_reads = 1
        await store.refresh()
        assert store.state() == SettingsState("stored", "unreachable")
        assert store.state().editable

        assert await store.change(add("vi"), by=ADMIN) == "saved"
        assert store.state() == SettingsState("stored", "ok")

    async def test_a_failed_write_makes_it_unreachable(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(stored("en:team", "ko:customer"))
        store, _, _, _ = make(storage)
        await store.start()
        storage.fail_writes = 1

        assert await store.change(add("vi"), by=ADMIN) == "unavailable"
        assert store.state() == SettingsState("stored", "unreachable")

    async def test_unreachable_from_the_start_serves_the_seed(self) -> None:
        store, _, _, _ = make(FakeObjectStorage(fail_reads=1))
        await store.start()
        assert store.state() == SettingsState("seed", "unreachable")

    async def test_invalid_refuses_with_no_storage_call_and_names_the_health(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(b"[]")
        store, _, telemetry, _ = make(storage)
        await store.start()
        calls = (storage.reads, storage.write_attempts)

        assert await store.change(add("vi"), by=ADMIN) == "not_editable"
        assert (storage.reads, storage.write_attempts) == calls
        assert not store.state().editable
        assert telemetry.named("settings_changed")[0].fields["health"] == "invalid"
