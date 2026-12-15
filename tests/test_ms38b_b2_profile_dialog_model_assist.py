from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import struct
import threading
import uuid

import pytest
import wx

from gui_wx.extended_profile_editor_dialog import (
    ExtendedProfileDraftModel,
    ExtendedProfileEditorDialog,
)
from gui_wx.model_morph_import_worker import (
    ModelImportCancelToken,
    ModelMorphImportWorkerResult,
)
from gui_wx.theme import ThemeManager, ThemeMode
from src.core.extended_model_profiles import (
    ExtendedModelProfile,
    MAX_MORPHS_PER_VOWEL,
)
from tests.helpers import destroy_wx_app, get_or_create_wx_app


@pytest.fixture(autouse=True)
def _restore_theme_manager_state():
    previous_resolved = ThemeManager._resolved_theme
    previous_palette = ThemeManager._current_palette
    try:
        yield
    finally:
        ThemeManager._resolved_theme = previous_resolved
        ThemeManager._current_palette = previous_palette


@contextmanager
def _wx_frame():
    app, owns_app = get_or_create_wx_app(wx.App, False)
    frame = wx.Frame(None)
    try:
        yield frame
    finally:
        destroy_wx_app(app, frame, owns_app=owns_app)


def _pmx_text(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<i", len(raw)) + raw


def _write_minimal_pmx(
    path: Path,
    *,
    model_name: str,
    morphs: list[tuple[str, int]],
) -> None:
    parts: list[bytes] = [
        b"PMX ",
        struct.pack("<f", 2.0),
        struct.pack("<B", 8),
        bytes([1, 0, 1, 1, 1, 1, 1, 1]),
        _pmx_text(model_name),
        _pmx_text(""),
        _pmx_text(""),
        _pmx_text(""),
        struct.pack("<i", 0),  # vertices
        struct.pack("<i", 0),  # surfaces
        struct.pack("<i", 0),  # textures
        struct.pack("<i", 0),  # materials
        struct.pack("<i", 0),  # bones
        struct.pack("<i", len(morphs)),
    ]
    for name, panel in morphs:
        parts.append(_pmx_text(name))
        parts.append(_pmx_text(""))
        parts.append(struct.pack("<BBi", panel, 1, 0))
    path.write_bytes(b"".join(parts))


def _write_minimal_pmd(
    path: Path,
    *,
    model_name: str,
    skins: list[tuple[str, int]],
) -> None:
    raw_name = model_name.encode("cp932")[:20]
    raw_name = raw_name + b"\x00" * (20 - len(raw_name))
    parts: list[bytes] = [
        b"Pmd",
        struct.pack("<f", 1.0),
        raw_name,
        b"\x00" * 256,
        struct.pack("<I", 0),  # vertices
        struct.pack("<I", 0),  # faces
        struct.pack("<I", 0),  # materials
        struct.pack("<H", 0),  # bones
        struct.pack("<H", 0),  # iks
        struct.pack("<H", len(skins)),
    ]
    for name, skin_type in skins:
        enc = name.encode("shift_jis")[:20]
        enc = enc + b"\x00" * (20 - len(enc))
        parts.append(struct.pack("<20sIB", enc, 0, skin_type))
    path.write_bytes(b"".join(parts))


def _run_model_import_sync(
    dlg: ExtendedProfileEditorDialog,
    model_path: Path,
    pending_calls: list[tuple],
    done: threading.Event,
) -> None:
    done.clear()
    worker = dlg.start_model_import(model_path)
    assert done.wait(timeout=5.0)
    worker.join(timeout=5.0)
    while pending_calls:
        fn, args = pending_calls.pop(0)
        fn(*args)


def test_draft_model_append_model_targets_duplicates_enable_and_limit() -> None:
    draft = ExtendedProfileDraftModel.create_default()
    draft.display_name = "追記テスト"

    # Vowel "あ" initially has [("あ", 1.0)]
    summary = draft.append_model_targets("あ", ["あ", "あ2", "口角上げ"], default_weight=1.0)
    assert summary.added_names == ("あ2", "口角上げ")
    assert summary.skipped_duplicates == ("あ",)
    assert summary.skipped_limit == ()
    assert draft.vowel_targets["あ"] == [("あ", 1.0), ("あ2", 1.0), ("口角上げ", 1.0)]

    # Disabled vowel becomes enabled when appended
    draft.set_vowel_enabled("え", False)
    assert draft.vowel_enabled["え"] is False
    summary_disabled = draft.append_model_targets("え", ["え2"])
    assert draft.vowel_enabled["え"] is True
    assert summary_disabled.added_names == ("え2",)

    # 8-target cap enforced without corrupting existing targets
    more_names = [f"m{i}" for i in range(10)]
    summary_cap = draft.append_model_targets("あ", more_names)
    assert len(draft.vowel_targets["あ"]) == MAX_MORPHS_PER_VOWEL
    assert len(summary_cap.added_names) == MAX_MORPHS_PER_VOWEL - 3
    assert len(summary_cap.skipped_limit) == 10 - (MAX_MORPHS_PER_VOWEL - 3)


def test_dialog_model_import_panel_filter_vowel_switch_append_and_blank_name_autofill(
    tmp_path: Path,
) -> None:
    pmx_path = tmp_path / "arbitrary_filename.pmx"
    _write_minimal_pmx(
        pmx_path,
        model_name="ヘッダモデル名A",
        morphs=[
            ("まじめ", 1),
            ("まばたき", 2),
            ("あ", 3),
            ("あ2", 3),
            ("い2", 3),
            ("口角上げ", 4),
            ("長すぎるモーフ名123456", 3),
        ],
    )
    pmd_path = tmp_path / "second.pmd"
    _write_minimal_pmd(
        pmd_path,
        model_name="二番目PMD名",
        skins=[("う2", 3)],
    )

    with _wx_frame() as frame:
        done = threading.Event()
        pending_calls: list[tuple] = []

        def _capture_call_after(fn, *args):
            pending_calls.append((fn, args))
            done.set()

        draft = ExtendedProfileDraftModel.create_default()
        # Blank display name initially -> should auto-fill from PMX header model name
        assert draft.display_name == ""

        dlg = ExtendedProfileEditorDialog(
            frame,
            title="拡張モデルプロファイルを作成",
            draft=draft,
            profile_id=None,
            preset_options=(("builtin:standard-hold", "標準 (hold)"),),
            call_after=_capture_call_after,
        )
        try:
            assert dlg.cb_panel_lip.GetValue() is True
            assert dlg.cb_panel_eyebrow.GetValue() is False
            assert dlg.cb_panel_eye.GetValue() is False
            assert dlg.cb_panel_other.GetValue() is False
            assert dlg.btn_append_model_morphs.IsEnabled() is False

            # Load PMX once
            _run_model_import_sync(dlg, pmx_path, pending_calls, done)

            # Profile name auto-filled from header model name (not file name)
            assert dlg.tc_display_name.GetValue() == "ヘッダモデル名A"
            assert dlg.draft.display_name == "ヘッダモデル名A"
            assert dlg.btn_ok.IsEnabled() is True
            assert "除外" in dlg.st_model_status.GetLabel()

            # Default filter: Lip only (3 items)
            assert dlg.clb_model_morphs.GetStrings() == ["あ", "あ2", "い2"]

            # Enable "その他" without re-reading file
            dlg.cb_panel_other.SetValue(True)
            dlg._on_model_panel_filter_changed(wx.CommandEvent())
            assert dlg.clb_model_morphs.GetStrings() == [
                "[リップ] あ",
                "[リップ] あ2",
                "[リップ] い2",
                "[その他] 口角上げ",
            ]

            # Check multiple items ("あ", "あ2", "口角上げ") and append to vowel "あ"
            dlg.clb_model_morphs.Check(0, True)  # duplicate "あ"
            dlg.clb_model_morphs.Check(1, True)  # "あ2"
            dlg.clb_model_morphs.Check(3, True)  # "口角上げ"
            dlg._on_model_morph_toggled(wx.CommandEvent())
            assert dlg.btn_append_model_morphs.IsEnabled() is True
            assert "選択: 3 件" in dlg.st_model_selection_count.GetLabel()

            dlg._on_append_model_morphs(wx.CommandEvent())
            assert dlg.draft.vowel_targets["あ"] == [
                ("あ", 1.0),
                ("あ2", 1.0),
                ("口角上げ", 1.0),
            ]
            # Checkboxes cleared after append
            assert dlg.get_selected_model_morph_names() == ()
            assert dlg.btn_append_model_morphs.IsEnabled() is False

            # Switch vowel to "え" (disabled) -> model candidates remain loaded and append enables it
            dlg.choice_vowel.SetSelection(3)  # "え"
            dlg._on_vowel_selected(wx.CommandEvent())
            dlg.cb_vowel_enabled.SetValue(False)
            dlg._on_vowel_enabled_changed(wx.CommandEvent())
            assert dlg.draft.vowel_enabled["え"] is False

            dlg.clb_model_morphs.Check(3, True)  # "口角上げ"
            dlg._on_model_morph_toggled(wx.CommandEvent())
            assert dlg.btn_append_model_morphs.IsEnabled() is True
            dlg._on_append_model_morphs(wx.CommandEvent())
            assert dlg.draft.vowel_enabled["え"] is True
            assert dlg.draft.vowel_targets["え"] == [("口角上げ", 1.0)]

            # Loading a second model when display_name is already filled MUST NOT overwrite it
            _run_model_import_sync(dlg, pmd_path, pending_calls, done)
            assert dlg.tc_display_name.GetValue() == "ヘッダモデル名A"
            assert dlg.draft.display_name == "ヘッダモデル名A"
            assert dlg.clb_model_morphs.GetStrings() == ["[リップ] う2"]

            # Failed load MUST NOT destroy previously loaded candidates
            _run_model_import_sync(dlg, tmp_path / "missing.pmx", pending_calls, done)
            assert "読み込みエラー" in dlg.st_model_status.GetLabel()
            assert dlg.clb_model_morphs.GetStrings() == ["[リップ] う2"]

            # Target morph safety limit selector (wx.Choice) syncs with owned target morphs
            assert isinstance(dlg.choice_limit_morph_name, wx.Choice)
            limit_choices = dlg.choice_limit_morph_name.GetStrings()
            assert "口角上げ" in limit_choices
            assert "あ2" in limit_choices
            dlg.choice_limit_morph_name.SetSelection(limit_choices.index("口角上げ"))
            dlg.sc_limit_value.SetValue(0.65)
            dlg._on_set_limit(wx.CommandEvent())
            assert dlg.draft.target_morph_limits["口角上げ"] == pytest.approx(0.65)

            # Confirm produces valid schema-2 ExtendedModelProfile
            confirmed = dlg.try_confirm()
            assert isinstance(confirmed, ExtendedModelProfile)
            assert confirmed.display_name == "ヘッダモデル名A"
            assert [t.name for t in confirmed.vowel_rules["あ"].targets] == ["あ", "あ2", "口角上げ"]
            assert [t.name for t in confirmed.vowel_rules["え"].targets] == ["口角上げ"]
            assert confirmed.target_morph_limits["口角上げ"] == pytest.approx(0.65)
        finally:
            dlg.Destroy()


def test_dialog_active_locked_disables_model_controls_and_close_cancels_worker() -> None:
    with _wx_frame() as frame:
        draft = ExtendedProfileDraftModel.create_default()
        draft.display_name = "適用中モデル"
        dlg = ExtendedProfileEditorDialog(
            frame,
            title="拡張モデルプロファイルを編集",
            draft=draft,
            profile_id=str(uuid.uuid4()),
            preset_options=(("builtin:standard-hold", "標準 (hold)"),),
            active_locked=True,
        )
        try:
            assert dlg.btn_load_model.IsEnabled() is False
            assert dlg.btn_cancel_model_load.IsEnabled() is False
            assert dlg.cb_panel_lip.IsEnabled() is False
            assert dlg.cb_panel_eyebrow.IsEnabled() is False
            assert dlg.cb_panel_eye.IsEnabled() is False
            assert dlg.cb_panel_other.IsEnabled() is False
            assert dlg.clb_model_morphs.IsEnabled() is False
            assert dlg.btn_append_model_morphs.IsEnabled() is False

            # Simulate active cancel token and verify cancel / close cancels it and ignores late result
            token = ModelImportCancelToken()
            dlg._active_model_cancel_token = token
            dlg._model_job_id = 7
            dlg._model_request_revision = 7
            dlg._on_cancel_dialog(wx.CommandEvent())
            assert token.cancel_requested is True
            assert dlg._closed is True

            # Late / post-close callback must be safely ignored
            dlg._on_model_worker_result(
                ModelMorphImportWorkerResult(
                    job_id=7,
                    request_revision=7,
                    status="failed",
                    error_code="read_failed",
                    error_message="late",
                )
            )
        finally:
            dlg.Destroy()


@pytest.mark.parametrize("mode", [ThemeMode.DARK, ThemeMode.LIGHT])
def test_dialog_new_model_pane_widgets_follow_active_theme(mode: str) -> None:
    with _wx_frame() as frame:
        ThemeManager.apply_theme(mode, frame)
        palette = ThemeManager.get_palette()

        draft = ExtendedProfileDraftModel.create_default()
        dlg = ExtendedProfileEditorDialog(
            frame,
            title="拡張モデルプロファイルを作成",
            draft=draft,
            profile_id=None,
            preset_options=(("builtin:standard-hold", "標準 (hold)"),),
        )
        try:
            for btn in (dlg.btn_load_model, dlg.btn_cancel_model_load, dlg.btn_append_model_morphs):
                assert btn.GetBackgroundColour() == palette.panel_bg
                assert btn.GetForegroundColour() == palette.text_fg
                assert btn.focusClr == palette.border

            for cb in (dlg.cb_panel_lip, dlg.cb_panel_eyebrow, dlg.cb_panel_eye, dlg.cb_panel_other):
                assert cb.GetBackgroundColour() == palette.window_bg
                assert cb.GetForegroundColour() == palette.text_fg

            assert dlg.clb_model_morphs.GetBackgroundColour() == palette.panel_bg
            assert dlg.clb_model_morphs.GetForegroundColour() == palette.text_fg
            dlg.clb_model_morphs.SetItems(["あ", "えー"])
            assert dlg.clb_model_morphs.GetItemTextColour(0) == palette.text_fg
            assert dlg.clb_model_morphs.GetItemBackgroundColour(0) == palette.panel_bg
            assert dlg.st_model_status.GetForegroundColour() == palette.muted_text

            # Compact 2-row override layout: controls keep natural width (not full dialog width)
            dlg.Layout()
            assert dlg.sc_upper_limit.GetSize().width <= 130
            assert dlg.choice_override_vowel_mode.GetSize().width <= 130
            assert dlg.sc_override_hold.GetSize().width <= 130
            assert dlg.sc_override_softness.GetSize().width <= 130
            # Row 1: G override + long vowel mode override share same row Y
            assert abs(dlg.cb_upper_override.GetPosition().y - dlg.cb_override_vowel_mode.GetPosition().y) <= 8
            # Row 2: hold frames override + softness frames override share same row Y
            assert abs(dlg.cb_override_hold.GetPosition().y - dlg.cb_override_softness.GetPosition().y) <= 8
            assert dlg.cb_override_hold.GetPosition().y > dlg.cb_upper_override.GetPosition().y
        finally:
            dlg.Destroy()
