"""20.10, 21.5 (CR-16) · The two homes of one versioned object: a local file and S3 (TS-10)."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from tests.support.fake_object_storage import FakeS3Client, client_error

from slack_translator.infrastructure.object_storage import (
    CONNECT_TIMEOUT,
    MAX_ATTEMPTS,
    READ_TIMEOUT,
    LocalFileStorage,
    S3Storage,
    StorageConfigError,
    StorageFailure,
    VersionConflict,
    build_s3_storage,
)


class TestLocalFile:
    def test_a_missing_file_is_no_object(self, tmp_path: Path) -> None:
        assert LocalFileStorage(tmp_path / "tokens.json").read() is None

    def test_the_first_write_needs_no_version_and_the_file_is_owner_only(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "private" / "tokens.json"
        storage = LocalFileStorage(path)

        version = storage.write(b'{"a":1}', None)

        stored = storage.read()
        assert stored is not None and stored.data == b'{"a":1}' and stored.version == version
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert sorted(os.listdir(path.parent)) == ["tokens.json"], "no temporary file is left"

    def test_a_write_on_the_version_read_succeeds_and_changes_the_version(
        self, tmp_path: Path
    ) -> None:
        storage = LocalFileStorage(tmp_path / "tokens.json")
        first = storage.write(b"one", None)

        second = storage.write(b"two", first)

        assert second != first
        stored = storage.read()
        assert stored is not None and stored.data == b"two"

    @pytest.mark.parametrize("expected", [None, "not-the-version"])
    def test_a_write_on_another_version_conflicts_and_changes_nothing(
        self, tmp_path: Path, expected: str | None
    ) -> None:
        storage = LocalFileStorage(tmp_path / "tokens.json")
        storage.write(b"one", None)

        with pytest.raises(VersionConflict):
            storage.write(b"two", expected)

        stored = storage.read()
        assert stored is not None and stored.data == b"one"

    def test_writing_an_absent_file_on_a_version_conflicts(self, tmp_path: Path) -> None:
        with pytest.raises(VersionConflict):
            LocalFileStorage(tmp_path / "tokens.json").write(b"x", "v1")

    def test_a_path_that_cannot_be_written_is_a_storage_failure(self, tmp_path: Path) -> None:
        blocker = tmp_path / "blocker"
        blocker.write_text("a file where a folder should be")

        with pytest.raises(StorageFailure) as raised:
            LocalFileStorage(blocker / "tokens.json").write(b"x", None)

        assert str(raised.value) == "the storage failed"

    def test_an_unreadable_file_is_a_storage_failure(self, tmp_path: Path) -> None:
        directory = tmp_path / "tokens.json"
        directory.mkdir()

        with pytest.raises(StorageFailure):
            LocalFileStorage(directory).read()

    def test_a_relative_path_is_refused(self) -> None:
        with pytest.raises(StorageConfigError):
            LocalFileStorage(Path("tokens.json"))

    def test_a_path_inside_a_git_repository_must_be_ignored(self, tmp_path: Path) -> None:
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

        with pytest.raises(StorageConfigError):
            LocalFileStorage(tmp_path / "tokens.json")

        (tmp_path / ".gitignore").write_text("tokens.json\n")
        LocalFileStorage(tmp_path / "tokens.json")

    def test_a_path_outside_git_is_accepted(self, tmp_path: Path) -> None:
        LocalFileStorage(tmp_path / "nested" / "tokens.json")


# F05-1 · Each process adds 1 to a counter with conditional writes and retries on a conflict. A
# write that passes the version check in two processes at once loses an increment.
_COUNTER = """
import sys
from pathlib import Path
from slack_translator.infrastructure.object_storage import LocalFileStorage, VersionConflict

storage = LocalFileStorage(Path(sys.argv[1]))
saved = 0
while saved < int(sys.argv[2]):
    current = storage.read()
    value = int(current.data) if current is not None else 0
    try:
        storage.write(str(value + 1).encode(), current.version if current is not None else None)
    except VersionConflict:
        continue
    saved += 1
"""


class TestLocalFileAcrossProcesses:
    def test_f05_1_two_processes_never_both_save_on_one_version(self, tmp_path: Path) -> None:
        path, rounds, writers = tmp_path / "counter.json", 150, 4
        processes = [
            subprocess.Popen([sys.executable, "-c", _COUNTER, str(path), str(rounds)])
            for _ in range(writers)
        ]
        assert [p.wait(timeout=120) for p in processes] == [0] * writers

        assert int(path.read_bytes()) == rounds * writers, "an increment was lost"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["counter.json"]

    def test_f05_2_an_unreadable_folder_above_is_a_clean_config_error(self, tmp_path: Path) -> None:
        locked = tmp_path / "locked"
        (locked / "inner").mkdir(parents=True)
        locked.chmod(0)
        try:
            with pytest.raises(StorageConfigError) as raised:
                LocalFileStorage(locked / "inner" / "settings.json")
        finally:
            locked.chmod(0o700)
        assert str(raised.value) == "a folder on the file's path cannot be read"
        assert str(tmp_path) not in str(raised.value)
        assert raised.value.__cause__ is None and raised.value.__context__ is None


BUCKET, KEY, KMS = "x3m-tokens", "slack/tokens.json", "arn:aws:kms:eu-west-1:1:key/abc"


class TestS3:
    def storage(self) -> tuple[S3Storage, FakeS3Client]:
        client = FakeS3Client()
        return S3Storage(client, BUCKET, KEY, KMS), client

    def test_an_object_that_is_not_there_is_no_object(self) -> None:
        storage, _ = self.storage()
        assert storage.read() is None

    def test_the_first_write_is_encrypted_with_the_key_and_only_if_absent(self) -> None:
        storage, client = self.storage()

        version = storage.write(b"one", None)

        [put] = client.puts
        assert put["ServerSideEncryption"] == "aws:kms" and put["SSEKMSKeyId"] == KMS
        assert put["IfNoneMatch"] == "*" and "IfMatch" not in put
        assert (put["Bucket"], put["Key"], put["Body"]) == (BUCKET, KEY, b"one")
        stored = storage.read()
        assert stored is not None and stored.version == version and stored.data == b"one"

    def test_without_a_key_no_encryption_header_is_sent(self) -> None:
        client = FakeS3Client()
        storage = S3Storage(client, BUCKET, "slack/settings.json", None)

        storage.write(b"one", None)

        [put] = client.puts
        assert "ServerSideEncryption" not in put and "SSEKMSKeyId" not in put
        assert put["IfNoneMatch"] == "*"

    def test_a_later_write_names_the_version_it_read(self) -> None:
        storage, client = self.storage()
        first = storage.write(b"one", None)

        storage.write(b"two", first)

        assert client.puts[1]["IfMatch"] == first and "IfNoneMatch" not in client.puts[1]

    def test_a_write_on_a_stale_version_conflicts_and_changes_nothing(self) -> None:
        storage, client = self.storage()
        storage.write(b"one", None)

        with pytest.raises(VersionConflict):
            storage.write(b"two", '"stale"')
        with pytest.raises(VersionConflict):
            storage.write(b"three", None)

        stored = storage.read()
        assert stored is not None and stored.data == b"one"
        assert client.objects[(BUCKET, KEY)][0] == b"one"

    @pytest.mark.parametrize(
        "error",
        [client_error("AccessDenied", 403), client_error("InternalError", 500), RuntimeError("x")],
    )
    def test_any_other_failure_is_a_storage_failure_without_the_providers_text(
        self, error: Exception
    ) -> None:
        storage, client = self.storage()
        client.fail_with = error if isinstance(error, ClientError) else None
        if client.fail_with is None:
            client.get_object = lambda **_: (_ for _ in ()).throw(error)  # type: ignore[method-assign]
            client.put_object = lambda **_: (_ for _ in ()).throw(error)  # type: ignore[method-assign]

        for call in (storage.read, lambda: storage.write(b"x", None)):
            with pytest.raises(StorageFailure) as raised:
                call()
            assert str(raised.value) == "the storage failed"
            assert "provider text" not in str(raised.value)
            assert raised.value.__cause__ is None

    def test_the_real_client_has_the_contracts_limits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")

        storage = build_s3_storage(BUCKET, KEY, KMS)

        config = storage._client.meta.config  # pyright: ignore[reportPrivateUsage]
        assert (config.connect_timeout, config.read_timeout) == (CONNECT_TIMEOUT, READ_TIMEOUT)
        assert config.retries["total_max_attempts"] == MAX_ATTEMPTS
        assert (CONNECT_TIMEOUT, READ_TIMEOUT, MAX_ATTEMPTS) == (3, 5, 2)
