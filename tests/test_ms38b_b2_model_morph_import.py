from __future__ import annotations

from pathlib import Path
import struct
import threading

import pytest

from gui_wx.model_morph_import_worker import (
    ModelImportCancelToken,
    ModelMorphImportWorker,
    ModelMorphImportWorkerResult,
    is_stale_model_import_result,
)
from src.core import model_morph_import as mmi
from src.core.model_morph_import import (
    MODEL_MORPH_DEFAULT_PANELS,
    MODEL_MORPH_PANEL_EYE,
    MODEL_MORPH_PANEL_EYEBROW,
    MODEL_MORPH_PANEL_LIP,
    MODEL_MORPH_PANEL_OTHER,
    ModelMorphImportError,
    normalize_model_display_name,
    parse_model_morph_candidates,
)
from src.core.model_profiles import _normalize_display_name


def _pmx_text(text: str, encoding: str) -> bytes:
    raw = text.encode(encoding)
    return struct.pack("<i", len(raw)) + raw


def _build_pmx_bytes(
    *,
    version: float = 2.0,
    encoding_code: int = 0,
    additional_uv: int = 0,
    index_sizes: tuple[int, int, int, int, int, int] = (2, 1, 1, 2, 1, 1),
    model_name_jp: str = "テストモデル",
    model_name_en: str = "TestModel",
    vertex_weight_types: tuple[int, ...] = (0, 1, 2, 3),
    morphs: list[tuple[str, str, int, int, int]] | None = None,
    include_complex_bone: bool = True,
    tail_bytes: bytes = b"TAIL_DATA",
) -> bytes:
    encoding = "utf-16-le" if encoding_code == 0 else "utf-8"
    v_sz, t_sz, mat_sz, b_sz, m_sz, rb_sz = index_sizes
    parts: list[bytes] = [
        b"PMX ",
        struct.pack("<f", version),
        struct.pack("<B", 8),
        bytes([encoding_code, additional_uv, v_sz, t_sz, mat_sz, b_sz, m_sz, rb_sz]),
        _pmx_text(model_name_jp, encoding),
        _pmx_text(model_name_en, encoding),
        _pmx_text("コメント", encoding),
        _pmx_text("comment", encoding),
    ]

    # Vertices
    weight_sizes = {
        0: b_sz,
        1: b_sz * 2 + 4,
        2: b_sz * 4 + 16,
        3: b_sz * 2 + 40,
        4: b_sz * 4 + 16,
    }
    parts.append(struct.pack("<i", len(vertex_weight_types)))
    for wt in vertex_weight_types:
        parts.append(b"\x00" * (32 + additional_uv * 16))
        parts.append(struct.pack("<B", wt))
        parts.append(b"\x00" * weight_sizes[wt])
        parts.append(struct.pack("<f", 1.0))

    # Surfaces (3 indices)
    parts.append(struct.pack("<i", 3))
    parts.append(b"\x00" * (3 * v_sz))

    # Textures (1 texture)
    parts.append(struct.pack("<i", 1))
    parts.append(_pmx_text("tex.png", encoding))

    # Materials (2 materials: toon_flag=0 and toon_flag=1)
    parts.append(struct.pack("<i", 2))
    for toon_flag in (0, 1):
        parts.append(_pmx_text(f"mat{toon_flag}", encoding))
        parts.append(_pmx_text(f"mat{toon_flag}_en", encoding))
        parts.append(b"\x00" * (65 + t_sz * 2 + 1))
        parts.append(struct.pack("<B", toon_flag))
        parts.append(b"\x00" * (t_sz if toon_flag == 0 else 1))
        parts.append(_pmx_text("memo", encoding))
        parts.append(struct.pack("<i", 3))

    # Bones
    if include_complex_bone:
        parts.append(struct.pack("<i", 2))
        # Bone 0: tail=offset (flag 0), no optional fields
        parts.append(_pmx_text("センター", encoding))
        parts.append(_pmx_text("center", encoding))
        parts.append(b"\x00" * (12 + b_sz + 4))
        parts.append(struct.pack("<H", 0x0000))
        parts.append(b"\x00" * 12)

        # Bone 1: all conditional flags + IK with 2 links (1 without limit, 1 with limit)
        all_flags = 0x0001 | 0x0100 | 0x0400 | 0x0800 | 0x2000 | 0x0020
        parts.append(_pmx_text("足IK", encoding))
        parts.append(_pmx_text("leg_ik", encoding))
        parts.append(b"\x00" * (12 + b_sz + 4))
        parts.append(struct.pack("<H", all_flags))
        parts.append(b"\x00" * b_sz)  # tail bone idx
        parts.append(b"\x00" * (b_sz + 4))  # append parent
        parts.append(b"\x00" * 12)  # fixed axis
        parts.append(b"\x00" * 24)  # local axis
        parts.append(b"\x00" * 4)  # external parent key
        parts.append(b"\x00" * (b_sz + 8))  # IK target + loop + angle
        parts.append(struct.pack("<i", 2))  # 2 links
        parts.append(b"\x00" * b_sz + b"\x00")  # link 0: no limit
        parts.append(b"\x00" * b_sz + b"\x01" + b"\x00" * 24)  # link 1: with limit
    else:
        parts.append(struct.pack("<i", 0))

    # Morphs: list of (name_jp, name_en, panel, morph_type, offset_count)
    morph_list = morphs if morphs is not None else []
    offset_sizes = {
        0: m_sz + 4,
        1: v_sz + 12,
        2: b_sz + 28,
        3: v_sz + 16,
        4: v_sz + 16,
        5: v_sz + 16,
        6: v_sz + 16,
        7: v_sz + 16,
        8: mat_sz + 113,
        9: m_sz + 4,
        10: rb_sz + 25,
    }
    parts.append(struct.pack("<i", len(morph_list)))
    for name_jp, name_en, panel, morph_type, offset_count in morph_list:
        parts.append(_pmx_text(name_jp, encoding))
        parts.append(_pmx_text(name_en, encoding))
        parts.append(struct.pack("<BBi", panel, morph_type, offset_count))
        parts.append(b"\x00" * (offset_count * offset_sizes[morph_type]))

    parts.append(tail_bytes)
    return b"".join(parts)


def _pad20(raw: bytes, garbage: bytes = b"") -> bytes:
    if len(raw) >= 20:
        return raw[:20]
    padded = raw + b"\x00" + garbage
    if len(padded) < 20:
        padded += b"\x00" * (20 - len(padded))
    return padded[:20]


def _build_pmd_bytes(
    *,
    version: float = 1.0,
    model_name_raw: bytes = "PMDモデル".encode("shift_jis"),
    skins: list[tuple[bytes, int, int]] | None = None,
    tail_bytes: bytes = b"PMD_TAIL",
) -> bytes:
    parts: list[bytes] = [
        b"Pmd",
        struct.pack("<f", version),
        _pad20(model_name_raw),
        b"\x00" * 256,
        # 2 vertices
        struct.pack("<I", 2),
        b"\x00" * (2 * 38),
        # 3 face indices
        struct.pack("<I", 3),
        b"\x00" * (3 * 2),
        # 1 material
        struct.pack("<I", 1),
        b"\x00" * 70,
        # 2 bones
        struct.pack("<H", 2),
        b"\x00" * (2 * 39),
        # 2 IKs (chain len 0 and 2)
        struct.pack("<H", 2),
        struct.pack("<HHBHI", 0, 1, 0, 10, 0),
        struct.pack("<HHBHI", 1, 0, 2, 10, 0) + b"\x00\x01\x00\x02",
    ]
    skin_list = skins if skins is not None else []
    parts.append(struct.pack("<H", len(skin_list)))
    for raw_name, vert_count, skin_type in skin_list:
        parts.append(struct.pack("<20sIB", _pad20(raw_name, b"XYZ"), vert_count, skin_type))
        parts.append(b"\x00" * (vert_count * 16))
    parts.append(tail_bytes)
    return b"".join(parts)


def test_parse_pmx20_utf16le_all_sections_and_contract_exclusions(tmp_path: Path) -> None:
    morphs = [
        ("base", "base", 0, 1, 1),  # system/base -> excluded (system_or_base)
        ("まじめ", "serious", 1, 1, 2),  # eyebrow
        ("まばたき", "blink", 2, 2, 1),  # eye (bone morph)
        ("あ", "a", 3, 1, 2),  # lip (vertex morph)
        ("い", "i", 3, 0, 1),  # lip (group morph)
        ("う", "u", 3, 3, 1),  # lip (UV morph)
        ("え", "e", 3, 8, 1),  # lip (material morph: 113 + mat_sz)
        ("口角上げ", "smile", 4, 4, 1),  # other (additional UV1 morph)
        ("あ", "a_dup", 3, 1, 0),  # duplicate -> duplicate_or_collision
        ("とても長いモーフ名テスト1234", "long", 3, 1, 0),  # > 15B SJIS -> too_long
        ("笑顔😀", "emoji", 3, 1, 0),  # non-SJIS -> encoding_invalid
        ("改行\n名", "ctrl", 3, 1, 0),  # control char -> invalid_name
        ("未知枠", "unknown_panel", 5, 1, 0),  # unsupported_panel
    ]
    pmx_path = tmp_path / "sample_v20.pmx"
    pmx_path.write_bytes(
        _build_pmx_bytes(
            version=2.0,
            encoding_code=0,
            additional_uv=2,
            index_sizes=(2, 1, 1, 2, 1, 1),
            model_name_jp="初音テストモデル",
            model_name_en="TestMiku",
            vertex_weight_types=(0, 1, 2, 3),
            morphs=morphs,
        )
    )

    result = parse_model_morph_candidates(pmx_path)
    assert result.model_format == "pmx"
    assert result.format_version == "2.0"
    assert result.suggested_profile_name == "初音テストモデル"
    assert result.tail_skipped is True
    assert result.total_morph_records == len(morphs)

    assert [m.name for m in result.morphs] == ["まじめ", "まばたき", "あ", "い", "う", "え", "口角上げ"]
    assert [m.name for m in result.filter_by_panels(MODEL_MORPH_DEFAULT_PANELS)] == ["あ", "い", "う", "え"]
    assert [m.name for m in result.filter_by_panels((MODEL_MORPH_PANEL_LIP, MODEL_MORPH_PANEL_OTHER))] == [
        "あ",
        "い",
        "う",
        "え",
        "口角上げ",
    ]
    assert [m.name for m in result.filter_by_panels((MODEL_MORPH_PANEL_EYEBROW, MODEL_MORPH_PANEL_EYE))] == [
        "まじめ",
        "まばたき",
    ]

    assert result.excluded.system_or_base == 1
    assert result.excluded.duplicate_or_collision == 1
    assert result.excluded.too_long == 1
    assert result.excluded.encoding_invalid == 1
    assert result.excluded.invalid_name == 1
    assert result.excluded.unsupported_panel == 1
    assert result.excluded.contract_excluded_total == 5


def test_parse_pmx21_utf8_qdef_flip_impulse_and_model_name_normalization(tmp_path: Path) -> None:
    raw_en = "  Model\r\n\tName\x85" + ("A" * 120)
    morphs = [
        ("", "A_open", 3, 9, 2),  # flip morph (type 9), JP empty -> EN fallback
        ("お", "o", 3, 10, 1),  # impulse morph (type 10)
    ]
    pmx_path = tmp_path / "sample_v21.pmx"
    pmx_path.write_bytes(
        _build_pmx_bytes(
            version=2.1,
            encoding_code=1,
            additional_uv=0,
            index_sizes=(4, 2, 2, 4, 2, 2),
            model_name_jp="   ",
            model_name_en=raw_en,
            vertex_weight_types=(0, 4),
            morphs=morphs,
            tail_bytes=b"",
        )
    )

    result = parse_model_morph_candidates(pmx_path)
    assert result.model_format == "pmx"
    assert result.format_version == "2.1"
    assert result.tail_skipped is False
    assert [m.name for m in result.morphs] == ["A_open", "お"]
    assert result.suggested_profile_name is not None
    assert len(result.suggested_profile_name) == 100
    assert result.suggested_profile_name.startswith("Model Name ")
    # Must pass profile_models._normalize_display_name contract strictly
    assert _normalize_display_name(result.suggested_profile_name) == result.suggested_profile_name


def test_normalize_model_display_name_handles_c0_c1_and_empty() -> None:
    assert normalize_model_display_name("") is None
    assert normalize_model_display_name(" \r\n\t\x7f\x85 ") is None
    cleaned = normalize_model_display_name("A\x00B\r\nC\x85D\tE")
    assert cleaned == "A B C D E"
    assert _normalize_display_name(cleaned) == cleaned


def test_parse_pmd10_cp932_model_name_rescue_and_strict_sjis_morphs(tmp_path: Path) -> None:
    # Model name contains CP932 NEC special char (① = 0x87 0x40) + invalid byte 0xFF
    model_name_raw = "モデル".encode("cp932") + b"\x87\x40\xff"
    skins = [
        (b"base", 2, 0),  # base -> excluded
        ("まゆ".encode("shift_jis"), 1, 1),  # eyebrow
        ("ウィンク".encode("shift_jis"), 1, 2),  # eye
        ("あ".encode("shift_jis"), 2, 3),  # lip
        ("お".encode("shift_jis"), 0, 3),  # lip
        ("あ".encode("shift_jis"), 1, 3),  # duplicate -> duplicate_or_collision
        ("1234567890123456".encode("shift_jis"), 1, 3),  # 16B (>15B) -> too_long
        (b"\x87\x40", 1, 3),  # CP932-only (non-strict shift_jis) -> encoding_invalid
        (b"", 0, 3),  # empty -> invalid_name
        ("舌".encode("shift_jis"), 1, 4),  # other
        ("謎".encode("shift_jis"), 1, 9),  # unsupported_panel
    ]
    pmd_path = tmp_path / "sample.pmd"
    pmd_path.write_bytes(_build_pmd_bytes(model_name_raw=model_name_raw, skins=skins))

    result = parse_model_morph_candidates(pmd_path)
    assert result.model_format == "pmd"
    assert result.format_version == "1.0"
    assert result.tail_skipped is True
    assert result.suggested_profile_name is not None
    assert "モデル①" in result.suggested_profile_name
    assert _normalize_display_name(result.suggested_profile_name) == result.suggested_profile_name

    assert [m.name for m in result.morphs] == ["まゆ", "ウィンク", "あ", "お", "舌"]
    assert [m.name for m in result.filter_by_panels((MODEL_MORPH_PANEL_LIP,))] == ["あ", "お"]
    assert result.excluded.system_or_base == 1
    assert result.excluded.duplicate_or_collision == 1
    assert result.excluded.too_long == 1
    assert result.excluded.encoding_invalid == 1
    assert result.excluded.invalid_name == 1
    assert result.excluded.unsupported_panel == 1


def test_parse_model_morph_candidates_error_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Missing file
    with pytest.raises(ModelMorphImportError) as exc_missing:
        parse_model_morph_candidates(tmp_path / "missing.pmx")
    assert exc_missing.value.error_code == "file_not_found"

    # Directory path
    with pytest.raises(ModelMorphImportError) as exc_dir:
        parse_model_morph_candidates(tmp_path)
    assert exc_dir.value.error_code == "not_regular_file"

    # Invalid header
    bad = tmp_path / "bad.pmx"
    bad.write_bytes(b"NOT_A_MODEL_FILE")
    with pytest.raises(ModelMorphImportError) as exc_hdr:
        parse_model_morph_candidates(bad)
    assert exc_hdr.value.error_code == "invalid_header"

    # Unsupported PMX version
    bad_ver = tmp_path / "v30.pmx"
    bad_ver.write_bytes(b"PMX " + struct.pack("<f", 3.0) + b"\x08" + b"\x00" * 8)
    with pytest.raises(ModelMorphImportError) as exc_ver:
        parse_model_morph_candidates(bad_ver)
    assert exc_ver.value.error_code == "unsupported_version"

    # Truncated PMX
    valid_bytes = _build_pmx_bytes(morphs=[("あ", "a", 3, 1, 2)])
    trunc = tmp_path / "trunc.pmx"
    trunc.write_bytes(valid_bytes[:60])
    with pytest.raises(ModelMorphImportError) as exc_trunc:
        parse_model_morph_candidates(trunc)
    assert exc_trunc.value.error_code == "truncated_file"

    # File too large
    small = tmp_path / "small.pmx"
    small.write_bytes(valid_bytes)
    monkeypatch.setattr(mmi, "MODEL_IMPORT_MAX_FILE_BYTES", 16)
    with pytest.raises(ModelMorphImportError) as exc_large:
        parse_model_morph_candidates(small)
    assert exc_large.value.error_code == "file_too_large"
    monkeypatch.undo()

    # Cancel check
    with pytest.raises(ModelMorphImportError) as exc_cancel:
        parse_model_morph_candidates(small, cancel_check=lambda: True)
    assert exc_cancel.value.error_code == "cancelled"

    # File changed during read
    calls = {"n": 0}
    orig_fstat = mmi._fstat_identity

    def _mutated_fstat(fd: int):
        calls["n"] += 1
        dev, ino, size, mtime = orig_fstat(fd)
        return (dev, ino, size + calls["n"], mtime)

    monkeypatch.setattr(mmi, "_fstat_identity", _mutated_fstat)
    with pytest.raises(ModelMorphImportError) as exc_changed:
        parse_model_morph_candidates(small)
    assert exc_changed.value.error_code == "file_changed_during_read"


def test_model_morph_import_worker_completed_cancelled_failed_and_stale(tmp_path: Path) -> None:
    pmx_path = tmp_path / "worker.pmx"
    pmx_path.write_bytes(_build_pmx_bytes(morphs=[("あ", "a", 3, 1, 0)]))

    received: list[ModelMorphImportWorkerResult] = []
    done = threading.Event()

    def _on_done(res: ModelMorphImportWorkerResult) -> None:
        received.append(res)
        done.set()

    # Completed
    worker = ModelMorphImportWorker(
        job_id=1,
        request_revision=1,
        model_path=pmx_path,
        result_callback=_on_done,
        call_after=lambda fn, *args: fn(*args),
    )
    worker.start()
    assert done.wait(timeout=5.0)
    worker.join(timeout=5.0)
    assert len(received) == 1
    assert received[0].succeeded is True
    assert received[0].result is not None
    assert [m.name for m in received[0].result.morphs] == ["あ"]
    assert is_stale_model_import_result(received[0], active_job_id=1, active_revision=1) is False
    assert is_stale_model_import_result(received[0], active_job_id=2, active_revision=1) is True
    assert is_stale_model_import_result(received[0], active_job_id=1, active_revision=2) is True

    # Pre-cancelled
    received.clear()
    done.clear()
    token = ModelImportCancelToken()
    token.request_cancel()
    worker_cancel = ModelMorphImportWorker(
        job_id=2,
        request_revision=2,
        model_path=pmx_path,
        result_callback=_on_done,
        cancel_token=token,
        call_after=lambda fn, *args: fn(*args),
    )
    worker_cancel.start()
    assert done.wait(timeout=5.0)
    worker_cancel.join(timeout=5.0)
    assert received[0].status == "cancelled"
    assert received[0].error_code == "cancelled"

    # Failed
    received.clear()
    done.clear()
    worker_fail = ModelMorphImportWorker(
        job_id=3,
        request_revision=3,
        model_path=tmp_path / "nonexistent.pmx",
        result_callback=_on_done,
        call_after=lambda fn, *args: fn(*args),
    )
    worker_fail.start()
    assert done.wait(timeout=5.0)
    worker_fail.join(timeout=5.0)
    assert received[0].status == "failed"
    assert received[0].error_code == "file_not_found"
