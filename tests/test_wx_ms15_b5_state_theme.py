from contextlib import contextmanager
from types import SimpleNamespace
import wx
from wx.lib.buttons import GenBitmapTextButton
from gui_wx.ui_state import UiState
from gui_wx.parameter_panel import ParameterPanel
from gui_wx.theme import (
    ThemeButton,
    ThemeManager,
    ThemeMode,
    ThemePalette,
    ResolvedTheme,
)
from unittest.mock import MagicMock
from tests.helpers import destroy_wx_app, get_or_create_wx_app


@contextmanager
def _wx_frame():
    app, owns_app = get_or_create_wx_app(wx.App, False)
    frame = wx.Frame(None)
    try:
        yield frame
    finally:
        destroy_wx_app(app, frame, owns_app=owns_app)


@contextmanager
def _wx_main_frame():
    app, owns_app = get_or_create_wx_app(wx.App, False)
    frame = None
    try:
        from gui_wx.main_frame import MainFrame

        frame = MainFrame(None)
        yield frame
    finally:
        destroy_wx_app(app, frame, owns_app=owns_app)

def test_uistate_theme_defaults():
    state = UiState()
    assert state.theme_mode == "system"
    assert state.resolved_theme == "dark"

def test_uistate_playback_ready():
    state = UiState()
    assert state.playback_ready == False
    
    state.selected_wav_path = "dummy.wav"
    assert state.playback_ready == True

def test_uistate_analysis_ready():
    state = UiState()
    assert state.analysis_ready == False
    
    state.analysis_result_valid = True
    assert state.analysis_ready == False
    
    state.current_timing_plan = object()
    assert state.analysis_ready == True

def test_theme_manager_resolve():
    assert ThemeManager.resolve_theme(ThemeMode.LIGHT) == ResolvedTheme.LIGHT
    assert ThemeManager.resolve_theme(ThemeMode.DARK) == ResolvedTheme.DARK
    # System resolution relies on wx.App, difficult to test in pure unit tests without an active app

def test_app_controller_theme_change_applies_and_saves():
    from gui_wx.app_controller import AppController

    view = MagicMock()
    view.ui_state = UiState()
    view.ui_state.theme_mode = ThemeMode.DARK
    controller = AppController.__new__(AppController)
    controller.view = view
    controller.begin_debug_operation = MagicMock(return_value=object())
    controller.finish_debug_operation = MagicMock()
    controller.request_settings_save = MagicMock()

    controller.request_change_theme(ThemeMode.LIGHT)

    assert view.ui_state.theme_mode == ThemeMode.LIGHT
    view.apply_theme.assert_called_once_with(ThemeMode.LIGHT)
    controller.request_settings_save.assert_called_once_with()
    controller.finish_debug_operation.assert_called_once()

def test_app_controller_zoom_action_state():
    from gui_wx.app_controller import AppController
    from unittest.mock import Mock
    
    app, owns_app = get_or_create_wx_app(wx.App, False)
    view_mock = Mock()
    st = UiState()
    view_mock.ui_state = st
    
    ctrl = AppController(view_mock)
    app.controller = ctrl
    assert app is not None
    
    # 1. duration 未設定では Zoom In / Out / Reset が false
    state = ctrl.get_zoom_action_state()
    assert state == {"zoom_in": False, "zoom_out": False, "zoom_reset": False}
    
    # Setup dummy analysis and viewport
    class DummyAnalysis:
        duration_sec = 10.0
    st.selected_wav_analysis = DummyAnalysis()
    ctrl.viewport_controller.set_duration(10.0)
    
    # 2. duration 有効、zoom_factor 1 では In: True, Out: False, Reset: True
    state = ctrl.get_zoom_action_state()
    assert state == {"zoom_in": True, "zoom_out": False, "zoom_reset": True}
    
    # 3. zoom_factor 8 では In: False, Out: True, Reset: True
    ctrl.viewport_controller.zoom_in() # 2x
    ctrl.viewport_controller.zoom_in() # 4x
    ctrl.viewport_controller.zoom_in() # 8x
    state = ctrl.get_zoom_action_state()
    assert state == {"zoom_in": False, "zoom_out": True, "zoom_reset": True}
    
    # 4. busy 中は全 Zoom false
    st.is_busy = True
    state = ctrl.get_zoom_action_state()
    assert state == {"zoom_in": False, "zoom_out": False, "zoom_reset": False}
    st.is_busy = False
    
    # 5. analysis_result_valid == False でも duration が有効なら Zoom は有効になり得る
    st.analysis_result_valid = False
    state = ctrl.get_zoom_action_state()
    assert state["zoom_reset"] == True

    destroy_wx_app(app, owns_app=owns_app)


def test_theme_button_accepts_missing_bitmap_and_keeps_text_label():
    with _wx_frame() as frame:
        button = ThemeButton(frame, label="TEXT 読込")

        assert button.GetLabel() == "TEXT 読込"
        assert button.GetBitmapLabel() is None


def test_theme_button_recalculates_label_size_but_preserves_fixed_icon_size():
    with _wx_frame() as frame:
        sizer = wx.BoxSizer(wx.HORIZONTAL)
        label_button = ThemeButton(frame, label="TEXT 読込")
        fixed_button = ThemeButton(frame, label="")
        fixed_button.SetMinSize(wx.Size(32, 32))
        fixed_button.SetMaxSize(wx.Size(32, 32))
        fixed_button.SetSize(wx.Size(32, 32))
        sizer.Add(label_button, 0)
        sizer.Add(fixed_button, 0)
        frame.SetSizer(sizer)
        frame.Layout()

        label_width_before_icon = label_button.GetSize().width
        label_button.SetBitmap(wx.Bitmap(24, 24))
        frame.Layout()

        assert label_button.GetSize().width > label_width_before_icon

        fixed_button.SetBitmap(wx.Bitmap(24, 24))
        frame.Layout()

        assert fixed_button.GetSize() == wx.Size(32, 32)


def test_theme_button_centers_bitmap_text_gap_with_combined_label_width(monkeypatch):
    with _wx_frame() as frame:
        button = ThemeButton(frame, label="TEXT 読込")
        button.SetBitmap(wx.Bitmap(24, 24))
        measured_widths = []

        def record_base_draw(self, dc, width, height, dx=0, dy=0):
            measured_widths.append(width)

        monkeypatch.setattr(GenBitmapTextButton, "DrawLabel", record_base_draw)
        button.DrawLabel(None, 100, 32)
        assert measured_widths[-1] == 98

        button.SetLabel("")
        button.DrawLabel(None, 100, 32)
        assert measured_widths[-1] == 100


def test_theme_button_dark_border_uses_one_dip_palette_pen(monkeypatch):
    class RecordingDC:
        pen = None
        rectangle = None

        def SetPen(self, pen):
            self.pen = pen

        def SetBrush(self, brush):
            self.brush = brush

        def DrawRectangle(self, x, y, width, height):
            self.rectangle = (x, y, width, height)

    with _wx_frame() as frame:
        button = ThemeButton(frame, label="枠")
        palette = ThemePalette(is_dark=True)
        monkeypatch.setattr(
            ThemeManager,
            "get_palette",
            classmethod(lambda cls: palette),
        )
        dc = RecordingDC()

        button.DrawBezel(dc, 0, 0, 40, 20)

        assert dc.pen.GetWidth() == max(1, int(button.FromDIP(1)))
        assert dc.pen.GetColour() == palette.border
        assert dc.rectangle == (0, 0, 41, 21)


def test_theme_button_light_bezel_uses_native_renderer(monkeypatch):
    class RecordingRenderer:
        arguments = None

        def DrawPushButton(self, *arguments):
            self.arguments = arguments

    with _wx_frame() as frame:
        button = ThemeButton(frame, label="枠")
        palette = ThemePalette(is_dark=False)
        renderer = RecordingRenderer()
        monkeypatch.setattr(
            ThemeManager,
            "get_palette",
            classmethod(lambda cls: palette),
        )
        monkeypatch.setattr(
            wx,
            "RendererNative",
            SimpleNamespace(Get=lambda: renderer),
        )

        button.DrawBezel(None, 1, 2, 40, 20)

        assert renderer.arguments[0] is button
        assert renderer.arguments[2] == wx.Rect(1, 2, 40, 20)


def test_theme_manager_custom_border_uses_palette_and_dpi_width(monkeypatch):
    class RecordingDC:
        pen = None
        rectangle = None

        def SetPen(self, pen):
            self.pen = pen

        def SetBrush(self, brush):
            self.brush = brush

        def DrawRectangle(self, x, y, width, height):
            self.rectangle = (x, y, width, height)

    class DpiWindow:
        def FromDIP(self, value):
            return value * 2

    palette = ThemePalette(is_dark=True)
    monkeypatch.setattr(ThemeManager, "_current_palette", palette)
    dc = RecordingDC()

    with _wx_frame():
        ThemeManager.draw_border(dc, wx.Rect(3, 4, 30, 20), DpiWindow())

    assert dc.pen.GetWidth() == 2
    assert dc.pen.GetColour() == palette.border
    assert dc.rectangle == (3, 4, 29, 19)


def test_theme_manager_dark_borders_restore_original_styles_in_light():
    with _wx_frame() as frame:
        text = wx.TextCtrl(frame, style=wx.BORDER_NONE)
        spin = wx.SpinCtrlDouble(frame, style=wx.BORDER_NONE)
        native_button = wx.Button(frame, label="native", style=wx.BORDER_NONE)
        choice = wx.Choice(frame, choices=["one", "two"], style=wx.BORDER_SIMPLE)
        notebook = wx.Notebook(frame, style=wx.BORDER_SIMPLE)
        original_styles = {
            control: control.GetWindowStyleFlag() & wx.BORDER_MASK
            for control in (text, spin, native_button, choice, notebook)
        }

        ThemeManager._apply_to_window_tree(frame, ThemePalette(is_dark=True))

        assert text.GetWindowStyleFlag() & wx.BORDER_MASK == wx.BORDER_NONE
        assert spin.GetWindowStyleFlag() & wx.BORDER_MASK == wx.BORDER_NONE
        assert native_button.GetWindowStyleFlag() & wx.BORDER_MASK == wx.BORDER_SIMPLE
        assert choice.GetWindowStyleFlag() & wx.BORDER_MASK == original_styles[choice]
        assert notebook.GetWindowStyleFlag() & wx.BORDER_MASK == wx.BORDER_NONE

        ThemeManager._apply_to_window_tree(frame, ThemePalette(is_dark=False))

        for control, original_style in original_styles.items():
            assert control.GetWindowStyleFlag() & wx.BORDER_MASK == original_style


def test_parameter_frame_spin_double_event_commits_output_settings():
    with _wx_main_frame() as frame:
        frame.apply_settings({})
        frame.commit_generation_settings = MagicMock()
        controls = (
            frame.param_panel.sc_hold_frames,
            frame.param_panel.sc_softness_frames,
        )

        for expected_call_count, control in enumerate(controls, start=1):
            event = wx.SpinDoubleEvent(
                wx.EVT_SPINCTRLDOUBLE.typeId,
                control.GetId(),
                control.GetValue(),
            )
            event.SetEventObject(control)
            control.GetEventHandler().ProcessEvent(event)
            assert frame.commit_generation_settings.call_count == expected_call_count


def test_parameter_panel_numeric_controls_share_double_type_and_integer_getters():
    with _wx_frame() as frame:
        panel = ParameterPanel(frame)

        assert isinstance(panel.sc_morph_limit, wx.SpinCtrlDouble)
        assert isinstance(panel.sc_hold_frames, wx.SpinCtrlDouble)
        assert isinstance(panel.sc_softness_frames, wx.SpinCtrlDouble)
        assert panel.sc_hold_frames.GetDigits() == 0
        assert panel.sc_softness_frames.GetDigits() == 0

        panel.set_closing_hold_frames(7)
        panel.set_closing_softness_frames(11)

        assert panel.get_closing_hold_frames() == 7
        assert type(panel.get_closing_hold_frames()) is int
        assert panel.get_closing_softness_frames() == 11
        assert type(panel.get_closing_softness_frames()) is int
