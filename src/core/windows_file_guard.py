from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import secrets
import sys
from tempfile import NamedTemporaryFile


GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
FILE_BEGIN = 0

ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_SHARING_VIOLATION = 32
ERROR_LOCK_VIOLATION = 33
ERROR_ALREADY_EXISTS = 183

_READ_CHUNK_SIZE = 65536
_BACKUP_MAX_ATTEMPTS = 16
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class FileGuardError(OSError):
    """Base exception for Windows guarded file operations."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "file_guard_error",
        winerror: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.guard_winerror = winerror


class FileConflictError(FileGuardError):
    """Raised when the target file changed or disappeared concurrently."""

    def __init__(self, message: str, *, winerror: int | None = None) -> None:
        super().__init__(message, error_code="file_conflict", winerror=winerror)


class FileAlreadyExistsError(FileGuardError):
    """Raised when atomic creation detects an already-existing target."""

    def __init__(self, message: str, *, winerror: int | None = None) -> None:
        super().__init__(message, error_code="file_already_exists", winerror=winerror)


class FileLockedError(FileGuardError):
    """Raised when the target file cannot be exclusively opened for writing."""

    def __init__(self, message: str, *, winerror: int | None = None) -> None:
        super().__init__(message, error_code="file_locked", winerror=winerror)


class BackupVerificationError(FileGuardError):
    """Raised when creating or verifying an exclusive backup fails."""

    def __init__(self, message: str, *, winerror: int | None = None) -> None:
        super().__init__(message, error_code="backup_verification_failed", winerror=winerror)


class FileWriteError(FileGuardError):
    """Raised when writing, flushing, or verifying a guarded file fails."""

    def __init__(self, message: str, *, winerror: int | None = None) -> None:
        super().__init__(message, error_code="file_write_failed", winerror=winerror)


@dataclass(frozen=True)
class ExclusiveUpdateResult:
    target_path: Path
    previous_sha256: str
    new_sha256: str
    backup_path: Path | None = None


def compute_bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_kernel32() -> ctypes.WinDLL:
    if sys.platform != "win32":
        raise FileGuardError(
            "windows_file_guard requires Windows",
            error_code="unsupported_platform",
        )
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p

    kernel32.MoveFileExW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    ]
    kernel32.MoveFileExW.restype = wintypes.BOOL

    kernel32.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL

    kernel32.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = wintypes.BOOL

    kernel32.SetFilePointerEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_int64),
        wintypes.DWORD,
    ]
    kernel32.SetFilePointerEx.restype = wintypes.BOOL

    kernel32.SetEndOfFile.argtypes = [ctypes.c_void_p]
    kernel32.SetEndOfFile.restype = wintypes.BOOL

    kernel32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
    kernel32.FlushFileBuffers.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    return kernel32


_KERNEL32: ctypes.WinDLL | None = None


def _get_kernel32() -> ctypes.WinDLL:
    global _KERNEL32
    if _KERNEL32 is None:
        _KERNEL32 = _load_kernel32()
    return _KERNEL32


def _cleanup_temp(temp_path: Path | None) -> None:
    if temp_path is None:
        return
    try:
        temp_path.unlink(missing_ok=True)
    except OSError:
        pass


def _seek_handle_start(kernel32: ctypes.WinDLL, handle: int) -> None:
    new_pos = ctypes.c_int64(0)
    ok = kernel32.SetFilePointerEx(handle, 0, ctypes.byref(new_pos), FILE_BEGIN)
    if not ok:
        err = ctypes.get_last_error()
        raise FileWriteError(
            f"SetFilePointerEx failed (winerror={err})",
            winerror=err,
        )


def _read_all_from_handle(kernel32: ctypes.WinDLL, handle: int) -> bytes:
    _seek_handle_start(kernel32, handle)
    chunks: list[bytes] = []
    buffer = ctypes.create_string_buffer(_READ_CHUNK_SIZE)
    bytes_read = wintypes.DWORD(0)
    while True:
        bytes_read.value = 0
        ok = kernel32.ReadFile(
            handle,
            buffer,
            _READ_CHUNK_SIZE,
            ctypes.byref(bytes_read),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            raise FileWriteError(
                f"ReadFile failed (winerror={err})",
                winerror=err,
            )
        if bytes_read.value == 0:
            break
        chunks.append(buffer.raw[: bytes_read.value])
    return b"".join(chunks)


def _write_all_to_handle(kernel32: ctypes.WinDLL, handle: int, data: bytes) -> None:
    _seek_handle_start(kernel32, handle)
    total = len(data)
    offset = 0
    bytes_written = wintypes.DWORD(0)
    while offset < total:
        chunk = data[offset:]
        bytes_written.value = 0
        ok = kernel32.WriteFile(
            handle,
            chunk,
            len(chunk),
            ctypes.byref(bytes_written),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            raise FileWriteError(
                f"WriteFile failed (winerror={err})",
                winerror=err,
            )
        if bytes_written.value == 0:
            raise FileWriteError("WriteFile wrote 0 bytes")
        offset += bytes_written.value

    if not kernel32.SetEndOfFile(handle):
        err = ctypes.get_last_error()
        raise FileWriteError(
            f"SetEndOfFile failed (winerror={err})",
            winerror=err,
        )
    if not kernel32.FlushFileBuffers(handle):
        err = ctypes.get_last_error()
        raise FileWriteError(
            f"FlushFileBuffers failed (winerror={err})",
            winerror=err,
        )


def _write_and_verify_on_handle(
    kernel32: ctypes.WinDLL,
    handle: int,
    new_bytes: bytes,
    expected_sha256: str,
) -> None:
    _write_all_to_handle(kernel32, handle, new_bytes)
    readback = _read_all_from_handle(kernel32, handle)
    if len(readback) != len(new_bytes) or compute_bytes_sha256(readback) != expected_sha256:
        raise FileWriteError("readback verification after guarded write did not match")


def _try_rollback_on_handle(
    kernel32: ctypes.WinDLL,
    handle: int,
    previous_bytes: bytes,
) -> None:
    try:
        _write_all_to_handle(kernel32, handle, previous_bytes)
    except Exception:
        pass


def atomic_create_new_file(
    target_path: Path | str,
    content_bytes: bytes,
    *,
    temp_prefix: str = "mmd_autoliptool_",
) -> str:
    """Create a new file atomically without overwriting an existing target.

    Writes content to a same-directory temporary file, flushes/fsyncs, verifies
    readback SHA-256, and commits via MoveFileExW(temp, target, 0).
    Returns the SHA-256 hex digest of the written content.
    """
    if not isinstance(content_bytes, (bytes, bytearray)):
        raise TypeError("content_bytes must be bytes")
    payload = bytes(content_bytes)
    expected_sha256 = compute_bytes_sha256(payload)
    target = Path(target_path)
    kernel32 = _get_kernel32()

    temp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            "wb",
            delete=False,
            dir=str(target.parent),
            prefix=temp_prefix,
            suffix=".tmp",
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())

        readback = temp_path.read_bytes()
        if len(readback) != len(payload) or compute_bytes_sha256(readback) != expected_sha256:
            raise FileWriteError("temporary file readback verification failed")
    except FileGuardError:
        _cleanup_temp(temp_path)
        raise
    except OSError as error:
        _cleanup_temp(temp_path)
        raise FileWriteError(str(error)) from error

    ok = kernel32.MoveFileExW(str(temp_path), str(target), 0)
    if not ok:
        err = ctypes.get_last_error()
        _cleanup_temp(temp_path)
        if err == ERROR_ALREADY_EXISTS:
            raise FileAlreadyExistsError(
                f"target file already exists: {target}",
                winerror=err,
            )
        raise FileWriteError(
            f"MoveFileExW failed for {target} (winerror={err})",
            winerror=err,
        )

    return expected_sha256


def create_exclusive_backup(
    source_path: Path | str,
    source_bytes: bytes,
    *,
    suffix_tag: str = "backup",
) -> Path:
    """Create a non-colliding, readback-verified exclusive backup in the same directory."""
    if not isinstance(source_bytes, (bytes, bytearray)):
        raise TypeError("source_bytes must be bytes")
    payload = bytes(source_bytes)
    expected_sha256 = compute_bytes_sha256(payload)
    source = Path(source_path)
    tag = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in suffix_tag) or "backup"

    backup_path: Path | None = None
    for _ in range(_BACKUP_MAX_ATTEMPTS):
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        rand4 = secrets.token_hex(2)
        candidate = source.parent / f"{source.name}.{tag}.{timestamp}.{rand4}.bak"
        try:
            atomic_create_new_file(
                candidate,
                payload,
                temp_prefix=f"{source.stem}_{tag}_",
            )
            backup_path = candidate
            break
        except FileAlreadyExistsError:
            continue
        except FileGuardError as error:
            raise BackupVerificationError(
                f"failed to create exclusive backup for {source}: {error}",
                winerror=error.guard_winerror,
            ) from error

    if backup_path is None:
        raise BackupVerificationError(
            f"failed to allocate non-colliding backup path for {source}"
        )

    try:
        readback = backup_path.read_bytes()
    except OSError as error:
        raise BackupVerificationError(
            f"failed to read back backup file {backup_path}: {error}"
        ) from error

    if len(readback) != len(payload) or compute_bytes_sha256(readback) != expected_sha256:
        raise BackupVerificationError(
            f"backup readback verification mismatch for {backup_path}"
        )

    return backup_path


def exclusive_verified_update(
    target_path: Path | str,
    *,
    expected_sha256: str | None = None,
    build_new_bytes: Callable[[bytes], bytes],
    backup_tag: str | None = None,
) -> ExclusiveUpdateResult:
    """Exclusively hold target_path (FILE_SHARE_READ), verify hash, optionally backup, and update.

    While the handle is held, external writers, deletes, and os.replace calls are blocked
    by the Windows kernel while external readers remain allowed.
    """
    target = Path(target_path)
    kernel32 = _get_kernel32()
    handle = kernel32.CreateFileW(
        str(target),
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle is None or handle == _INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        if err in (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION, ERROR_ACCESS_DENIED):
            raise FileLockedError(
                f"target file is locked or access denied: {target} (winerror={err})",
                winerror=err,
            )
        if err in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
            raise FileConflictError(
                f"target file does not exist: {target} (winerror={err})",
                winerror=err,
            )
        raise FileWriteError(
            f"CreateFileW failed for {target} (winerror={err})",
            winerror=err,
        )

    try:
        current_bytes = _read_all_from_handle(kernel32, handle)
        current_sha256 = compute_bytes_sha256(current_bytes)
        if expected_sha256 is not None and current_sha256 != expected_sha256:
            raise FileConflictError(
                f"target file content changed concurrently: {target}"
            )

        backup_path: Path | None = None
        if backup_tag is not None:
            backup_path = create_exclusive_backup(
                target,
                current_bytes,
                suffix_tag=backup_tag,
            )

        raw_new_bytes = build_new_bytes(current_bytes)
        if not isinstance(raw_new_bytes, (bytes, bytearray)):
            raise TypeError("build_new_bytes must return bytes")
        new_bytes = bytes(raw_new_bytes)
        new_sha256 = compute_bytes_sha256(new_bytes)

        try:
            _write_and_verify_on_handle(kernel32, handle, new_bytes, new_sha256)
        except Exception:
            _try_rollback_on_handle(kernel32, handle, current_bytes)
            raise

        return ExclusiveUpdateResult(
            target_path=target,
            previous_sha256=current_sha256,
            new_sha256=new_sha256,
            backup_path=backup_path,
        )
    finally:
        kernel32.CloseHandle(handle)


__all__ = [
    "BackupVerificationError",
    "ExclusiveUpdateResult",
    "FileAlreadyExistsError",
    "FileConflictError",
    "FileGuardError",
    "FileLockedError",
    "FileWriteError",
    "atomic_create_new_file",
    "compute_bytes_sha256",
    "create_exclusive_backup",
    "exclusive_verified_update",
]
