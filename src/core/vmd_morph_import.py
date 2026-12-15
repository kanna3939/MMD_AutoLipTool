from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import math
import os
from pathlib import Path
import stat
import struct
from typing import BinaryIO

from .extended_model_profiles import (
    ExtendedProfileContractError,
    MAX_MORPHS_PER_VOWEL,
    TargetMorphMapping,
    normalize_extended_weight,
    validate_target_morph_name,
)


VMD_HEADER_0002 = b"Vocaloid Motion Data 0002\x00\x00\x00\x00\x00"
VMD_HEADER_SIZE = 30
VMD_MODEL_NAME_SIZE = 20
VMD_BONE_RECORD_SIZE = 111
VMD_MORPH_RECORD_SIZE = 23
VMD_MORPH_NAME_SIZE = 15

VMD_IMPORT_MAX_FILE_BYTES = 128 * 1024 * 1024
VMD_IMPORT_MAX_BONE_RECORDS = 1_000_000
VMD_IMPORT_MAX_MORPH_RECORDS = 1_000_000
VMD_IMPORT_MAX_FRAME_CANDIDATES = 10_000
VMD_IMPORT_DEFAULT_FRAME_NO = 0
VMD_FRAME_NO_MAX = 0xFFFF_FFFF

_MORPH_CHUNK_RECORDS = 4096
_MORPH_RECORD_STRUCT = struct.Struct("<15sIf")
_UINT32_STRUCT = struct.Struct("<I")


class VmdMorphImportError(ValueError):
    """Raised when external VMD morph import fails validation or reading."""

    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.details = dict(details) if details is not None else None


@dataclass(frozen=True)
class VmdMorphCandidate:
    name: str
    encoded_name: bytes
    weight: float
    frame_no: int


@dataclass(frozen=True)
class VmdMorphImportResult:
    vmd_path: Path
    target_frame: int
    bone_record_count: int
    morph_record_count: int
    candidates: tuple[VmdMorphCandidate, ...]
    file_size: int
    tail_skipped: bool

    @property
    def has_candidates(self) -> bool:
        return bool(self.candidates)


def _check_cancelled(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise VmdMorphImportError("cancelled", "VMD import was cancelled")


def _read_exact(handle: BinaryIO, size: int) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        raise VmdMorphImportError(
            "truncated_file",
            f"unexpected end of file while reading {size} bytes (got {len(data)})",
        )
    return data


def _fstat_identity(fd: int) -> tuple[int, int, int, int]:
    st = os.fstat(fd)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _decode_morph_name_field(raw_name: bytes) -> tuple[str, bytes]:
    nul_index = raw_name.find(b"\x00")
    if nul_index != -1:
        trailing = raw_name[nul_index:]
        if any(byte != 0 for byte in trailing):
            raise VmdMorphImportError(
                "invalid_morph_name_padding",
                "morph name field contains non-zero bytes after NUL terminator",
            )
        name_bytes = raw_name[:nul_index]
    else:
        name_bytes = raw_name

    if not name_bytes:
        raise VmdMorphImportError(
            "invalid_morph_name",
            "morph name is empty",
        )

    try:
        decoded_name = name_bytes.decode("shift_jis", errors="strict")
    except UnicodeDecodeError as error:
        raise VmdMorphImportError(
            "invalid_morph_name_encoding",
            f"morph name is not valid strict Shift-JIS: {error}",
        ) from error

    try:
        reencoded = validate_target_morph_name(decoded_name, "morph_name")
    except ExtendedProfileContractError as error:
        mapped_code = (
            "invalid_morph_name_encoding"
            if error.error_code == "target_morph_name_encoding_invalid"
            else "invalid_morph_name"
        )
        raise VmdMorphImportError(mapped_code, str(error)) from error

    return (decoded_name, reencoded)


def _normalize_morph_weight(raw_weight: float) -> float:
    if not math.isfinite(raw_weight) or not (0.0 <= raw_weight <= 1.0):
        raise VmdMorphImportError(
            "invalid_morph_value",
            f"morph weight must be a finite value between 0.0 and 1.0 (got {raw_weight!r})",
        )
    return 0.0 if raw_weight == 0.0 else float(raw_weight)


def parse_vmd_morph_candidates(
    vmd_path: Path | str,
    *,
    target_frame: int = VMD_IMPORT_DEFAULT_FRAME_NO,
    cancel_check: Callable[[], bool] | None = None,
) -> VmdMorphImportResult:
    """Parse an external MMD Vocaloid Motion Data 0002 VMD and extract target_frame morphs.

    Note: Sections after the morph section (camera, light, self-shadow, display/IK, etc.)
    are intentionally skipped and their structural integrity is not validated.
    """
    if type(target_frame) is not int or not (0 <= target_frame <= VMD_FRAME_NO_MAX):
        raise VmdMorphImportError(
            "invalid_frame_no",
            f"target_frame must be an integer between 0 and {VMD_FRAME_NO_MAX}",
        )

    path = Path(vmd_path)
    _check_cancelled(cancel_check)

    try:
        handle = path.open("rb")
    except FileNotFoundError as error:
        raise VmdMorphImportError(
            "file_not_found",
            f"VMD file not found: {path}",
        ) from error
    except IsADirectoryError as error:
        raise VmdMorphImportError(
            "not_regular_file",
            f"VMD path is not a regular file: {path}",
        ) from error
    except OSError as error:
        raise VmdMorphImportError(
            "read_failed",
            f"failed to open VMD file {path}: {error}",
        ) from error

    try:
        st_start = os.fstat(handle.fileno())
        if not stat.S_ISREG(st_start.st_mode):
            raise VmdMorphImportError(
                "not_regular_file",
                f"VMD path is not a regular file: {path}",
            )
        file_size = st_start.st_size
        if file_size > VMD_IMPORT_MAX_FILE_BYTES:
            raise VmdMorphImportError(
                "file_too_large",
                f"VMD file size ({file_size} bytes) exceeds limit ({VMD_IMPORT_MAX_FILE_BYTES} bytes)",
                details={"file_size": file_size, "max_bytes": VMD_IMPORT_MAX_FILE_BYTES},
            )
        start_identity = (
            st_start.st_dev,
            st_start.st_ino,
            st_start.st_size,
            st_start.st_mtime_ns,
        )

        _check_cancelled(cancel_check)

        # Header (30B) + Model Name (20B)
        header = _read_exact(handle, VMD_HEADER_SIZE)
        if header != VMD_HEADER_0002:
            raise VmdMorphImportError(
                "invalid_header",
                "VMD header is not 'Vocaloid Motion Data 0002'",
            )
        _read_exact(handle, VMD_MODEL_NAME_SIZE)

        # Bone Section: uint32 count + seek skip (111 * count)
        (bone_count,) = _UINT32_STRUCT.unpack(_read_exact(handle, 4))
        if bone_count > VMD_IMPORT_MAX_BONE_RECORDS:
            raise VmdMorphImportError(
                "bone_count_exceeded",
                f"bone record count ({bone_count}) exceeds limit ({VMD_IMPORT_MAX_BONE_RECORDS})",
                details={"bone_count": bone_count, "max_bone_records": VMD_IMPORT_MAX_BONE_RECORDS},
            )
        bone_bytes = bone_count * VMD_BONE_RECORD_SIZE
        current_offset = handle.tell()
        if bone_bytes > file_size - current_offset:
            raise VmdMorphImportError(
                "truncated_file",
                "VMD file is truncated in bone section",
            )
        _check_cancelled(cancel_check)
        if bone_bytes > 0:
            handle.seek(bone_bytes, os.SEEK_CUR)

        # Morph Section: uint32 count + chunked streaming validation (23 * count)
        (morph_count,) = _UINT32_STRUCT.unpack(_read_exact(handle, 4))
        if morph_count > VMD_IMPORT_MAX_MORPH_RECORDS:
            raise VmdMorphImportError(
                "morph_count_exceeded",
                f"morph record count ({morph_count}) exceeds limit ({VMD_IMPORT_MAX_MORPH_RECORDS})",
                details={
                    "morph_count": morph_count,
                    "max_morph_records": VMD_IMPORT_MAX_MORPH_RECORDS,
                },
            )
        morph_bytes = morph_count * VMD_MORPH_RECORD_SIZE
        current_offset = handle.tell()
        if morph_bytes > file_size - current_offset:
            raise VmdMorphImportError(
                "truncated_file",
                "VMD file is truncated in morph section",
            )

        seen_frame_name: set[tuple[int, str]] = set()
        seen_encoded_to_name: dict[bytes, str] = {}
        matched_candidates: list[VmdMorphCandidate] = []

        remaining = morph_count
        while remaining > 0:
            _check_cancelled(cancel_check)
            batch_count = min(remaining, _MORPH_CHUNK_RECORDS)
            chunk = _read_exact(handle, batch_count * VMD_MORPH_RECORD_SIZE)
            for raw_name, frame_no, raw_weight in _MORPH_RECORD_STRUCT.iter_unpack(chunk):
                decoded_name, encoded_name = _decode_morph_name_field(raw_name)
                existing_name = seen_encoded_to_name.get(encoded_name)
                if existing_name is not None and existing_name != decoded_name:
                    raise VmdMorphImportError(
                        "encoded_name_collision",
                        "distinct morph names collide in Shift-JIS bytes",
                    )
                seen_encoded_to_name[encoded_name] = decoded_name

                frame_name_key = (frame_no, decoded_name)
                if frame_name_key in seen_frame_name:
                    raise VmdMorphImportError(
                        "duplicate_morph_record",
                        f"duplicate morph record for frame {frame_no} and morph {decoded_name!r}",
                        details={"frame_no": frame_no, "morph_name": decoded_name},
                    )
                seen_frame_name.add(frame_name_key)

                weight = _normalize_morph_weight(raw_weight)

                if frame_no == target_frame:
                    if len(matched_candidates) >= VMD_IMPORT_MAX_FRAME_CANDIDATES:
                        raise VmdMorphImportError(
                            "candidate_limit_exceeded",
                            f"morph candidates at frame {target_frame} exceed limit ({VMD_IMPORT_MAX_FRAME_CANDIDATES})",
                            details={
                                "target_frame": target_frame,
                                "max_candidates": VMD_IMPORT_MAX_FRAME_CANDIDATES,
                            },
                        )
                    matched_candidates.append(
                        VmdMorphCandidate(
                            name=decoded_name,
                            encoded_name=encoded_name,
                            weight=weight,
                            frame_no=frame_no,
                        )
                    )
            remaining -= batch_count

        end_offset = handle.tell()
        tail_skipped = end_offset < file_size

        _check_cancelled(cancel_check)
        end_identity = _fstat_identity(handle.fileno())
        if end_identity != start_identity:
            raise VmdMorphImportError(
                "file_changed_during_read",
                "VMD file changed while being read",
            )

        matched_candidates.sort(key=lambda item: item.encoded_name)
        return VmdMorphImportResult(
            vmd_path=path,
            target_frame=target_frame,
            bone_record_count=bone_count,
            morph_record_count=morph_count,
            candidates=tuple(matched_candidates),
            file_size=file_size,
            tail_skipped=tail_skipped,
        )
    except OSError as error:
        raise VmdMorphImportError(
            "read_failed",
            f"I/O error while reading VMD file {path}: {error}",
        ) from error
    finally:
        handle.close()


def build_target_morph_mappings_from_selection(
    candidates: Sequence[VmdMorphCandidate],
    selected_names: Sequence[str],
) -> tuple[TargetMorphMapping, ...]:
    """Convert user-selected VMD candidates (1..8) into TargetMorphMapping under Q1.

    Note: Per MS37-B2 contract, this validates individual TargetMorphMapping weights (0.0..1.0)
    and selection count (1..MAX_MORPHS_PER_VOWEL without auto-truncation). Rejecting an
    all-zero-weight enabled vowel rule is enforced by LogicalVowelRule / profile validation.
    """
    if isinstance(selected_names, (str, bytes, bytearray)):
        raise VmdMorphImportError(
            "invalid_selection",
            "selected_names must be a sequence of morph names",
        )
    selected_tuple = tuple(selected_names)
    if not selected_tuple:
        raise VmdMorphImportError(
            "empty_selection",
            "at least one morph candidate must be selected",
        )
    if len(selected_tuple) > MAX_MORPHS_PER_VOWEL:
        raise VmdMorphImportError(
            "selection_limit_exceeded",
            f"cannot select more than {MAX_MORPHS_PER_VOWEL} morphs (got {len(selected_tuple)})",
            details={
                "selected_count": len(selected_tuple),
                "max_morphs_per_vowel": MAX_MORPHS_PER_VOWEL,
            },
        )

    candidate_by_name: dict[str, VmdMorphCandidate] = {}
    for candidate in candidates:
        if not isinstance(candidate, VmdMorphCandidate):
            raise VmdMorphImportError(
                "invalid_candidate",
                "candidates must contain VmdMorphCandidate items",
            )
        candidate_by_name[candidate.name] = candidate

    seen_selected: set[str] = set()
    mappings: list[TargetMorphMapping] = []
    for name in selected_tuple:
        if type(name) is not str or not name:
            raise VmdMorphImportError(
                "unknown_candidate",
                f"invalid selected morph name: {name!r}",
            )
        if name in seen_selected:
            raise VmdMorphImportError(
                "duplicate_selection",
                f"morph candidate selected more than once: {name!r}",
            )
        candidate = candidate_by_name.get(name)
        if candidate is None:
            raise VmdMorphImportError(
                "unknown_candidate",
                f"selected morph name is not in candidates: {name!r}",
            )
        seen_selected.add(name)
        try:
            normalized_weight = normalize_extended_weight(candidate.weight, "target.weight")
            mappings.append(TargetMorphMapping(name=candidate.name, weight=normalized_weight))
        except ExtendedProfileContractError as error:
            raise VmdMorphImportError(error.error_code, str(error)) from error

    return tuple(mappings)


__all__ = [
    "VMD_BONE_RECORD_SIZE",
    "VMD_FRAME_NO_MAX",
    "VMD_HEADER_0002",
    "VMD_HEADER_SIZE",
    "VMD_IMPORT_DEFAULT_FRAME_NO",
    "VMD_IMPORT_MAX_BONE_RECORDS",
    "VMD_IMPORT_MAX_FILE_BYTES",
    "VMD_IMPORT_MAX_FRAME_CANDIDATES",
    "VMD_IMPORT_MAX_MORPH_RECORDS",
    "VMD_MODEL_NAME_SIZE",
    "VMD_MORPH_NAME_SIZE",
    "VMD_MORPH_RECORD_SIZE",
    "VmdMorphCandidate",
    "VmdMorphImportError",
    "VmdMorphImportResult",
    "build_target_morph_mappings_from_selection",
    "parse_vmd_morph_candidates",
]
