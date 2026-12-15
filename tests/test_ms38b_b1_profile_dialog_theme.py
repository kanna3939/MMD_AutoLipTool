from __future__ import annotations

from contextlib import contextmanager

import pytest
import wx

from gui_wx.extended_profile_editor_dialog import (
    ExtendedProfileDraftModel,
    ExtendedProfileEditorDialog,
    VmdMorphImportDialog,
)
from gui_wx.right_pane import RightPane
from gui_wx.theme import ResolvedTheme, ThemeManager, ThemeMode, ThemePalette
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


def _create_editor_dialog(parent: wx.Window) -> ExtendedProfileEditorDialog:
    draft = ExtendedProfileDraftModel.create_default()
    draft.display_name = "テーマテスト"
    return ExtendedProfileEditorDialog(
        parent,
        title="拡張モデルプロファイルを作成",
        draft=draft,
        profile_id=None,
        preset_options=(("builtin:standard-hold", "標準 (hold)"),),
    )


def test_apply_current_theme_preserves_global_state_and_handles_none() -> None:
    with _wx_frame() as frame:
        ThemeManager.apply_theme(ThemeMode.DARK, frame)
        palette_before = ThemeManager.get_palette()
        resolved_before = ThemeManager._resolved_theme

        assert ThemeManager.apply_current_theme(None) == ResolvedTheme.DARK
        assert ThemeManager.get_palette() is palette_before
        assert ThemeManager._resolved_theme == resolved_before

        child_dialog = wx.Dialog(frame, title="子ダイアログ")
        try:
            assert ThemeManager.apply_current_theme(child_dialog) == ResolvedTheme.DARK
            assert ThemeManager.get_palette() is palette_before
            assert ThemeManager._resolved_theme == resolved_before
            assert child_dialog.GetBackgroundColour() == palette_before.window_bg
            assert child_dialog.GetForegroundColour() == palette_before.text_fg
        finally:
            child_dialog.Destroy()


@pytest.mark.parametrize(
    ("mode", "expected_is_dark"),
    [
        (ThemeMode.DARK, True),
        (ThemeMode.LIGHT, False),
    ],
)
def test_extended_profile_editor_dialog_applies_active_theme_and_keeps_emphasis_colors(
    mode: str,
    expected_is_dark: bool,
) -> None:
    with _wx_frame() as frame:
        ThemeManager.apply_theme(mode, frame)
        palette = ThemeManager.get_palette()
        assert palette.is_dark is expected_is_dark

        dlg = _create_editor_dialog(frame)
        try:
            # Global theme state must remain unchanged
            assert ThemeManager.get_palette() is palette

            # Dialog base colors
            assert dlg.GetBackgroundColour() == palette.window_bg
            assert dlg.GetForegroundColour() == palette.text_fg

            # All ThemeButtons receive matching panel bg, text fg, and border focus color
            buttons = (
                dlg.btn_add_target,
                dlg.btn_update_target,
                dlg.btn_remove_target,
                dlg.btn_import_vmd,
                dlg.btn_set_limit,
                dlg.btn_remove_limit,
                dlg.btn_ok,
                dlg.btn_cancel,
            )
            for button in buttons:
                assert button.GetBackgroundColour() == palette.panel_bg
                assert button.GetForegroundColour() == palette.text_fg
                assert button.focusClr == palette.border

            # ListBoxes receive panel bg / text fg
            for listbox in (dlg.lb_targets, dlg.lb_target_limits):
                assert listbox.GetBackgroundColour() == palette.panel_bg
                assert listbox.GetForegroundColour() == palette.text_fg

            # Dialog-direct CheckBoxes and StaticBoxes receive window_bg / text_fg
            for checkbox in (
                dlg.cb_upper_override,
                dlg.cb_override_hold,
                dlg.cb_override_softness,
                dlg.cb_override_vowel_mode,
                dlg.cb_vowel_enabled,
                dlg.cb_vowel_limit,
            ):
                assert checkbox.GetBackgroundColour() == palette.window_bg
                assert checkbox.GetForegroundColour() == palette.text_fg

            static_boxes = [
                child for child in dlg.GetChildren() if isinstance(child, wx.StaticBox)
            ]
            assert len(static_boxes) >= 2
            for static_box in static_boxes:
                assert static_box.GetBackgroundColour() == palette.window_bg
                assert static_box.GetForegroundColour() == palette.text_fg

            # Dedicated emphasis/muted colors are preserved after tree application
            assert dlg.st_preview_notice.GetForegroundColour() == palette.muted_text
            assert dlg.st_g_reference_info.GetForegroundColour() == palette.muted_text
            assert dlg.st_orphan_warning.GetForegroundColour() == palette.attention_text
            assert dlg.st_error.GetForegroundColour() == palette.attention_text
        finally:
            dlg.Destroy()


def test_listbox_border_switches_for_dark_and_restores_in_light() -> None:
    with _wx_frame() as frame:
        listbox = wx.ListBox(frame, choices=["あ", "い"], style=wx.BORDER_DEFAULT)
        checklist = wx.CheckListBox(frame, choices=["う"], style=wx.BORDER_DEFAULT)
        orig_lb_border = listbox.GetWindowStyleFlag() & wx.BORDER_MASK
        orig_clb_border = checklist.GetWindowStyleFlag() & wx.BORDER_MASK

        ThemeManager._apply_to_window_tree(frame, ThemePalette(is_dark=True))
        assert (listbox.GetWindowStyleFlag() & wx.BORDER_MASK) == wx.BORDER_SIMPLE
        assert (checklist.GetWindowStyleFlag() & wx.BORDER_MASK) == wx.BORDER_SIMPLE

        ThemeManager._apply_to_window_tree(frame, ThemePalette(is_dark=False))
        assert (listbox.GetWindowStyleFlag() & wx.BORDER_MASK) == orig_lb_border
        assert (checklist.GetWindowStyleFlag() & wx.BORDER_MASK) == orig_clb_border


@pytest.mark.parametrize("mode", [ThemeMode.DARK, ThemeMode.LIGHT])
def test_vmd_morph_import_dialog_applies_active_theme(mode: str) -> None:
    with _wx_frame() as frame:
        ThemeManager.apply_theme(mode, frame)
        palette = ThemeManager.get_palette()

        dlg = VmdMorphImportDialog(frame, target_vowel="あ")
        try:
            assert ThemeManager.get_palette() is palette
            assert dlg.GetBackgroundColour() == palette.window_bg
            assert dlg.GetForegroundColour() == palette.text_fg

            for button in (
                dlg.btn_browse,
                dlg.btn_load_vmd,
                dlg.btn_cancel_load,
                dlg.btn_confirm,
                dlg.btn_close,
            ):
                assert button.GetBackgroundColour() == palette.panel_bg
                assert button.GetForegroundColour() == palette.text_fg
                assert button.focusClr == palette.border

            assert dlg.clb_candidates.GetBackgroundColour() == palette.panel_bg
            assert dlg.clb_candidates.GetForegroundColour() == palette.text_fg
            dlg.clb_candidates.SetItems(["あ", "い"])
            assert dlg.clb_candidates.GetItemTextColour(0) == palette.text_fg
            assert dlg.clb_candidates.GetItemBackgroundColour(0) == palette.panel_bg
            assert dlg.st_q1_notice.GetForegroundColour() == palette.muted_text
        finally:
            dlg.Destroy()


@pytest.mark.parametrize("mode", [ThemeMode.DARK, ThemeMode.LIGHT])
def test_checkbox_uses_panel_bg_inside_right_pane_and_window_bg_inside_dialog(
    mode: str,
) -> None:
    with _wx_frame() as frame:
        pane = RightPane(frame)
        ThemeManager.apply_theme(mode, frame)
        palette = ThemeManager.get_palette()

        # CheckBox inside RightPane (wx.Panel) uses panel_bg
        assert pane.chk_manual_overlap_limit_override.GetBackgroundColour() == palette.panel_bg
        assert pane.chk_manual_overlap_limit_override.GetForegroundColour() == palette.text_fg

        # Dialog opened with RightPane as parent (no ui_state attribute) keeps global theme intact
        dlg = _create_editor_dialog(pane)
        try:
            assert ThemeManager.get_palette() is palette
            assert dlg.cb_upper_override.GetBackgroundColour() == palette.window_bg
            assert dlg.cb_upper_override.GetForegroundColour() == palette.text_fg
        finally:
            dlg.Destroy()
