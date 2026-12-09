"""20.10 · The tokens object: load, read from memory, conditional writes, never clobber (TS-10)."""

import asyncio
import json
import threading
from datetime import UTC, datetime

import pytest
from tests.support.fake_object_storage import FakeObjectStorage
from tests.support.fake_ports import RecordingTelemetry
from tests.support.model_fakes import SteppingClock

from slack_translator.domain.errors import TokenStoreUnavailable
from slack_translator.domain.tokens import UserToken
from slack_translator.infrastructure.token_store import RETRY_LOAD_AFTER, ObjectTokenStore

TEAM = "T0HOME"
ANA, BEN = "U0ANA", "U0BEN"
SECRET_A, SECRET_B = "xoxp-secret-ana", "xoxp-secret-ben"
NOW = datetime(2026, 11, 28, 20, 10, 0, tzinfo=UTC)


def make(
    storage: FakeObjectStorage | None = None,
) -> tuple[ObjectTokenStore, FakeObjectStorage, RecordingTelemetry, SteppingClock]:
    storage = storage or FakeObjectStorage()
    telemetry = RecordingTelemetry()
    clock = SteppingClock()
    store = ObjectTokenStore(
        storage=storage,
        telemetry=telemetry,  # type: ignore[arg-type]
        clock=clock,
        now=lambda: NOW,
    )
    return store, storage, telemetry, clock


def document(tokens: dict[str, str], team: str = TEAM) -> bytes:
    body = {
        "schemaVersion": 1,
        "teamId": team,
        "tokens": {
            user: {"accessToken": value, "scope": "chat:write", "grantedAt": "2026-11-28T20:10:00Z"}
            for user, value in tokens.items()
        },
    }
    return json.dumps(body).encode()


def outcomes(telemetry: RecordingTelemetry, operation: str) -> list[str]:
    return [
        e.fields["outcome"]
        for e in telemetry.named("token_store_call")
        if e.fields["operation"] == operation
    ]


class TestLoadAndRead:
    async def test_an_object_that_does_not_exist_yet_is_an_empty_store(self) -> None:
        store, storage, telemetry, _ = make()
        await store.start(TEAM)

        assert await store.get(ANA) is None
        assert storage.reads == 1
        assert telemetry.named("tokens_stored")[-1].fields["count"] == 0

    async def test_tokens_are_read_from_memory_not_from_storage_per_call(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(document({ANA: SECRET_A}))
        store, _, _, _ = make(storage)
        await store.start(TEAM)

        tokens = [await store.get(ANA) for _ in range(5)]

        assert all(t is not None and t.reveal() == SECRET_A for t in tokens)
        assert storage.reads == 1
        assert await store.get(BEN) is None

    async def test_storage_calls_run_off_the_event_loop(self) -> None:
        store, storage, _, _ = make()
        await store.start(TEAM)
        await store.put(ANA, UserToken(SECRET_A))

        assert storage.threads
        assert all(name != threading.current_thread().name for name in storage.threads)

    async def test_startup_does_not_fail_when_storage_is_down(self) -> None:
        storage = FakeObjectStorage(fail_reads=1)
        store, _, telemetry, _ = make(storage)

        await store.start(TEAM)

        assert outcomes(telemetry, "read") == ["error"]
        with pytest.raises(TokenStoreUnavailable):
            await store.get(ANA)

    async def test_a_failed_load_is_retried_at_most_every_30_seconds(self) -> None:
        storage = FakeObjectStorage(fail_reads=2)
        storage.external_write(document({ANA: SECRET_A}))
        store, _, _, clock = make(storage)
        await store.start(TEAM)  # first failure

        for _ in range(3):
            with pytest.raises(TokenStoreUnavailable):
                await store.get(ANA)
        assert storage.reads == 1, "no new attempt inside the 30 seconds"

        await clock.sleep(RETRY_LOAD_AFTER + 1)
        with pytest.raises(TokenStoreUnavailable):  # second scripted failure
            await store.get(ANA)
        assert storage.reads == 2

        await clock.sleep(RETRY_LOAD_AFTER + 1)
        token = await store.get(ANA)
        assert token is not None and token.reveal() == SECRET_A

    @pytest.mark.parametrize(
        "bad",
        [
            b"not json",
            b"[]",
            b'{"schemaVersion":2,"teamId":"T0HOME","tokens":{}}',
            b'{"schemaVersion":1,"teamId":"T0OTHER","tokens":{}}',
            b'{"schemaVersion":1,"tokens":{}}',
            b'{"schemaVersion":1,"teamId":"T0HOME","tokens":[]}',
            b'{"schemaVersion":1,"teamId":"T0HOME","tokens":{"bad id":{}}}',
            b'{"schemaVersion":1,"teamId":"T0HOME","tokens":{"U0ANA":{"accessToken":"  ",'
            b'"scope":"chat:write","grantedAt":"2026-11-28T20:10:00Z"}}}',
            b'{"schemaVersion":1,"teamId":"T0HOME","tokens":{"U0ANA":{"accessToken":"x",'
            b'"scope":"chat:write","grantedAt":"yesterday"}}}',
            b'{"schemaVersion":1,"teamId":"T0HOME","tokens":{"U0ANA":{"accessToken":5,'
            b'"scope":"chat:write","grantedAt":"2026-11-28T20:10:00Z"}}}',
        ],
    )
    async def test_an_invalid_object_is_unreadable_and_is_never_overwritten(
        self, bad: bytes
    ) -> None:
        storage = FakeObjectStorage()
        storage.external_write(bad)
        store, _, telemetry, _ = make(storage)
        await store.start(TEAM)

        with pytest.raises(TokenStoreUnavailable):
            await store.get(ANA)
        with pytest.raises(TokenStoreUnavailable):
            await store.put(ANA, UserToken(SECRET_A))

        assert storage.write_attempts == 0, "the bot writes only on top of a version it has read"
        assert storage.data == bad
        assert outcomes(telemetry, "read")[0] == "error"


class TestWrite:
    async def test_put_writes_the_whole_object_and_get_returns_the_token(self) -> None:
        store, storage, telemetry, _ = make()
        await store.start(TEAM)

        await store.put(ANA, UserToken(SECRET_A))

        assert storage.data is not None
        assert json.loads(storage.data) == {
            "schemaVersion": 1,
            "teamId": TEAM,
            "tokens": {
                ANA: {
                    "accessToken": SECRET_A,
                    "scope": "chat:write",
                    "grantedAt": "2026-11-28T20:10:00Z",
                }
            },
        }
        token = await store.get(ANA)
        assert token is not None and token.reveal() == SECRET_A
        assert outcomes(telemetry, "write") == ["ok"]
        assert telemetry.named("tokens_stored")[-1].fields["count"] == 1

    async def test_tokens_survive_a_restart(self) -> None:
        first, storage, _, _ = make()
        await first.start(TEAM)
        await first.put(ANA, UserToken(SECRET_A))
        await first.put(BEN, UserToken(SECRET_B))

        second, _, _, _ = make(storage)
        await second.start(TEAM)

        assert (await second.get(ANA)) == UserToken(SECRET_A)
        assert (await second.get(BEN)) == UserToken(SECRET_B)

    async def test_the_first_write_is_conditional_on_the_object_not_existing(self) -> None:
        store, storage, _, _ = make()
        await store.start(TEAM)
        storage.external_write(document({BEN: SECRET_B}))  # someone created it meanwhile

        await store.put(ANA, UserToken(SECRET_A))

        assert storage.data is not None
        assert set(json.loads(storage.data)["tokens"]) == {ANA, BEN}, "never clobbered"

    async def test_a_conflict_reads_again_applies_again_and_writes_once_more(self) -> None:
        store, storage, telemetry, _ = make()
        await store.start(TEAM)
        await store.put(ANA, UserToken(SECRET_A))
        storage.external_write(document({ANA: SECRET_A, BEN: SECRET_B}))  # another instance

        await store.put("U0CAL", UserToken("xoxp-secret-cal"))

        assert storage.data is not None
        assert set(json.loads(storage.data)["tokens"]) == {ANA, BEN, "U0CAL"}
        assert outcomes(telemetry, "write") == ["ok", "conflict", "ok"]
        assert (await store.get(BEN)) == UserToken(SECRET_B)

    async def test_a_second_conflict_is_unavailable_and_memory_keeps_its_state(self) -> None:
        store, storage, telemetry, _ = make()
        await store.start(TEAM)
        await store.put(ANA, UserToken(SECRET_A))
        storage.conflicts = 2

        with pytest.raises(TokenStoreUnavailable) as raised:
            await store.put(BEN, UserToken(SECRET_B))

        assert raised.value.operation == "write"
        assert await store.get(BEN) is None
        assert outcomes(telemetry, "write")[-1] == "error"

    async def test_a_failed_write_is_unavailable_and_nothing_changes_in_memory(self) -> None:
        store, storage, _, _ = make()
        await store.start(TEAM)
        await store.put(ANA, UserToken(SECRET_A))
        storage.fail_writes = 1

        with pytest.raises(TokenStoreUnavailable):
            await store.put(BEN, UserToken(SECRET_B))

        assert await store.get(BEN) is None
        assert (await store.get(ANA)) == UserToken(SECRET_A)

    async def test_a_failed_reread_after_a_conflict_is_unavailable(self) -> None:
        store, storage, _, _ = make()
        await store.start(TEAM)
        storage.conflicts = 1
        storage.fail_reads = 1

        with pytest.raises(TokenStoreUnavailable):
            await store.put(ANA, UserToken(SECRET_A))

    async def test_concurrent_puts_are_written_one_at_a_time_and_none_is_lost(self) -> None:
        store, storage, _, _ = make()
        await store.start(TEAM)
        users = [f"U0USER{i:02d}" for i in range(12)]

        await asyncio.gather(*(store.put(u, UserToken(f"xoxp-{u}")) for u in users))

        assert storage.data is not None
        assert set(json.loads(storage.data)["tokens"]) == set(users)
        assert storage.write_attempts == 12

    async def test_a_put_for_something_that_is_not_a_user_id_is_refused(self) -> None:
        store, storage, _, _ = make()
        await store.start(TEAM)

        with pytest.raises(ValueError):
            await store.put("not a user", UserToken(SECRET_A))

        assert storage.write_attempts == 0


class TestDelete:
    async def test_delete_removes_one_member_and_is_idempotent(self) -> None:
        store, storage, _, _ = make()
        await store.start(TEAM)
        await store.put(ANA, UserToken(SECRET_A))
        await store.put(BEN, UserToken(SECRET_B))

        await store.delete(ANA)
        writes = storage.write_attempts
        await store.delete(ANA)
        await store.delete("U0NEVER")

        assert await store.get(ANA) is None
        assert (await store.get(BEN)) == UserToken(SECRET_B)
        assert storage.write_attempts == writes, "removing what is not there writes nothing"
        assert storage.data is not None and set(json.loads(storage.data)["tokens"]) == {BEN}

    async def test_delete_all_empties_the_object(self) -> None:
        store, storage, telemetry, _ = make()
        await store.start(TEAM)
        await store.put(ANA, UserToken(SECRET_A))
        await store.put(BEN, UserToken(SECRET_B))

        await store.delete_all()

        assert await store.get(ANA) is None and await store.get(BEN) is None
        assert storage.data is not None and json.loads(storage.data)["tokens"] == {}
        assert telemetry.named("tokens_stored")[-1].fields["count"] == 0

    async def test_a_delete_that_cannot_be_written_says_so(self) -> None:
        store, storage, _, _ = make()
        await store.start(TEAM)
        await store.put(ANA, UserToken(SECRET_A))
        storage.fail_writes = 1

        with pytest.raises(TokenStoreUnavailable):
            await store.delete(ANA)

        assert (await store.get(ANA)) == UserToken(SECRET_A), "a token not removed must not look so"


class TestNothingLeaks:
    async def test_no_token_in_telemetry_errors_or_the_unavailable_exception(self) -> None:
        store, storage, telemetry, _ = make()
        await store.start(TEAM)
        await store.put(ANA, UserToken(SECRET_A))
        storage.fail_writes = 1
        with pytest.raises(TokenStoreUnavailable) as raised:
            await store.put(BEN, UserToken(SECRET_B))

        seen = [repr(telemetry.events), str(raised.value), repr(raised.value.args)]
        assert raised.value.__cause__ is None and raised.value.__context__ is None
        assert all(SECRET_A not in text and SECRET_B not in text for text in seen)
        assert ANA not in repr(telemetry.named("token_store_call"))


class TestB01EmptyAndDetail:
    """B-01: an empty object is an empty store; a failure says which part failed and how."""

    @pytest.mark.parametrize("empty", [b"", b"  \n", b"\n"])
    async def test_an_empty_object_is_an_empty_store_and_the_first_put_writes_on_it(
        self, empty: bytes
    ) -> None:
        storage = FakeObjectStorage()
        storage.external_write(empty)
        store, _, telemetry, _ = make(storage)
        await store.start(TEAM)

        assert await store.get(ANA) is None
        assert outcomes(telemetry, "read") == ["ok"]

        await store.put(ANA, UserToken(SECRET_A))
        assert storage.data is not None and json.loads(storage.data)["teamId"] == TEAM

    @pytest.mark.parametrize(
        ("bad", "category", "exception"),
        [
            (b"not json", "invalid_object", "JSONDecodeError"),
            (b"[]", "invalid_object", None),
            (b'{"schemaVersion":1,"teamId":"T0OTHER","tokens":{}}', "other_workspace", None),
        ],
    )
    async def test_an_unreadable_object_carries_its_detail(
        self, bad: bytes, category: str, exception: str | None
    ) -> None:
        storage = FakeObjectStorage()
        storage.external_write(bad)
        store, _, telemetry, _ = make(storage)
        await store.start(TEAM)

        with pytest.raises(TokenStoreUnavailable) as caught:
            await store.get(ANA)

        detail = caught.value.detail
        assert detail is not None
        assert (detail.component, detail.operation, detail.error_category) == (
            "token_store",
            "read",
            category,
        )
        assert (detail.backend, detail.object_exists, detail.exception_type) == (
            "fake",
            True,
            exception,
        )
        failed = [e for e in telemetry.named("token_store_call") if e.fields["outcome"] == "error"]
        assert failed[0].fields["error_category"] == category
        assert failed[0].fields["detail"] == detail

    async def test_a_send_inside_the_retry_pause_keeps_the_last_failures_detail(self) -> None:
        storage = FakeObjectStorage()
        storage.external_write(b"not json")
        store, _, _, _ = make(storage)
        await store.start(TEAM)

        with pytest.raises(TokenStoreUnavailable) as caught:
            await store.get(ANA)

        assert storage.reads == 1, "inside the 30 s pause there is no new read"
        assert caught.value.detail is not None
        assert caught.value.detail.error_category == "invalid_object"

    async def test_a_storage_failure_carries_the_storages_exception_class(self) -> None:
        storage = FakeObjectStorage()
        storage.fail_reads = 1
        store, _, _, _ = make(storage)
        await store.start(TEAM)

        with pytest.raises(TokenStoreUnavailable) as caught:
            await store.get(ANA)

        detail = caught.value.detail
        assert detail is not None
        assert (detail.error_category, detail.exception_type) == ("storage_failed", "OSError")
        assert detail.object_exists is None
