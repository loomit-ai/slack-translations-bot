# pyright: basic
"""20.10, 21.5 (CR-16) · Where one versioned object lives: a local file in development, S3
elsewhere. The members' tokens and the language settings each use one.

Both keep one object and give it a version. `write` succeeds only on top of the version the caller
last read (`If-Match`; `If-None-Match: *` for the first write), so two writers cannot overwrite each
other. Every method is synchronous: `ObjectTokenStore` runs them off the event loop. Nothing here
logs, and no error carries the object, its path or the storage's answer.
"""

import contextlib
import fcntl
import hashlib
import os
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

CONNECT_TIMEOUT: Final = 3
READ_TIMEOUT: Final = 5
MAX_ATTEMPTS: Final = 2


@dataclass(frozen=True, slots=True)
class StoredObject:
    data: bytes
    version: str


class VersionConflict(Exception):
    """The object changed since the caller read it."""


class StorageFailure(Exception):
    """The storage could not be read or written. The message is fixed.

    `exception_type` (the class name of the cause) and `exists` (whether the object is there, when
    known) are for LOG_ERROR_DETAIL; neither can carry a path, a key or the storage's answer.
    """

    def __init__(self, *, exception_type: str | None = None, exists: bool | None = None) -> None:
        super().__init__("the storage failed")
        self.exception_type = exception_type
        self.exists = exists


class StorageConfigError(Exception):
    """The storage is placed where it must not be."""


class ObjectStorage(Protocol):
    @property
    def backend(self) -> str:
        """`file` or `s3`, for LOG_ERROR_DETAIL."""
        ...

    def read(self) -> StoredObject | None:
        """The object, or None when it does not exist yet. Raises `StorageFailure`."""
        ...

    def write(self, data: bytes, expected_version: str | None) -> str:
        """Store `data` on top of `expected_version` (None: only if absent) and return the new
        version. Raises `VersionConflict` or `StorageFailure`."""
        ...


class LocalFileStorage:
    """The same object as an owner-only file, replaced through a temporary file and a rename.

    A hash of the content stands in for the version, so the conflict path is the one S3 runs. The
    file is not encrypted: it is for development, and the path must not be tracked by git.
    `prefix` names the temporary files, so two objects in one folder are told apart.

    The version check and the replace hold an exclusive `flock` on the file's folder, so the
    conditional write holds across processes too (F05-1, 21.5): two bots on one file cannot both
    save on top of the same version. Locking the folder rather than a lock file beside the object
    leaves nothing new in it for git to see. The thread lock keeps one process's writers in line
    before they reach the OS lock.
    """

    @property
    def backend(self) -> str:
        return "file"

    def __init__(self, path: Path, *, prefix: str = ".object-") -> None:
        if not path.is_absolute():
            raise StorageConfigError("the file path must be absolute")
        self._path = path
        self._prefix = prefix
        self._lock = threading.Lock()
        _refuse_tracked_location(path)

    def read(self) -> StoredObject | None:
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise StorageFailure(
                exception_type=type(error).__name__, exists=self._exists()
            ) from None
        return StoredObject(data, _hash(data))

    def _exists(self) -> bool | None:
        try:
            return self._path.exists()
        except OSError:
            return None

    def write(self, data: bytes, expected_version: str | None) -> str:
        with self._lock:
            try:
                self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                folder = os.open(self._path.parent, os.O_RDONLY)
            except OSError as error:
                raise StorageFailure(exception_type=type(error).__name__) from None
            try:
                try:
                    fcntl.flock(folder, fcntl.LOCK_EX)
                except OSError as error:
                    raise StorageFailure(exception_type=type(error).__name__) from None
                return self._replace_if_current(data, expected_version)
            finally:
                os.close(folder)  # closing releases the lock

    def _replace_if_current(self, data: bytes, expected_version: str | None) -> str:
        """Under both locks: the version check, then the replace."""
        current = self.read()
        if (current.version if current is not None else None) != expected_version:
            raise VersionConflict
        try:
            handle, temporary = tempfile.mkstemp(dir=self._path.parent, prefix=self._prefix)
        except OSError as error:
            raise StorageFailure(exception_type=type(error).__name__) from None
        try:
            with os.fdopen(handle, "wb") as out:
                os.fchmod(out.fileno(), 0o600)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, self._path)
        except OSError as error:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise StorageFailure(exception_type=type(error).__name__) from None
        return _hash(data)


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _refuse_tracked_location(path: Path) -> None:
    """The path must be outside a git repository, or ignored by it. A folder on the way that
    cannot be read is a placement error too, named without the path (F05-2, B-01)."""
    for parent in path.parents:
        try:
            in_repository = (parent / ".git").exists()
        except OSError:
            in_repository = None
        if in_repository is None:
            raise StorageConfigError("a folder on the file's path cannot be read")
        if in_repository:
            try:
                ignored = subprocess.run(
                    ["git", "-C", str(parent), "check-ignore", "-q", str(path)],
                    capture_output=True,
                    timeout=5,
                    check=False,
                ).returncode
            except (OSError, subprocess.SubprocessError):
                ignored = 1
            if ignored != 0:
                raise StorageConfigError("the file must be outside git or ignored by it")
            return


_CONFLICT_CODES: Final = frozenset(
    {"PreconditionFailed", "ConditionalRequestConflict", "412", "409"}
)
_MISSING_CODES: Final = frozenset({"NoSuchKey", "NotFound", "404"})


class S3Storage:
    """One S3 object. With `kms_key_id` it is encrypted with SSE-KMS under that key (the tokens,
    THR-01); with None no encryption header is sent and the bucket's default applies (the
    settings, ADR-015).

    `client` is anything with boto3's `get_object` and `put_object`; tests pass a stub that keeps a
    version and answers 412. The version is the object's ETag, treated as opaque.
    """

    @property
    def backend(self) -> str:
        return "s3"

    def __init__(self, client: Any, bucket: str, key: str, kms_key_id: str | None) -> None:
        self._client = client
        self._bucket = bucket
        self._key = key
        self._kms_key_id = kms_key_id

    def read(self) -> StoredObject | None:
        try:
            answer = self._client.get_object(Bucket=self._bucket, Key=self._key)
            data = answer["Body"].read()
            version = str(answer["ETag"])
        except Exception as error:
            if _error_code(error) in _MISSING_CODES:
                return None
            raise StorageFailure(exception_type=type(error).__name__) from None
        return StoredObject(bytes(data), version)

    def write(self, data: bytes, expected_version: str | None) -> str:
        arguments: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": self._key,
            "Body": data,
            "ContentType": "application/json",
        }
        if self._kms_key_id is not None:
            arguments["ServerSideEncryption"] = "aws:kms"
            arguments["SSEKMSKeyId"] = self._kms_key_id
        if expected_version is None:
            arguments["IfNoneMatch"] = "*"
        else:
            arguments["IfMatch"] = expected_version
        try:
            answer = self._client.put_object(**arguments)
            return str(answer["ETag"])
        except Exception as error:
            if _error_code(error) in _CONFLICT_CODES:
                raise VersionConflict from None
            raise StorageFailure(exception_type=type(error).__name__) from None


def _error_code(error: Exception) -> str:
    response = getattr(error, "response", None)
    if not isinstance(response, dict):
        return ""
    code = (response.get("Error") or {}).get("Code")
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return str(code or status or "")


def build_s3_storage(bucket: str, key: str, kms_key_id: str | None) -> S3Storage:
    """The real client: 3 s to connect, 5 s to read, at most 2 attempts per call (1 retry)."""
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "s3",
        config=Config(
            connect_timeout=CONNECT_TIMEOUT,
            read_timeout=READ_TIMEOUT,
            # botocore counts retries on top of the first attempt
            retries={"max_attempts": MAX_ATTEMPTS - 1, "mode": "standard"},
        ),
    )
    return S3Storage(client, bucket, key, kms_key_id)
