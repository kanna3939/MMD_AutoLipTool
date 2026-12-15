from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import struct
from typing import BinaryIO, Literal
import unicodedata

from .extended_model_profiles import (
    ExtendedProfileContractError,
    validate_target_morph_name,
)


PMX_SIGNATURE = b"PMX "
PMD_SIGNATURE = b"Pmd"

MODEL_IMPORT_MAX_FILE_BYTES = 256 * 1024 * 1024
MODEL_IMPORT_MAX_VERTICES = 5_000_000
MODEL_IMPORT_MAX_SURFACE_INDICES = 20_000_000
MODEL_IMPORT_MAX_TEXTURES = 100_000
MODEL_IMPORT_MAX_MATERIALS = 100_000
MODEL_IMPORT_MAX_BONES = 200_000
MODEL_IMPORT_MAX_IK_LINKS = 1_000
MODEL_IMPORT_MAX_MORPHS = 100_000
MODEL_IMPORT_MAX_TEXT_BYTES = 1 * 1024 * 1024

MODEL_MORPH_PANEL_SYSTEM = 0
MODEL_MORPH_PANEL_EYEBROW = 1
MODEL_MORPH_PANEL_EYE = 2
MODEL_MORPH_PANEL_LIP = 3
MODEL_MORPH_PANEL_OTHER = 4
MODEL_MORPH_SUPPORTED_PANELS: tuple[int, ...] = (
    MODEL_MORPH_PANEL_EYEBROW,
    MODEL_MORPH_PANEL_EYE,
    MODEL_MORPH_PANEL_LIP,
    MODEL_MORPH_PANEL_OTHER,
)
MODEL_MORPH_DEFAULT_PANELS: tuple[int, ...] = (MODEL_MORPH_PANEL_LIP,)

MODEL_MORPH_PANEL_LABELS_JA: dict[int, str] = {
    MODEL_MORPH_PANEL_EYEBROW: "眉",
    MODEL_MORPH_PANEL_EYE: "目",
    MODEL_MORPH_PANEL_LIP: "リップ",
    MODEL_MORPH_PANEL_OTHER: "その他",
}

PROFILE_DISPLAY_NAME_MAX_LENGTH = 100

_CANCEL_POLL_INTERVAL = 4096

_FLOAT32_STRUCT = struct.Struct("<f")
_INT32_STRUCT = struct.Struct("<i")
_UINT32_STRUCT = struct.Struct("<I")
_UINT16_STRUCT = struct.Struct("<H")
_UINT8_STRUCT = struct.Struct("<B")

_PMD_HEADER_MODEL_NAME_BYTES = 20
_PMD_HEADER_COMMENT_BYTES = 256
_PMD_VERTEX_RECORD_BYTES = 38
_PMD_FACE_INDEX_BYTES = 2
_PMD_MATERIAL_RECORD_BYTES = 70
_PMD_BONE_RECORD_BYTES = 39
_PMD_IK_HEADER_STRUCT = struct.Struct("<HHBHI")
_PMD_SKIN_HEADER_STRUCT = struct.Struct("<20sIB")
_PMD_SKIN_VERTEX_BYTES = 16


class ModelMorphImportError(ValueError):
    """Raised when PMX / PMD model morph import fails validation or reading."""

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
class ModelMorphEntry:
    name: str
    encoded_name: bytes
    panel: int
    source_index: int


@dataclass(frozen=True)
class ModelMorphExcludedSummary:
    system_or_base: int = 0
    too_long: int = 0
    encoding_invalid: int = 0
    invalid_name: int = 0
    duplicate_or_collision: int = 0
    unsupported_panel: int = 0

    @property
    def contract_excluded_total(self) -> int:
        return (
            self.too_long
            + self.encoding_invalid
            + self.invalid_name
            + self.duplicate_or_collision
            + self.unsupported_panel
        )


@dataclass(frozen=True)
class ModelMorphImportResult:
    model_path: Path
    model_format: Literal["pmx", "pmd"]
    format_version: str
    raw_model_name: str
    suggested_profile_name: str | None
    morphs: tuple[ModelMorphEntry, ...]
    excluded: ModelMorphExcludedSummary
    total_morph_records: int
    file_size: int
    tail_skipped: bool

    def filter_by_panels(self, panels: Iterable[int]) -> tuple[ModelMorphEntry, ...]:
        allowed = frozenset(panels)
        if not allowed:
            return ()
        return tuple(entry for entry in self.morphs if entry.panel in allowed)


class _MutableExcludedCounters:
    def __init__(self) -> None:
        self.system_or_base = 0
        self.too_long = 0
        self.encoding_invalid = 0
        self.invalid_name = 0
        self.duplicate_or_collision = 0
        self.unsupported_panel = 0

    def to_summary(self) -> ModelMorphExcludedSummary:
        return ModelMorphExcludedSummary(
            system_or_base=self.system_or_base,
            too_long=self.too_long,
            encoding_invalid=self.encoding_invalid,
            invalid_name=self.invalid_name,
            duplicate_or_collision=self.duplicate_or_collision,
            unsupported_panel=self.unsupported_panel,
        )


def normalize_model_display_name(raw_name: str) -> str | None:
    """Normalize a PMX / PMD header model name to satisfy profile display_name contract."""
    if not raw_name:
        return None
    replaced = "".join(
        " " if unicodedata.category(ch) == "Cc" else ch
        for ch in raw_name
    )
    collapsed = " ".join(replaced.split())
    if not collapsed:
        return None
    if len(collapsed) > PROFILE_DISPLAY_NAME_MAX_LENGTH:
        collapsed = collapsed[:PROFILE_DISPLAY_NAME_MAX_LENGTH].strip()
    return collapsed or None


def _check_cancelled(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise ModelMorphImportError("cancelled", "Model morph import was cancelled")


def _fstat_identity(fd: int) -> tuple[int, int, int, int]:
    st = os.fstat(fd)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _read_exact(handle: BinaryIO, size: int) -> bytes:
    if size == 0:
        return b""
    data = handle.read(size)
    if len(data) != size:
        raise ModelMorphImportError(
            "truncated_file",
            f"unexpected end of file while reading {size} bytes (got {len(data)})",
        )
    return data


def _skip_exact(handle: BinaryIO, size: int, file_size: int, section_name: str) -> None:
    if size < 0:
        raise ModelMorphImportError(
            "invalid_header",
            f"negative skip size ({size}) in {section_name}",
        )
    if size == 0:
        return
    current = handle.tell()
    if size > file_size - current:
        raise ModelMorphImportError(
            "truncated_file",
            f"model file is truncated in {section_name}",
        )
    handle.seek(size, os.SEEK_CUR)


def _read_pmx_text_bytes(handle: BinaryIO, file_size: int, field_name: str) -> bytes:
    (byte_len,) = _INT32_STRUCT.unpack(_read_exact(handle, 4))
    if byte_len < 0 or byte_len > MODEL_IMPORT_MAX_TEXT_BYTES:
        raise ModelMorphImportError(
            "invalid_header",
            f"invalid PMX text length ({byte_len}) in {field_name}",
        )
    if byte_len > file_size - handle.tell():
        raise ModelMorphImportError(
            "truncated_file",
            f"PMX file is truncated in {field_name}",
        )
    return _read_exact(handle, byte_len)


def _skip_pmx_text(handle: BinaryIO, file_size: int, field_name: str) -> None:
    (byte_len,) = _INT32_STRUCT.unpack(_read_exact(handle, 4))
    if byte_len < 0 or byte_len > MODEL_IMPORT_MAX_TEXT_BYTES:
        raise ModelMorphImportError(
            "invalid_header",
            f"invalid PMX text length ({byte_len}) in {field_name}",
        )
    _skip_exact(handle, byte_len, file_size, field_name)


def _decode_pmx_text(raw: bytes, encoding_name: str, *, strict: bool) -> str | None:
    if not raw:
        return ""
    try:
        return raw.decode(encoding_name, errors="strict" if strict else "replace")
    except UnicodeDecodeError:
        return None


def _register_candidate_name(
    name: str,
    panel: int,
    source_index: int,
    seen_encoded: set[bytes],
    entries: list[ModelMorphEntry],
    excluded: _MutableExcludedCounters,
) -> None:
    try:
        encoded = validate_target_morph_name(name, "morph_name")
    except ExtendedProfileContractError as error:
        if error.error_code == "target_morph_name_too_long":
            excluded.too_long += 1
        elif error.error_code == "target_morph_name_encoding_invalid":
            excluded.encoding_invalid += 1
        else:
            excluded.invalid_name += 1
        return

    if encoded in seen_encoded:
        excluded.duplicate_or_collision += 1
        return

    seen_encoded.add(encoded)
    entries.append(
        ModelMorphEntry(
            name=name,
            encoded_name=encoded,
            panel=panel,
            source_index=source_index,
        )
    )


def _parse_pmx_stream(
    handle: BinaryIO,
    path: Path,
    file_size: int,
    cancel_check: Callable[[], bool] | None,
) -> ModelMorphImportResult:
    (version_val,) = _FLOAT32_STRUCT.unpack(_read_exact(handle, 4))
    if abs(version_val - 2.0) < 1e-4:
        format_version = "2.0"
    elif abs(version_val - 2.1) < 1e-4:
        format_version = "2.1"
    else:
        raise ModelMorphImportError(
            "unsupported_version",
            f"unsupported PMX version: {version_val!r}",
            details={"version": version_val},
        )

    (globals_count,) = _UINT8_STRUCT.unpack(_read_exact(handle, 1))
    if globals_count < 8:
        raise ModelMorphImportError(
            "invalid_header",
            f"PMX globals length must be at least 8 (got {globals_count})",
        )
    globals_bytes = _read_exact(handle, globals_count)
    encoding_code = globals_bytes[0]
    additional_uv = globals_bytes[1]
    vertex_idx_size = globals_bytes[2]
    texture_idx_size = globals_bytes[3]
    material_idx_size = globals_bytes[4]
    bone_idx_size = globals_bytes[5]
    morph_idx_size = globals_bytes[6]
    rigidbody_idx_size = globals_bytes[7]

    if encoding_code == 0:
        pmx_encoding = "utf-16-le"
    elif encoding_code == 1:
        pmx_encoding = "utf-8"
    else:
        raise ModelMorphImportError(
            "invalid_header",
            f"unsupported PMX text encoding code: {encoding_code}",
        )

    if not (0 <= additional_uv <= 4):
        raise ModelMorphImportError(
            "invalid_header",
            f"invalid PMX additional UV count: {additional_uv}",
        )

    for idx_name, idx_size in (
        ("vertex", vertex_idx_size),
        ("texture", texture_idx_size),
        ("material", material_idx_size),
        ("bone", bone_idx_size),
        ("morph", morph_idx_size),
        ("rigidbody", rigidbody_idx_size),
    ):
        if idx_size not in (1, 2, 4):
            raise ModelMorphImportError(
                "invalid_header",
                f"invalid PMX {idx_name} index size: {idx_size}",
            )

    # Model info
    raw_name_jp_bytes = _read_pmx_text_bytes(handle, file_size, "model_name_jp")
    raw_name_en_bytes = _read_pmx_text_bytes(handle, file_size, "model_name_en")
    _skip_pmx_text(handle, file_size, "comment_jp")
    _skip_pmx_text(handle, file_size, "comment_en")

    model_name_jp = _decode_pmx_text(raw_name_jp_bytes, pmx_encoding, strict=False) or ""
    model_name_en = _decode_pmx_text(raw_name_en_bytes, pmx_encoding, strict=False) or ""
    raw_model_name = model_name_jp if model_name_jp.strip() else model_name_en
    suggested_profile_name = normalize_model_display_name(raw_model_name)

    # Vertex section
    (vertex_count,) = _INT32_STRUCT.unpack(_read_exact(handle, 4))
    if vertex_count < 0 or vertex_count > MODEL_IMPORT_MAX_VERTICES:
        raise ModelMorphImportError(
            "section_count_exceeded",
            f"PMX vertex count ({vertex_count}) out of supported range",
            details={"section": "vertex", "count": vertex_count},
        )
    vertex_prefix_bytes = 32 + additional_uv * 16
    weight_skip_by_type = {
        0: bone_idx_size,
        1: bone_idx_size * 2 + 4,
        2: bone_idx_size * 4 + 16,
        3: bone_idx_size * 2 + 40,
        4: bone_idx_size * 4 + 16,
    }
    for i in range(vertex_count):
        if (i & (_CANCEL_POLL_INTERVAL - 1)) == 0:
            _check_cancelled(cancel_check)
        _skip_exact(handle, vertex_prefix_bytes, file_size, "vertex")
        (weight_type,) = _UINT8_STRUCT.unpack(_read_exact(handle, 1))
        weight_bytes = weight_skip_by_type.get(weight_type)
        if weight_bytes is None:
            raise ModelMorphImportError(
                "unsupported_vertex_weight_type",
                f"unsupported PMX vertex weight type: {weight_type}",
            )
        _skip_exact(handle, weight_bytes + 4, file_size, "vertex_weight")

    _check_cancelled(cancel_check)

    # Surface section
    (surface_count,) = _INT32_STRUCT.unpack(_read_exact(handle, 4))
    if surface_count < 0 or surface_count > MODEL_IMPORT_MAX_SURFACE_INDICES:
        raise ModelMorphImportError(
            "section_count_exceeded",
            f"PMX surface index count ({surface_count}) out of supported range",
            details={"section": "surface", "count": surface_count},
        )
    _skip_exact(handle, surface_count * vertex_idx_size, file_size, "surface")

    # Texture section
    (texture_count,) = _INT32_STRUCT.unpack(_read_exact(handle, 4))
    if texture_count < 0 or texture_count > MODEL_IMPORT_MAX_TEXTURES:
        raise ModelMorphImportError(
            "section_count_exceeded",
            f"PMX texture count ({texture_count}) out of supported range",
            details={"section": "texture", "count": texture_count},
        )
    for i in range(texture_count):
        if (i & (_CANCEL_POLL_INTERVAL - 1)) == 0:
            _check_cancelled(cancel_check)
        _skip_pmx_text(handle, file_size, "texture")

    # Material section
    (material_count,) = _INT32_STRUCT.unpack(_read_exact(handle, 4))
    if material_count < 0 or material_count > MODEL_IMPORT_MAX_MATERIALS:
        raise ModelMorphImportError(
            "section_count_exceeded",
            f"PMX material count ({material_count}) out of supported range",
            details={"section": "material", "count": material_count},
        )
    material_fixed_before_toon = 65 + texture_idx_size * 2 + 1
    for i in range(material_count):
        if (i & (_CANCEL_POLL_INTERVAL - 1)) == 0:
            _check_cancelled(cancel_check)
        _skip_pmx_text(handle, file_size, "material_name_jp")
        _skip_pmx_text(handle, file_size, "material_name_en")
        _skip_exact(handle, material_fixed_before_toon, file_size, "material")
        (toon_flag,) = _UINT8_STRUCT.unpack(_read_exact(handle, 1))
        if toon_flag == 0:
            _skip_exact(handle, texture_idx_size, file_size, "material_toon")
        elif toon_flag == 1:
            _skip_exact(handle, 1, file_size, "material_toon")
        else:
            raise ModelMorphImportError(
                "invalid_material_toon_flag",
                f"invalid PMX material toon flag: {toon_flag}",
            )
        _skip_pmx_text(handle, file_size, "material_memo")
        _skip_exact(handle, 4, file_size, "material_face_count")

    # Bone section
    (bone_count,) = _INT32_STRUCT.unpack(_read_exact(handle, 4))
    if bone_count < 0 or bone_count > MODEL_IMPORT_MAX_BONES:
        raise ModelMorphImportError(
            "section_count_exceeded",
            f"PMX bone count ({bone_count}) out of supported range",
            details={"section": "bone", "count": bone_count},
        )
    bone_prefix_bytes = 12 + bone_idx_size + 4
    for i in range(bone_count):
        if (i & (_CANCEL_POLL_INTERVAL - 1)) == 0:
            _check_cancelled(cancel_check)
        _skip_pmx_text(handle, file_size, "bone_name_jp")
        _skip_pmx_text(handle, file_size, "bone_name_en")
        _skip_exact(handle, bone_prefix_bytes, file_size, "bone")
        (bone_flags,) = _UINT16_STRUCT.unpack(_read_exact(handle, 2))
        if bone_flags & 0x0001:
            _skip_exact(handle, bone_idx_size, file_size, "bone_tail")
        else:
            _skip_exact(handle, 12, file_size, "bone_tail")
        if bone_flags & (0x0100 | 0x0200):
            _skip_exact(handle, bone_idx_size + 4, file_size, "bone_append")
        if bone_flags & 0x0400:
            _skip_exact(handle, 12, file_size, "bone_fixed_axis")
        if bone_flags & 0x0800:
            _skip_exact(handle, 24, file_size, "bone_local_axis")
        if bone_flags & 0x2000:
            _skip_exact(handle, 4, file_size, "bone_external_parent")
        if bone_flags & 0x0020:
            _skip_exact(handle, bone_idx_size + 8, file_size, "bone_ik")
            (ik_link_count,) = _INT32_STRUCT.unpack(_read_exact(handle, 4))
            if ik_link_count < 0 or ik_link_count > MODEL_IMPORT_MAX_IK_LINKS:
                raise ModelMorphImportError(
                    "section_count_exceeded",
                    f"PMX bone IK link count ({ik_link_count}) out of supported range",
                    details={"section": "bone_ik_link", "count": ik_link_count},
                )
            for _ in range(ik_link_count):
                _skip_exact(handle, bone_idx_size, file_size, "bone_ik_link")
                (has_limit,) = _UINT8_STRUCT.unpack(_read_exact(handle, 1))
                if has_limit:
                    _skip_exact(handle, 24, file_size, "bone_ik_link_limit")

    _check_cancelled(cancel_check)

    # Morph section
    (morph_count,) = _INT32_STRUCT.unpack(_read_exact(handle, 4))
    if morph_count < 0 or morph_count > MODEL_IMPORT_MAX_MORPHS:
        raise ModelMorphImportError(
            "morph_count_exceeded",
            f"PMX morph count ({morph_count}) out of supported range",
            details={"count": morph_count, "max_morphs": MODEL_IMPORT_MAX_MORPHS},
        )

    morph_offset_entry_bytes = {
        0: morph_idx_size + 4,
        1: vertex_idx_size + 12,
        2: bone_idx_size + 28,
        3: vertex_idx_size + 16,
        4: vertex_idx_size + 16,
        5: vertex_idx_size + 16,
        6: vertex_idx_size + 16,
        7: vertex_idx_size + 16,
        8: material_idx_size + 113,
        9: morph_idx_size + 4,
        10: rigidbody_idx_size + 25,
    }

    entries: list[ModelMorphEntry] = []
    seen_encoded: set[bytes] = set()
    excluded = _MutableExcludedCounters()

    for idx in range(morph_count):
        if (idx & (_CANCEL_POLL_INTERVAL - 1)) == 0:
            _check_cancelled(cancel_check)
        morph_name_jp_bytes = _read_pmx_text_bytes(handle, file_size, "morph_name_jp")
        morph_name_en_bytes = _read_pmx_text_bytes(handle, file_size, "morph_name_en")
        panel, morph_type = _read_exact(handle, 2)
        (offset_count,) = _INT32_STRUCT.unpack(_read_exact(handle, 4))
        if offset_count < 0:
            raise ModelMorphImportError(
                "invalid_header",
                f"negative PMX morph offset count ({offset_count})",
            )
        entry_size = morph_offset_entry_bytes.get(morph_type)
        if entry_size is None:
            raise ModelMorphImportError(
                "unsupported_morph_type",
                f"unsupported PMX morph type: {morph_type}",
            )
        _skip_exact(handle, offset_count * entry_size, file_size, "morph_offsets")

        if panel == MODEL_MORPH_PANEL_SYSTEM:
            excluded.system_or_base += 1
            continue
        if panel not in MODEL_MORPH_SUPPORTED_PANELS:
            excluded.unsupported_panel += 1
            continue

        decoded_jp = _decode_pmx_text(morph_name_jp_bytes, pmx_encoding, strict=True)
        decoded_en = _decode_pmx_text(morph_name_en_bytes, pmx_encoding, strict=True)
        if decoded_jp is None and decoded_en is None:
            excluded.encoding_invalid += 1
            continue
        morph_name = decoded_jp if decoded_jp else (decoded_en or "")
        _register_candidate_name(
            morph_name,
            panel,
            idx,
            seen_encoded,
            entries,
            excluded,
        )

    tail_skipped = handle.tell() < file_size
    return ModelMorphImportResult(
        model_path=path,
        model_format="pmx",
        format_version=format_version,
        raw_model_name=raw_model_name,
        suggested_profile_name=suggested_profile_name,
        morphs=tuple(entries),
        excluded=excluded.to_summary(),
        total_morph_records=morph_count,
        file_size=file_size,
        tail_skipped=tail_skipped,
    )


def _decode_pmd_nul_terminated_bytes(raw: bytes) -> bytes:
    nul_idx = raw.find(b"\x00")
    return raw[:nul_idx] if nul_idx != -1 else raw


def _parse_pmd_stream(
    handle: BinaryIO,
    path: Path,
    file_size: int,
    cancel_check: Callable[[], bool] | None,
) -> ModelMorphImportResult:
    (version_val,) = _FLOAT32_STRUCT.unpack(_read_exact(handle, 4))
    if abs(version_val - 1.0) >= 1e-4:
        raise ModelMorphImportError(
            "unsupported_version",
            f"unsupported PMD version: {version_val!r}",
            details={"version": version_val},
        )

    raw_model_name_bytes = _decode_pmd_nul_terminated_bytes(
        _read_exact(handle, _PMD_HEADER_MODEL_NAME_BYTES)
    )
    raw_model_name = raw_model_name_bytes.decode("cp932", errors="replace")
    suggested_profile_name = normalize_model_display_name(raw_model_name)
    _skip_exact(handle, _PMD_HEADER_COMMENT_BYTES, file_size, "pmd_comment")

    _check_cancelled(cancel_check)

    # Vertices
    (vertex_count,) = _UINT32_STRUCT.unpack(_read_exact(handle, 4))
    if vertex_count > MODEL_IMPORT_MAX_VERTICES:
        raise ModelMorphImportError(
            "section_count_exceeded",
            f"PMD vertex count ({vertex_count}) out of supported range",
            details={"section": "vertex", "count": vertex_count},
        )
    _skip_exact(handle, vertex_count * _PMD_VERTEX_RECORD_BYTES, file_size, "pmd_vertex")

    # Face vertex indices
    (face_vert_count,) = _UINT32_STRUCT.unpack(_read_exact(handle, 4))
    if face_vert_count > MODEL_IMPORT_MAX_SURFACE_INDICES:
        raise ModelMorphImportError(
            "section_count_exceeded",
            f"PMD face vertex count ({face_vert_count}) out of supported range",
            details={"section": "surface", "count": face_vert_count},
        )
    _skip_exact(handle, face_vert_count * _PMD_FACE_INDEX_BYTES, file_size, "pmd_surface")

    # Materials
    (material_count,) = _UINT32_STRUCT.unpack(_read_exact(handle, 4))
    if material_count > MODEL_IMPORT_MAX_MATERIALS:
        raise ModelMorphImportError(
            "section_count_exceeded",
            f"PMD material count ({material_count}) out of supported range",
            details={"section": "material", "count": material_count},
        )
    _skip_exact(handle, material_count * _PMD_MATERIAL_RECORD_BYTES, file_size, "pmd_material")

    # Bones
    (bone_count,) = _UINT16_STRUCT.unpack(_read_exact(handle, 2))
    _skip_exact(handle, bone_count * _PMD_BONE_RECORD_BYTES, file_size, "pmd_bone")

    # IKs
    (ik_count,) = _UINT16_STRUCT.unpack(_read_exact(handle, 2))
    for i in range(ik_count):
        if (i & (_CANCEL_POLL_INTERVAL - 1)) == 0:
            _check_cancelled(cancel_check)
        _, _, ik_chain_len, _, _ = _PMD_IK_HEADER_STRUCT.unpack(
            _read_exact(handle, _PMD_IK_HEADER_STRUCT.size)
        )
        _skip_exact(handle, ik_chain_len * 2, file_size, "pmd_ik_children")

    _check_cancelled(cancel_check)

    # Skins (morphs)
    (skin_count,) = _UINT16_STRUCT.unpack(_read_exact(handle, 2))
    entries: list[ModelMorphEntry] = []
    seen_encoded: set[bytes] = set()
    excluded = _MutableExcludedCounters()

    for idx in range(skin_count):
        if (idx & (_CANCEL_POLL_INTERVAL - 1)) == 0:
            _check_cancelled(cancel_check)
        raw_skin_name, skin_vert_count, skin_type = _PMD_SKIN_HEADER_STRUCT.unpack(
            _read_exact(handle, _PMD_SKIN_HEADER_STRUCT.size)
        )
        _skip_exact(
            handle,
            skin_vert_count * _PMD_SKIN_VERTEX_BYTES,
            file_size,
            "pmd_skin_vertices",
        )

        if skin_type == MODEL_MORPH_PANEL_SYSTEM:
            excluded.system_or_base += 1
            continue
        if skin_type not in MODEL_MORPH_SUPPORTED_PANELS:
            excluded.unsupported_panel += 1
            continue

        name_bytes = _decode_pmd_nul_terminated_bytes(raw_skin_name)
        if not name_bytes:
            excluded.invalid_name += 1
            continue
        try:
            morph_name = name_bytes.decode("shift_jis", errors="strict")
        except UnicodeDecodeError:
            excluded.encoding_invalid += 1
            continue

        _register_candidate_name(
            morph_name,
            skin_type,
            idx,
            seen_encoded,
            entries,
            excluded,
        )

    tail_skipped = handle.tell() < file_size
    return ModelMorphImportResult(
        model_path=path,
        model_format="pmd",
        format_version="1.0",
        raw_model_name=raw_model_name,
        suggested_profile_name=suggested_profile_name,
        morphs=tuple(entries),
        excluded=excluded.to_summary(),
        total_morph_records=skin_count,
        file_size=file_size,
        tail_skipped=tail_skipped,
    )


def parse_model_morph_candidates(
    model_path: Path | str,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> ModelMorphImportResult:
    """Parse an MMD PMX (2.0/2.1) or PMD (1.0) model and extract morph candidates.

    Sections after the morph/skin section are intentionally skipped and not validated.
    """
    path = Path(model_path)
    _check_cancelled(cancel_check)

    try:
        handle = path.open("rb")
    except FileNotFoundError as error:
        raise ModelMorphImportError(
            "file_not_found",
            f"model file not found: {path}",
        ) from error
    except IsADirectoryError as error:
        raise ModelMorphImportError(
            "not_regular_file",
            f"model path is not a regular file: {path}",
        ) from error
    except PermissionError as error:
        if path.is_dir():
            raise ModelMorphImportError(
                "not_regular_file",
                f"model path is not a regular file: {path}",
            ) from error
        raise ModelMorphImportError(
            "read_failed",
            f"failed to open model file {path}: {error}",
        ) from error
    except OSError as error:
        raise ModelMorphImportError(
            "read_failed",
            f"failed to open model file {path}: {error}",
        ) from error

    try:
        st_start = os.fstat(handle.fileno())
        if not stat.S_ISREG(st_start.st_mode):
            raise ModelMorphImportError(
                "not_regular_file",
                f"model path is not a regular file: {path}",
            )
        file_size = st_start.st_size
        if file_size > MODEL_IMPORT_MAX_FILE_BYTES:
            raise ModelMorphImportError(
                "file_too_large",
                f"model file size ({file_size} bytes) exceeds limit ({MODEL_IMPORT_MAX_FILE_BYTES} bytes)",
                details={"file_size": file_size, "max_bytes": MODEL_IMPORT_MAX_FILE_BYTES},
            )
        start_identity = (
            st_start.st_dev,
            st_start.st_ino,
            st_start.st_size,
            st_start.st_mtime_ns,
        )

        _check_cancelled(cancel_check)
        magic = _read_exact(handle, 4)
        if magic == PMX_SIGNATURE:
            result = _parse_pmx_stream(handle, path, file_size, cancel_check)
        elif magic[:3] == PMD_SIGNATURE:
            handle.seek(3, os.SEEK_SET)
            result = _parse_pmd_stream(handle, path, file_size, cancel_check)
        else:
            raise ModelMorphImportError(
                "invalid_header",
                "file is neither PMX ('PMX ') nor PMD ('Pmd') format",
            )

        end_identity = _fstat_identity(handle.fileno())
        if end_identity != start_identity:
            raise ModelMorphImportError(
                "file_changed_during_read",
                "model file changed while reading",
            )
        return result
    finally:
        handle.close()


__all__ = [
    "MODEL_IMPORT_MAX_BONES",
    "MODEL_IMPORT_MAX_FILE_BYTES",
    "MODEL_IMPORT_MAX_IK_LINKS",
    "MODEL_IMPORT_MAX_MATERIALS",
    "MODEL_IMPORT_MAX_MORPHS",
    "MODEL_IMPORT_MAX_SURFACE_INDICES",
    "MODEL_IMPORT_MAX_TEXTURES",
    "MODEL_IMPORT_MAX_TEXT_BYTES",
    "MODEL_IMPORT_MAX_VERTICES",
    "MODEL_MORPH_DEFAULT_PANELS",
    "MODEL_MORPH_PANEL_EYE",
    "MODEL_MORPH_PANEL_EYEBROW",
    "MODEL_MORPH_PANEL_LABELS_JA",
    "MODEL_MORPH_PANEL_LIP",
    "MODEL_MORPH_PANEL_OTHER",
    "MODEL_MORPH_PANEL_SYSTEM",
    "MODEL_MORPH_SUPPORTED_PANELS",
    "ModelMorphEntry",
    "ModelMorphExcludedSummary",
    "ModelMorphImportError",
    "ModelMorphImportResult",
    "PMD_SIGNATURE",
    "PMX_SIGNATURE",
    "PROFILE_DISPLAY_NAME_MAX_LENGTH",
    "normalize_model_display_name",
    "parse_model_morph_candidates",
]
