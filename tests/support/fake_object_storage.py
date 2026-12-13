"""TS-10 · Fakes for one stored object (tokens or settings): a storage that keeps a version, and
an S3 client stub.

`FakeS3Client` answers like S3 does: an ETag on every object, 412 `PreconditionFailed` for a
failed `If-Match` or `If-None-Match`, `NoSuchKey` for an object that is not there. No AWS call.
"""

import io
import threading
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import ClientError

from slack_translator.infrastructure.object_storage import (
    StorageFailure,
    StoredObject,
    VersionConflict,
)


@dataclass
class FakeObjectStorage:
    """An `ObjectStorage` that counts its calls and can be made to fail or to conflict."""

    data: bytes | None = None
    _counter: int = 0
    version: str | None = None
    reads: int = 0
    writes: int = 0
    write_attempts: int = 0
    fail_reads: int = 0
    fail_writes: int = 0
    conflicts: int = 0
    threads: list[str] = field(default_factory=list)
    backend: str = "fake"

    def read(self) -> StoredObject | None:
        self.threads.append(threading.current_thread().name)
        self.reads += 1
        if self.fail_reads:
            self.fail_reads -= 1
            raise StorageFailure(exception_type="OSError")
        if self.data is None or self.version is None:
            return None
        return StoredObject(self.data, self.version)

    def write(self, data: bytes, expected_version: str | None) -> str:
        self.threads.append(threading.current_thread().name)
        self.write_attempts += 1
        if self.fail_writes:
            self.fail_writes -= 1
            raise StorageFailure
        if self.conflicts:
            self.conflicts -= 1
            self.external_write(self.data if self.data is not None else b"{}")
            raise VersionConflict
        if expected_version != self.version:
            raise VersionConflict
        self.writes += 1
        return self.external_write(data)

    def external_write(self, data: bytes) -> str:
        """Another writer replaces the object."""
        self._counter += 1
        self.data = data
        self.version = f"v{self._counter}"
        return self.version


def client_error(code: str, status: int) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": "provider text that must not leak"},
         "ResponseMetadata": {"HTTPStatusCode": status}},
        "Operation",
    )  # fmt: skip


class FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.puts: list[dict[str, Any]] = []
        self.gets: list[dict[str, Any]] = []
        self.fail_with: ClientError | None = None
        self._counter = 0

    def get_object(self, **arguments: Any) -> dict[str, Any]:
        self.gets.append(arguments)
        if self.fail_with is not None:
            raise self.fail_with
        found = self.objects.get((arguments["Bucket"], arguments["Key"]))
        if found is None:
            raise client_error("NoSuchKey", 404)
        data, etag = found
        return {"Body": io.BytesIO(data), "ETag": etag}

    def put_object(self, **arguments: Any) -> dict[str, Any]:
        self.puts.append(arguments)
        if self.fail_with is not None:
            raise self.fail_with
        address = (arguments["Bucket"], arguments["Key"])
        current = self.objects.get(address)
        if arguments.get("IfNoneMatch") == "*" and current is not None:
            raise client_error("PreconditionFailed", 412)
        if "IfMatch" in arguments and (current is None or current[1] != arguments["IfMatch"]):
            raise client_error("PreconditionFailed", 412)
        self._counter += 1
        etag = f'"etag-{self._counter}"'
        self.objects[address] = (bytes(arguments["Body"]), etag)
        return {"ETag": etag}
