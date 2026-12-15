from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
import uuid

import wx

from src.core.extended_model_profiles import (
    ExtendedModelProfile,
    ExtendedProfileContractError,
    LogicalVowelRule,
    MAX_MORPHS_PER_VOWEL,
    TargetMorphMapping,
    normalize_extended_limit,
    normalize_extended_weight,
    validate_target_morph_name,
)
from src.core.model_morph_import import (
    MODEL_MORPH_PANEL_EYE,
    MODEL_MORPH_PANEL_EYEBROW,
    MODEL_MORPH_PANEL_LABELS_JA,
    MODEL_MORPH_PANEL_LIP,
    MODEL_MORPH_PANEL_OTHER,
    ModelMorphEntry,
    ModelMorphImportError,
    ModelMorphImportResult,
)
from src.core.model_profiles import (
    ModelProfile,
    ProfileContractError,
    ProfileGenerationOverrides,
)
from src.core.morph_name_sets import (
    SEMANTIC_VOWEL_ORDER,
    get_builtin_morph_name_set,
)
from src.core.vmd_morph_import import (
    VMD_FRAME_NO_MAX,
    VMD_IMPORT_DEFAULT_FRAME_NO,
    VmdMorphCandidate,
    VmdMorphImportError,
    build_target_morph_mappings_from_selection,
)
from gui_wx.model_morph_import_worker import (
    ModelImportCancelToken,
    ModelMorphImportWorker,
    ModelMorphImportWorkerResult,
    is_stale_model_import_result,
)
from gui_wx.theme import ThemeButton, ThemedCheckListCtrl, ThemeManager
from gui_wx.vmd_import_worker import (
    VmdImportCancelToken,
    VmdMorphImportWorker,
    VmdMorphImportWorkerResult,
    is_stale_import_result,
)


PREVIEW_LOGICAL_VOWEL_NOTICE = (
    "Previewは論理母音を表示します。"
    "モーフ差し替え・複合モーフおよび実モーフ安全上限はVMD出力時に適用されます。"
)

VMD_IMPORT_Q1_NOTICE = (
    "VMDから読み込んだ値は論理母音1.0時の変換係数としてそのまま登録されます"
    "（現在のモーフ最大値で割り戻しません）。確定するまでプロファイルは変更されません。"
)

ORPHANED_TARGET_LIMIT_WARNING = (
    "出力対象に含まれない実モーフの上限が残っています。"
    "不要な上限を削除するか、対象モーフを再追加してください: "
)

APPLICATION_G_LOCK_GUIDANCE = (
    "基準値を変更するにはプロファイルを解除して全体モーフ最大値を変更してください。"
)


def format_application_g_source_label(source: str) -> str:
    if source == "saved":
        return "設定保存済み"
    if source == "initialized_from_morph_upper_limit":
        return "既存上限から初期採用"
    return "既定値"


def format_extended_profile_error_ja(error: Exception) -> str:
    code = getattr(error, "error_code", None)
    messages = {
        "invalid_display_name": "プロファイル名は1〜100文字の単一行で入力してください。",
        "invalid_limit": "上限値は0.0〜10.0の有限な数値で入力してください。",
        "invalid_weight": "変換係数は0.0〜1.0の有限な数値で入力してください。",
        "invalid_target_morph_name": "モーフ名は制御文字を含まない空でない文字列で入力してください。",
        "target_morph_name_encoding_invalid": "モーフ名にShift-JISへ変換できない文字が含まれています。",
        "target_morph_name_too_long": "モーフ名はShift-JISで15バイト以内にしてください。",
        "disabled_vowel_targets_not_empty": "無効な母音には構成モーフを登録できません。",
        "enabled_vowel_targets_empty": "有効な母音には少なくとも1件の構成モーフが必要です。",
        "vowel_targets_limit_exceeded": f"1母音あたりの構成モーフは最大{MAX_MORPHS_PER_VOWEL}件までです。",
        "enabled_vowel_all_zero_weights": "有効な母音には0より大きい変換係数のモーフが少なくとも1件必要です。",
        "duplicate_target_morph": "同じ母音内でモーフ名が重複しています。",
        "target_morph_bytes_collision": "異なるモーフ名がShift-JISバイト列で衝突しています。",
        "target_morph_limit_unowned": "出力対象に含まれない実モーフの安全上限が残っています。",
        "selection_limit_exceeded": f"一度に登録できるモーフは最大{MAX_MORPHS_PER_VOWEL}件までです。",
        "empty_selection": "登録するモーフを1件以上選択してください。",
        "duplicate_selection": "同じモーフが重複選択されています。",
        "file_not_found": "指定されたVMDファイルが見つかりません。",
        "not_regular_file": "指定されたパスは通常ファイルではありません。",
        "file_too_large": "VMDファイルサイズが上限(128 MiB)を超えています。",
        "invalid_header": "Vocaloid Motion Data 0002 形式のVMDではありません。",
        "truncated_file": "VMDファイルが途中で途切れています。",
        "bone_count_exceeded": "ボーンフレーム件数が上限を超えています。",
        "morph_count_exceeded": "モーフフレーム件数が上限を超えています。",
        "invalid_morph_name_padding": "モーフ名領域に不正なパディングバイトが含まれています。",
        "invalid_morph_name_encoding": "VMD内にShift-JISとして不正なモーフ名があります。",
        "invalid_morph_name": "VMD内に不正なモーフ名があります。",
        "invalid_morph_value": "VMD内に0.0〜1.0の範囲外または非有限なモーフ値があります。",
        "duplicate_morph_record": "VMD内に同一フレーム・同一モーフ名の重複レコードがあります。",
        "encoded_name_collision": "VMD内にShift-JISバイト列が衝突するモーフ名があります。",
        "candidate_limit_exceeded": "指定フレームのモーフ候補数が上限(10,000件)を超えています。",
        "file_changed_during_read": "読み込み中にVMDファイルが変更されました。再度読み込んでください。",
        "invalid_frame_no": f"フレーム番号は0〜{VMD_FRAME_NO_MAX}の整数で入力してください。",
    }
    if isinstance(code, str) and code in messages:
        return messages[code]
    return str(error) or error.__class__.__name__


def format_model_import_error_ja(error: Exception) -> str:
    code = getattr(error, "error_code", None)
    messages = {
        "file_not_found": "指定されたモデルファイルが見つかりません。",
        "not_regular_file": "指定されたパスは通常ファイルではありません。",
        "file_too_large": "モデルファイルサイズが上限(256 MiB)を超えています。",
        "invalid_header": "PMXまたはPMD形式のモデルファイルではありません。",
        "unsupported_version": "非対応のPMX/PMDバージョンです（PMX 2.0/2.1・PMD 1.0に対応）。",
        "truncated_file": "モデルファイルが途中で途切れています。",
        "section_count_exceeded": "モデル内のデータ件数が対応上限を超えています。",
        "morph_count_exceeded": "モデル内のモーフ件数が対応上限を超えています。",
        "unsupported_vertex_weight_type": "非対応の頂点ウェイト形式が含まれています。",
        "invalid_material_toon_flag": "材質のToon設定が不正です。",
        "unsupported_morph_type": "非対応のモーフ種別が含まれています。",
        "file_changed_during_read": "読み込み中にモデルファイルが変更されました。再度読み込んでください。",
        "read_failed": "モデルファイルの読み込みに失敗しました。",
    }
    if isinstance(code, str) and code in messages:
        return messages[code]
    return str(error) or error.__class__.__name__


@dataclass(frozen=True)
class ModelTargetAppendSummary:
    added_names: tuple[str, ...]
    skipped_duplicates: tuple[str, ...]
    skipped_limit: tuple[str, ...]


class ExtendedProfileDraftModel:
    """UI-independent draft state and validation model for ExtendedModelProfile."""

    def __init__(
        self,
        *,
        display_name: str = "",
        morph_upper_limit: float | None = None,
        default_preset_id: str = "builtin:standard-hold",
        generation_overrides: ProfileGenerationOverrides | None = None,
        vowel_enabled: dict[str, bool] | None = None,
        vowel_upper_limits: dict[str, float | None] | None = None,
        vowel_targets: dict[str, list[tuple[str, float]]] | None = None,
        target_morph_limits: dict[str, float] | None = None,
    ) -> None:
        self.display_name = display_name
        self.morph_upper_limit = morph_upper_limit
        self.default_preset_id = default_preset_id
        self.generation_overrides = (
            generation_overrides
            if generation_overrides is not None
            else ProfileGenerationOverrides()
        )
        self.vowel_enabled: dict[str, bool] = {
            vowel: True for vowel in SEMANTIC_VOWEL_ORDER
        }
        if vowel_enabled is not None:
            for vowel in SEMANTIC_VOWEL_ORDER:
                if vowel in vowel_enabled:
                    self.vowel_enabled[vowel] = bool(vowel_enabled[vowel])

        self.vowel_upper_limits: dict[str, float | None] = {
            vowel: None for vowel in SEMANTIC_VOWEL_ORDER
        }
        if vowel_upper_limits is not None:
            for vowel in SEMANTIC_VOWEL_ORDER:
                if vowel in vowel_upper_limits:
                    self.vowel_upper_limits[vowel] = vowel_upper_limits[vowel]

        self.vowel_targets: dict[str, list[tuple[str, float]]] = {
            vowel: [(vowel, 1.0)] for vowel in SEMANTIC_VOWEL_ORDER
        }
        if vowel_targets is not None:
            for vowel in SEMANTIC_VOWEL_ORDER:
                if vowel in vowel_targets:
                    self.vowel_targets[vowel] = list(vowel_targets[vowel])

        self.target_morph_limits: dict[str, float] = (
            dict(target_morph_limits) if target_morph_limits is not None else {}
        )

    @classmethod
    def create_default(
        cls,
        *,
        default_preset_id: str = "builtin:standard-hold",
    ) -> "ExtendedProfileDraftModel":
        return cls(default_preset_id=default_preset_id)

    @classmethod
    def from_extended_profile(
        cls,
        profile: ExtendedModelProfile,
    ) -> "ExtendedProfileDraftModel":
        return cls(
            display_name=profile.display_name,
            morph_upper_limit=profile.morph_upper_limit,
            default_preset_id=profile.default_preset_id,
            generation_overrides=profile.generation_overrides,
            vowel_enabled={
                vowel: profile.vowel_rules[vowel].enabled
                for vowel in SEMANTIC_VOWEL_ORDER
            },
            vowel_upper_limits={
                vowel: profile.vowel_rules[vowel].upper_limit
                for vowel in SEMANTIC_VOWEL_ORDER
            },
            vowel_targets={
                vowel: [(t.name, t.weight) for t in profile.vowel_rules[vowel].targets]
                for vowel in SEMANTIC_VOWEL_ORDER
            },
            target_morph_limits=dict(profile.target_morph_limits),
        )

    @classmethod
    def from_legacy_as_new_extended(
        cls,
        legacy_profile: ModelProfile,
    ) -> "ExtendedProfileDraftModel":
        """Create an independent extended draft copied from a legacy profile without mutating it."""
        morph_set = get_builtin_morph_name_set(legacy_profile.morph_name_set_id)
        vowel_targets = {
            vowel: [(output_name, 1.0)]
            for vowel, output_name in zip(SEMANTIC_VOWEL_ORDER, morph_set.output_names)
        }
        copied_name = f"{legacy_profile.display_name} (拡張)"
        if len(copied_name) > 100:
            copied_name = copied_name[:100]
        return cls(
            display_name=copied_name,
            morph_upper_limit=legacy_profile.morph_upper_limit,
            default_preset_id=legacy_profile.default_preset_id,
            generation_overrides=legacy_profile.generation_overrides,
            vowel_enabled={vowel: True for vowel in SEMANTIC_VOWEL_ORDER},
            vowel_upper_limits={vowel: None for vowel in SEMANTIC_VOWEL_ORDER},
            vowel_targets=vowel_targets,
            target_morph_limits={},
        )

    def set_vowel_enabled(self, vowel: str, enabled: bool) -> None:
        self._require_vowel(vowel)
        self.vowel_enabled[vowel] = bool(enabled)
        if not enabled:
            self.vowel_targets[vowel] = []

    def set_vowel_upper_limit(self, vowel: str, limit: float | None) -> None:
        self._require_vowel(vowel)
        normalized = normalize_extended_limit(limit, f"vowel_rules[{vowel}].upper_limit", allow_none=True)
        self.vowel_upper_limits[vowel] = normalized

    def add_target(self, vowel: str, name: str, weight: float) -> None:
        self._require_vowel(vowel)
        current = self.vowel_targets[vowel]
        if len(current) >= MAX_MORPHS_PER_VOWEL:
            raise ExtendedProfileContractError(
                "vowel_targets_limit_exceeded",
                f"targets must contain at most {MAX_MORPHS_PER_VOWEL} items",
                field_name="targets",
            )
        validate_target_morph_name(name, "target.name")
        normalized_weight = normalize_extended_weight(weight, "target.weight")
        if any(existing_name == name for existing_name, _ in current):
            raise ExtendedProfileContractError(
                "duplicate_target_morph",
                f"duplicate target morph name in vowel rule: {name!r}",
                field_name="targets",
            )
        current.append((name, normalized_weight))
        self.vowel_enabled[vowel] = True

    def update_target(self, vowel: str, index: int, name: str, weight: float) -> None:
        self._require_vowel(vowel)
        current = self.vowel_targets[vowel]
        if not (0 <= index < len(current)):
            raise IndexError("target index out of range")
        validate_target_morph_name(name, "target.name")
        normalized_weight = normalize_extended_weight(weight, "target.weight")
        if any(
            idx != index and existing_name == name
            for idx, (existing_name, _) in enumerate(current)
        ):
            raise ExtendedProfileContractError(
                "duplicate_target_morph",
                f"duplicate target morph name in vowel rule: {name!r}",
                field_name="targets",
            )
        current[index] = (name, normalized_weight)

    def remove_target(self, vowel: str, index: int) -> None:
        """Remove a target morph from a vowel without auto-deleting target_morph_limits."""
        self._require_vowel(vowel)
        current = self.vowel_targets[vowel]
        if not (0 <= index < len(current)):
            raise IndexError("target index out of range")
        current.pop(index)

    def apply_vmd_selection(
        self,
        vowel: str,
        candidates: Sequence[VmdMorphCandidate],
        selected_names: Sequence[str],
    ) -> tuple[TargetMorphMapping, ...]:
        """Apply user-selected VMD candidates to a vowel via B2 shared validation."""
        self._require_vowel(vowel)
        mappings = build_target_morph_mappings_from_selection(candidates, selected_names)
        self.vowel_enabled[vowel] = True
        self.vowel_targets[vowel] = [(m.name, m.weight) for m in mappings]
        return mappings

    def append_model_targets(
        self,
        vowel: str,
        names: Sequence[str],
        *,
        default_weight: float = 1.0,
    ) -> ModelTargetAppendSummary:
        """Append model morph candidates to a vowel with default_weight, skipping duplicates/overflow."""
        self._require_vowel(vowel)
        normalized_weight = normalize_extended_weight(default_weight, "target.weight")
        current = self.vowel_targets[vowel]
        existing_encoded: set[bytes] = set()
        for existing_name, _ in current:
            try:
                existing_encoded.add(validate_target_morph_name(existing_name, "target.name"))
            except ExtendedProfileContractError:
                continue

        added: list[str] = []
        skipped_duplicates: list[str] = []
        skipped_limit: list[str] = []

        for name in names:
            encoded = validate_target_morph_name(name, "target.name")
            if encoded in existing_encoded:
                skipped_duplicates.append(name)
                continue
            if len(current) >= MAX_MORPHS_PER_VOWEL:
                skipped_limit.append(name)
                continue
            current.append((name, normalized_weight))
            existing_encoded.add(encoded)
            added.append(name)

        if added:
            self.vowel_enabled[vowel] = True

        return ModelTargetAppendSummary(
            added_names=tuple(added),
            skipped_duplicates=tuple(skipped_duplicates),
            skipped_limit=tuple(skipped_limit),
        )

    def set_target_morph_limit(self, name: str, limit: float) -> None:
        validate_target_morph_name(name, "target_morph_limits key")
        normalized = normalize_extended_limit(limit, f"target_morph_limits[{name}]", allow_none=False)
        assert normalized is not None
        self.target_morph_limits[name] = normalized

    def remove_target_morph_limit(self, name: str) -> None:
        self.target_morph_limits.pop(name, None)

    def owned_target_morphs(self) -> tuple[str, ...]:
        owned_by_bytes: dict[bytes, str] = {}
        for vowel in SEMANTIC_VOWEL_ORDER:
            if not self.vowel_enabled[vowel]:
                continue
            for name, weight in self.vowel_targets[vowel]:
                if weight <= 0.0:
                    continue
                try:
                    encoded = validate_target_morph_name(name, "target.name")
                except ExtendedProfileContractError:
                    continue
                owned_by_bytes[encoded] = name
        return tuple(owned_by_bytes[enc] for enc in sorted(owned_by_bytes))

    def orphaned_target_limits(self) -> tuple[str, ...]:
        owned_set = frozenset(self.owned_target_morphs())
        return tuple(
            name for name in self.target_morph_limits if name not in owned_set
        )

    def build_profile(self, profile_id: str) -> ExtendedModelProfile:
        orphaned = self.orphaned_target_limits()
        if orphaned:
            raise ExtendedProfileContractError(
                "target_morph_limit_unowned",
                f"{ORPHANED_TARGET_LIMIT_WARNING}{', '.join(orphaned)}",
                field_name="target_morph_limits",
            )
        rules: dict[str, LogicalVowelRule] = {}
        for vowel in SEMANTIC_VOWEL_ORDER:
            enabled = self.vowel_enabled[vowel]
            targets = tuple(
                TargetMorphMapping(name=name, weight=weight)
                for name, weight in self.vowel_targets[vowel]
            )
            rules[vowel] = LogicalVowelRule(
                enabled=enabled,
                upper_limit=self.vowel_upper_limits[vowel],
                targets=targets,
            )
        return ExtendedModelProfile(
            id=profile_id,
            display_name=self.display_name,
            morph_upper_limit=self.morph_upper_limit,
            generation_overrides=self.generation_overrides,
            default_preset_id=self.default_preset_id,
            vowel_rules=rules,
            target_morph_limits=dict(self.target_morph_limits),
        )

    @staticmethod
    def _require_vowel(vowel: str) -> None:
        if vowel not in SEMANTIC_VOWEL_ORDER:
            raise ValueError(f"unsupported semantic vowel: {vowel!r}")


class VmdMorphImportDialog(wx.Dialog):
    """Non-blocking external VMD morph candidate selector dialog (max 8 targets, Q1)."""

    def __init__(
        self,
        parent: wx.Window | None,
        *,
        target_vowel: str = "あ",
        call_after: Callable[..., None] = wx.CallAfter,
    ) -> None:
        super().__init__(
            parent,
            title=f"VMDからモーフ構成を読み込み（母音: {target_vowel}）",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self._target_vowel = target_vowel
        self._call_after = call_after
        self._closed = False
        self._job_id = 0
        self._request_revision = 0
        self._active_worker: VmdMorphImportWorker | None = None
        self._active_cancel_token: VmdImportCancelToken | None = None
        self._candidates: tuple[VmdMorphCandidate, ...] = ()
        self.selected_mappings: tuple[TargetMorphMapping, ...] | None = None

        self._init_ui()
        self.Bind(wx.EVT_CLOSE, self._on_close)

    def _init_ui(self) -> None:
        sizer = wx.BoxSizer(wx.VERTICAL)

        file_row = wx.BoxSizer(wx.HORIZONTAL)
        file_row.Add(wx.StaticText(self, label="VMDファイル:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.tc_vmd_path = wx.TextCtrl(self, value="")
        file_row.Add(self.tc_vmd_path, 1, wx.EXPAND | wx.RIGHT, 6)
        self.btn_browse = ThemeButton(self, label="参照...")
        file_row.Add(self.btn_browse, 0)
        sizer.Add(file_row, 0, wx.ALL | wx.EXPAND, 8)

        frame_row = wx.BoxSizer(wx.HORIZONTAL)
        frame_row.Add(wx.StaticText(self, label="対象フレーム:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.tc_target_frame = wx.TextCtrl(self, value=str(VMD_IMPORT_DEFAULT_FRAME_NO), size=(110, -1))
        frame_row.Add(self.tc_target_frame, 0, wx.RIGHT, 8)
        self.btn_load_vmd = ThemeButton(self, label="読み込み")
        self.btn_cancel_load = ThemeButton(self, label="読込キャンセル")
        self.btn_cancel_load.Enable(False)
        frame_row.Add(self.btn_load_vmd, 0, wx.RIGHT, 6)
        frame_row.Add(self.btn_cancel_load, 0)
        sizer.Add(frame_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        self.st_q1_notice = wx.StaticText(self, label=VMD_IMPORT_Q1_NOTICE)
        self.st_q1_notice.Wrap(520)
        sizer.Add(self.st_q1_notice, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        self.st_status = wx.StaticText(self, label="VMDファイルとフレーム番号を指定して読み込んでください。")
        self.st_status.Wrap(520)
        sizer.Add(self.st_status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        self.clb_candidates = ThemedCheckListCtrl(self, choices=[], size=(520, 220))
        sizer.Add(self.clb_candidates, 1, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        self.st_selection_count = wx.StaticText(self, label=f"選択: 0 / {MAX_MORPHS_PER_VOWEL}")
        sizer.Add(self.st_selection_count, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        btn_row = wx.BoxSizer(wx.HORIZONTAL)
        btn_row.AddStretchSpacer(1)
        self.btn_confirm = ThemeButton(self, id=wx.ID_OK, label="選択したモーフを登録")
        self.btn_confirm.Enable(False)
        self.btn_close = ThemeButton(self, id=wx.ID_CANCEL, label="閉じる")
        btn_row.Add(self.btn_confirm, 0, wx.RIGHT, 8)
        btn_row.Add(self.btn_close, 0)
        sizer.Add(btn_row, 0, wx.ALL | wx.EXPAND, 8)

        self.SetSizerAndFit(sizer)
        self._apply_theme()

        self.btn_browse.Bind(wx.EVT_BUTTON, self._on_browse)
        self.btn_load_vmd.Bind(wx.EVT_BUTTON, self._on_load_clicked)
        self.btn_cancel_load.Bind(wx.EVT_BUTTON, self._on_cancel_load)
        self.clb_candidates.Bind(wx.EVT_CHECKLISTBOX, self._on_candidate_toggled)
        self.btn_confirm.Bind(wx.EVT_BUTTON, self._on_confirm)
        self.btn_close.Bind(wx.EVT_BUTTON, self._on_cancel_dialog)

    def _apply_theme(self) -> None:
        ThemeManager.apply_current_theme(self)
        palette = ThemeManager.get_palette()
        self.st_q1_notice.SetForegroundColour(palette.muted_text)
        self.Refresh()

    @property
    def candidates(self) -> tuple[VmdMorphCandidate, ...]:
        return self._candidates

    def _on_browse(self, event) -> None:
        event.Skip()
        with wx.FileDialog(
            self,
            message="VMDファイルを選択",
            wildcard="VMD files (*.vmd)|*.vmd|All files (*.*)|*.*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.tc_vmd_path.SetValue(dlg.GetPath())

    def _parse_frame_input(self) -> int | None:
        raw = self.tc_target_frame.GetValue().strip()
        if not raw or not raw.isdigit():
            return None
        val = int(raw)
        if not (0 <= val <= VMD_FRAME_NO_MAX):
            return None
        return val

    def _on_load_clicked(self, event) -> None:
        event.Skip()
        path_text = self.tc_vmd_path.GetValue().strip()
        if not path_text:
            self.st_status.SetLabel("VMDファイルパスを入力してください。")
            return
        frame_no = self._parse_frame_input()
        if frame_no is None:
            self.st_status.SetLabel(f"フレーム番号は0〜{VMD_FRAME_NO_MAX}の整数で入力してください。")
            return
        self.start_import(Path(path_text), frame_no)

    def start_import(self, vmd_path: Path | str, target_frame: int = 0) -> VmdMorphImportWorker:
        if self._active_cancel_token is not None:
            self._active_cancel_token.request_cancel()
        self._job_id += 1
        self._request_revision += 1
        token = VmdImportCancelToken()
        self._active_cancel_token = token
        self.btn_load_vmd.Enable(False)
        self.btn_cancel_load.Enable(True)
        self.btn_confirm.Enable(False)
        self.st_status.SetLabel("VMDを読み込み中...")

        worker = VmdMorphImportWorker(
            job_id=self._job_id,
            request_revision=self._request_revision,
            vmd_path=Path(vmd_path),
            target_frame=target_frame,
            cancel_token=token,
            result_callback=self._on_worker_result,
            call_after=self._call_after,
        )
        self._active_worker = worker
        worker.start()
        return worker

    def _on_cancel_load(self, event=None) -> None:
        if event is not None:
            event.Skip()
        if self._active_cancel_token is not None:
            self._active_cancel_token.request_cancel()
        self.st_status.SetLabel("読み込みをキャンセルしています...")

    def _on_worker_result(self, worker_result: VmdMorphImportWorkerResult) -> None:
        if self._closed or not self:
            return
        if is_stale_import_result(
            worker_result,
            active_job_id=self._job_id,
            active_revision=self._request_revision,
        ):
            return

        self.btn_load_vmd.Enable(True)
        self.btn_cancel_load.Enable(False)
        self._active_worker = None

        if worker_result.status == "cancelled":
            self.st_status.SetLabel("VMD読み込みをキャンセルしました。")
            self._update_selection_state()
            return

        if not worker_result.succeeded or worker_result.result is None:
            fake_err = VmdMorphImportError(
                worker_result.error_code or "read_failed",
                worker_result.error_message or "読み込みに失敗しました。",
            )
            self.st_status.SetLabel(f"読み込みエラー: {format_extended_profile_error_ja(fake_err)}")
            self._update_selection_state()
            return

        result = worker_result.result
        self._candidates = result.candidates
        self.clb_candidates.Clear()
        if not result.has_candidates:
            self.st_status.SetLabel(
                f"指定フレーム({result.target_frame})にモーフキーが見つかりませんでした。"
            )
            self._update_selection_state()
            return

        labels = [f"{c.name}  (値: {c.weight:.4f})" for c in result.candidates]
        self.clb_candidates.SetItems(labels)
        note = ""
        if len(result.candidates) > MAX_MORPHS_PER_VOWEL:
            note = f"（候補が{len(result.candidates)}件あります。最大{MAX_MORPHS_PER_VOWEL}件を選択してください）"
        self.st_status.SetLabel(
            f"フレーム {result.target_frame}: {len(result.candidates)} 件のモーフ候補を取得しました。{note}"
        )
        self._update_selection_state()

    def get_selected_names(self) -> tuple[str, ...]:
        checked = self.clb_candidates.GetCheckedItems()
        return tuple(
            self._candidates[idx].name
            for idx in checked
            if 0 <= idx < len(self._candidates)
        )

    def _on_candidate_toggled(self, event) -> None:
        event.Skip()
        self._update_selection_state()

    def _update_selection_state(self) -> None:
        selected = self.get_selected_names()
        count = len(selected)
        if count > MAX_MORPHS_PER_VOWEL:
            self.st_selection_count.SetLabel(
                f"選択: {count} / {MAX_MORPHS_PER_VOWEL}（上限超過: {MAX_MORPHS_PER_VOWEL}件以下にしてください）"
            )
            self.btn_confirm.Enable(False)
        elif count == 0:
            self.st_selection_count.SetLabel(f"選択: 0 / {MAX_MORPHS_PER_VOWEL}")
            self.btn_confirm.Enable(False)
        else:
            self.st_selection_count.SetLabel(f"選択: {count} / {MAX_MORPHS_PER_VOWEL}")
            self.btn_confirm.Enable(True)

    def _on_confirm(self, event) -> None:
        selected_names = self.get_selected_names()
        try:
            self.selected_mappings = build_target_morph_mappings_from_selection(
                self._candidates,
                selected_names,
            )
        except VmdMorphImportError as error:
            self.st_status.SetLabel(format_extended_profile_error_ja(error))
            self.btn_confirm.Enable(False)
            return
        self._closed = True
        if self._active_cancel_token is not None:
            self._active_cancel_token.request_cancel()
        if self.IsModal():
            self.EndModal(wx.ID_OK)

    def _on_cancel_dialog(self, event) -> None:
        self._closed = True
        if self._active_cancel_token is not None:
            self._active_cancel_token.request_cancel()
        self.selected_mappings = None
        if self.IsModal():
            self.EndModal(wx.ID_CANCEL)

    def _on_close(self, event) -> None:
        self._closed = True
        if self._active_cancel_token is not None:
            self._active_cancel_token.request_cancel()
        event.Skip()


class ExtendedProfileEditorDialog(wx.Dialog):
    """Modal editor dialog for creating/updating ExtendedModelProfile."""

    def __init__(
        self,
        parent: wx.Window | None,
        *,
        title: str,
        draft: ExtendedProfileDraftModel,
        profile_id: str | None,
        preset_options: Sequence[tuple[str, str]],
        application_morph_upper_limit: float = 0.9,
        application_morph_upper_limit_source: str = "default",
        active_locked: bool = False,
        call_after: Callable[..., None] = wx.CallAfter,
    ) -> None:
        super().__init__(
            parent,
            title=title,
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.draft = draft
        self._profile_id = profile_id or str(uuid.uuid4())
        self._preset_options = tuple(preset_options)
        self._application_g = float(application_morph_upper_limit)
        self._application_g_source = application_morph_upper_limit_source
        self._active_locked = active_locked
        self._call_after = call_after
        self._current_vowel = SEMANTIC_VOWEL_ORDER[0]
        self._suppress_events = False
        self._closed = False
        self._model_job_id = 0
        self._model_request_revision = 0
        self._active_model_worker: ModelMorphImportWorker | None = None
        self._active_model_cancel_token: ModelImportCancelToken | None = None
        self._loaded_model_result: ModelMorphImportResult | None = None
        self._displayed_model_entries: tuple[ModelMorphEntry, ...] = ()
        self._model_loading = False
        self.result_profile: ExtendedModelProfile | None = None

        self._init_ui()
        self._sync_from_draft()

    def _init_ui(self) -> None:
        root = wx.BoxSizer(wx.VERTICAL)

        # Preview notice (always visible)
        self.st_preview_notice = wx.StaticText(self, label=PREVIEW_LOGICAL_VOWEL_NOTICE)
        self.st_preview_notice.Wrap(600)
        root.Add(self.st_preview_notice, 0, wx.ALL | wx.EXPAND, 8)

        # Basic section (name + preset)
        basic_grid = wx.FlexGridSizer(cols=2, vgap=6, hgap=8)
        basic_grid.AddGrowableCol(1, 1)

        basic_grid.Add(wx.StaticText(self, label="プロファイル名:"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.tc_display_name = wx.TextCtrl(self, value=self.draft.display_name)
        basic_grid.Add(self.tc_display_name, 1, wx.EXPAND)

        basic_grid.Add(wx.StaticText(self, label="既定プリセット:"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.choice_preset = wx.Choice(
            self,
            choices=[label for _, label in self._preset_options],
        )
        basic_grid.Add(self.choice_preset, 1, wx.EXPAND)

        root.Add(basic_grid, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        # Compact 2-row override controls (natural width, not stretched across window)
        override_grid = wx.FlexGridSizer(cols=4, vgap=6, hgap=8)

        self.cb_upper_override = wx.CheckBox(self, label="共通モーフ最大値(G)を上書き")
        self.sc_upper_limit = wx.SpinCtrlDouble(self, min=0.0, max=10.0, inc=0.05, size=(95, -1))
        self.sc_upper_limit.SetDigits(4)
        self.cb_override_vowel_mode = wx.CheckBox(self, label="長音モードを上書き")
        self.choice_override_vowel_mode = wx.Choice(self, choices=("hold", "decay"), size=(95, -1))
        self.choice_override_vowel_mode.SetSelection(0)
        override_grid.Add(self.cb_upper_override, 0, wx.ALIGN_CENTER_VERTICAL)
        override_grid.Add(self.sc_upper_limit, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 16)
        override_grid.Add(self.cb_override_vowel_mode, 0, wx.ALIGN_CENTER_VERTICAL)
        override_grid.Add(self.choice_override_vowel_mode, 0, wx.ALIGN_CENTER_VERTICAL)

        self.cb_override_hold = wx.CheckBox(self, label="開口保持フレームを上書き")
        self.sc_override_hold = wx.SpinCtrl(self, min=0, max=100, initial=0, size=(95, -1))
        self.cb_override_softness = wx.CheckBox(self, label="閉口スムースフレームを上書き")
        self.sc_override_softness = wx.SpinCtrl(self, min=0, max=100, initial=0, size=(95, -1))
        override_grid.Add(self.cb_override_hold, 0, wx.ALIGN_CENTER_VERTICAL)
        override_grid.Add(self.sc_override_hold, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 16)
        override_grid.Add(self.cb_override_softness, 0, wx.ALIGN_CENTER_VERTICAL)
        override_grid.Add(self.sc_override_softness, 0, wx.ALIGN_CENTER_VERTICAL)

        root.Add(override_grid, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        self.st_g_reference_info = wx.StaticText(self, label="")
        self.st_g_reference_info.Wrap(600)
        root.Add(self.st_g_reference_info, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        # Middle section: side-by-side 2-pane layout (Model morph assist | Logical 5 vowel rules)
        middle_row = wx.BoxSizer(wx.HORIZONTAL)

        # Left pane: PMX / PMD model morph import assist
        model_box = wx.StaticBoxSizer(wx.VERTICAL, self, label="モデルからモーフ読み込み（PMX / PMD）")
        model_btn_row = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_load_model = ThemeButton(self, label="モデル読み込み...")
        self.btn_cancel_model_load = ThemeButton(self, label="読込中止")
        self.btn_cancel_model_load.Enable(False)
        model_btn_row.Add(self.btn_load_model, 0, wx.RIGHT, 6)
        model_btn_row.Add(self.btn_cancel_model_load, 0)
        model_box.Add(model_btn_row, 0, wx.ALL | wx.EXPAND, 6)

        self.st_model_status = wx.StaticText(
            self,
            label="PMX / PMDモデルを読み込むと、モーフ候補から対象母音へ追加できます。",
        )
        self.st_model_status.Wrap(300)
        model_box.Add(self.st_model_status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 6)

        panel_filter_row = wx.BoxSizer(wx.HORIZONTAL)
        self.cb_panel_lip = wx.CheckBox(self, label="リップ")
        self.cb_panel_lip.SetValue(True)
        self.cb_panel_eyebrow = wx.CheckBox(self, label="眉")
        self.cb_panel_eye = wx.CheckBox(self, label="目")
        self.cb_panel_other = wx.CheckBox(self, label="その他")
        panel_filter_row.Add(self.cb_panel_lip, 0, wx.RIGHT, 8)
        panel_filter_row.Add(self.cb_panel_eyebrow, 0, wx.RIGHT, 8)
        panel_filter_row.Add(self.cb_panel_eye, 0, wx.RIGHT, 8)
        panel_filter_row.Add(self.cb_panel_other, 0)
        model_box.Add(panel_filter_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 6)

        self.clb_model_morphs = ThemedCheckListCtrl(self, choices=[], size=(300, 150))
        model_box.Add(self.clb_model_morphs, 1, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 6)

        model_append_row = wx.BoxSizer(wx.HORIZONTAL)
        self.st_model_selection_count = wx.StaticText(self, label="選択: 0 件")
        model_append_row.Add(self.st_model_selection_count, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        model_append_row.AddStretchSpacer(1)
        self.btn_append_model_morphs = ThemeButton(self, label="選択モーフを対象母音へ追加")
        self.btn_append_model_morphs.Enable(False)
        model_append_row.Add(self.btn_append_model_morphs, 0)
        model_box.Add(model_append_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 6)

        middle_row.Add(model_box, 1, wx.RIGHT | wx.EXPAND, 8)

        # Right pane: Logical vowel rules section
        vowel_box = wx.StaticBoxSizer(wx.VERTICAL, self, label="論理5母音ルール（最大8実モーフ/母音）")
        vowel_bar = wx.BoxSizer(wx.HORIZONTAL)
        vowel_bar.Add(wx.StaticText(self, label="対象母音:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.choice_vowel = wx.Choice(self, choices=list(SEMANTIC_VOWEL_ORDER))
        self.choice_vowel.SetSelection(0)
        vowel_bar.Add(self.choice_vowel, 0, wx.RIGHT, 10)
        self.cb_vowel_enabled = wx.CheckBox(self, label="この母音を有効にする")
        vowel_bar.Add(self.cb_vowel_enabled, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        self.cb_vowel_limit = wx.CheckBox(self, label="母音別上限(Cv):")
        vowel_bar.Add(self.cb_vowel_limit, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.sc_vowel_limit = wx.SpinCtrlDouble(self, min=0.0, max=10.0, inc=0.05)
        self.sc_vowel_limit.SetDigits(4)
        vowel_bar.Add(self.sc_vowel_limit, 0)
        vowel_box.Add(vowel_bar, 0, wx.ALL | wx.EXPAND, 6)

        self.st_target_count = wx.StaticText(self, label=f"構成実モーフ: 0 / {MAX_MORPHS_PER_VOWEL}")
        vowel_box.Add(self.st_target_count, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)

        self.lb_targets = wx.ListBox(self, size=(420, 120))
        vowel_box.Add(self.lb_targets, 1, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 6)

        add_input_row = wx.BoxSizer(wx.HORIZONTAL)
        add_input_row.Add(wx.StaticText(self, label="モーフ名:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.tc_target_name = wx.TextCtrl(self, value="", size=(140, -1))
        add_input_row.Add(self.tc_target_name, 1, wx.RIGHT, 6)
        add_input_row.Add(wx.StaticText(self, label="係数(0〜1):"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.sc_target_weight = wx.SpinCtrlDouble(self, value="1.0", min=0.0, max=1.0, inc=0.05)
        self.sc_target_weight.SetDigits(4)
        add_input_row.Add(self.sc_target_weight, 0)
        vowel_box.Add(add_input_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 6)

        add_btn_row = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_add_target = ThemeButton(self, label="追加")
        self.btn_update_target = ThemeButton(self, label="選択更新")
        self.btn_remove_target = ThemeButton(self, label="選択削除")
        self.btn_import_vmd = ThemeButton(self, label="VMDから読み込み...")
        add_btn_row.Add(self.btn_add_target, 0, wx.RIGHT, 4)
        add_btn_row.Add(self.btn_update_target, 0, wx.RIGHT, 4)
        add_btn_row.Add(self.btn_remove_target, 0, wx.RIGHT, 4)
        add_btn_row.AddStretchSpacer(1)
        add_btn_row.Add(self.btn_import_vmd, 0)
        vowel_box.Add(add_btn_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 6)

        middle_row.Add(vowel_box, 1, wx.EXPAND)
        root.Add(middle_row, 1, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        # Target morph safety limits section
        limit_box = wx.StaticBoxSizer(wx.VERTICAL, self, label="実モーフ別安全上限 (Cm)")
        self.lb_target_limits = wx.ListBox(self, size=(560, 80))
        limit_box.Add(self.lb_target_limits, 1, wx.ALL | wx.EXPAND, 6)

        limit_row = wx.BoxSizer(wx.HORIZONTAL)
        limit_row.Add(wx.StaticText(self, label="実モーフ名:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.choice_limit_morph_name = wx.Choice(self, choices=[], size=(180, -1))
        limit_row.Add(self.choice_limit_morph_name, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        limit_row.Add(wx.StaticText(self, label="安全上限:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.sc_limit_value = wx.SpinCtrlDouble(self, value="0.90", min=0.0, max=10.0, inc=0.05, size=(95, -1))
        self.sc_limit_value.SetDigits(4)
        limit_row.Add(self.sc_limit_value, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        self.btn_set_limit = ThemeButton(self, label="設定/更新")
        self.btn_remove_limit = ThemeButton(self, label="選択削除")
        limit_row.Add(self.btn_set_limit, 0, wx.RIGHT, 4)
        limit_row.Add(self.btn_remove_limit, 0)
        limit_box.Add(limit_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 6)

        self.st_orphan_warning = wx.StaticText(self, label="")
        self.st_orphan_warning.Wrap(580)
        limit_box.Add(self.st_orphan_warning, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 6)

        root.Add(limit_box, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        self.st_error = wx.StaticText(self, label="")
        self.st_error.Wrap(600)
        root.Add(self.st_error, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        btn_row = wx.BoxSizer(wx.HORIZONTAL)
        btn_row.AddStretchSpacer(1)
        self.btn_ok = ThemeButton(self, id=wx.ID_OK, label="確定")
        self.btn_cancel = ThemeButton(self, id=wx.ID_CANCEL, label="キャンセル")
        btn_row.Add(self.btn_ok, 0, wx.RIGHT, 8)
        btn_row.Add(self.btn_cancel, 0)
        root.Add(btn_row, 0, wx.ALL | wx.EXPAND, 8)

        self.SetSizerAndFit(root)
        self._apply_theme()

        # Bindings
        self.tc_display_name.Bind(wx.EVT_TEXT, self._on_display_name_changed)
        self.choice_preset.Bind(wx.EVT_CHOICE, self._on_preset_changed)
        self.cb_upper_override.Bind(wx.EVT_CHECKBOX, self._on_upper_override_changed)
        self.sc_upper_limit.Bind(wx.EVT_SPINCTRLDOUBLE, self._on_upper_limit_changed)
        self.cb_override_hold.Bind(wx.EVT_CHECKBOX, self._on_generation_override_changed)
        self.sc_override_hold.Bind(wx.EVT_SPINCTRL, self._on_generation_override_changed)
        self.cb_override_softness.Bind(wx.EVT_CHECKBOX, self._on_generation_override_changed)
        self.sc_override_softness.Bind(wx.EVT_SPINCTRL, self._on_generation_override_changed)
        self.cb_override_vowel_mode.Bind(wx.EVT_CHECKBOX, self._on_generation_override_changed)
        self.choice_override_vowel_mode.Bind(wx.EVT_CHOICE, self._on_generation_override_changed)
        self.choice_vowel.Bind(wx.EVT_CHOICE, self._on_vowel_selected)
        self.cb_vowel_enabled.Bind(wx.EVT_CHECKBOX, self._on_vowel_enabled_changed)
        self.cb_vowel_limit.Bind(wx.EVT_CHECKBOX, self._on_vowel_limit_toggled)
        self.sc_vowel_limit.Bind(wx.EVT_SPINCTRLDOUBLE, self._on_vowel_limit_changed)
        self.lb_targets.Bind(wx.EVT_LISTBOX, self._on_target_selected)
        self.btn_add_target.Bind(wx.EVT_BUTTON, self._on_add_target)
        self.btn_update_target.Bind(wx.EVT_BUTTON, self._on_update_target)
        self.btn_remove_target.Bind(wx.EVT_BUTTON, self._on_remove_target)
        self.btn_import_vmd.Bind(wx.EVT_BUTTON, self._on_import_vmd)
        self.btn_load_model.Bind(wx.EVT_BUTTON, self._on_browse_model)
        self.btn_cancel_model_load.Bind(wx.EVT_BUTTON, self._on_cancel_model_load)
        for panel_cb in (
            self.cb_panel_lip,
            self.cb_panel_eyebrow,
            self.cb_panel_eye,
            self.cb_panel_other,
        ):
            panel_cb.Bind(wx.EVT_CHECKBOX, self._on_model_panel_filter_changed)
        self.clb_model_morphs.Bind(wx.EVT_CHECKLISTBOX, self._on_model_morph_toggled)
        self.btn_append_model_morphs.Bind(wx.EVT_BUTTON, self._on_append_model_morphs)
        self.lb_target_limits.Bind(wx.EVT_LISTBOX, self._on_target_limit_selected)
        self.btn_set_limit.Bind(wx.EVT_BUTTON, self._on_set_limit)
        self.btn_remove_limit.Bind(wx.EVT_BUTTON, self._on_remove_limit)
        self.btn_ok.Bind(wx.EVT_BUTTON, self._on_confirm)
        self.btn_cancel.Bind(wx.EVT_BUTTON, self._on_cancel_dialog)
        self.Bind(wx.EVT_CLOSE, self._on_close)

    def _apply_theme(self) -> None:
        ThemeManager.apply_current_theme(self)
        palette = ThemeManager.get_palette()
        self.st_preview_notice.SetForegroundColour(palette.muted_text)
        self.st_g_reference_info.SetForegroundColour(palette.muted_text)
        self.st_model_status.SetForegroundColour(palette.muted_text)
        self.st_orphan_warning.SetForegroundColour(palette.attention_text)
        self.st_error.SetForegroundColour(palette.attention_text)
        self.Refresh()

    def _sync_from_draft(self) -> None:
        self._suppress_events = True
        try:
            self.tc_display_name.SetValue(self.draft.display_name)
            preset_ids = [pid for pid, _ in self._preset_options]
            if self.draft.default_preset_id in preset_ids:
                self.choice_preset.SetSelection(preset_ids.index(self.draft.default_preset_id))
            elif preset_ids:
                self.choice_preset.SetSelection(0)
                self.draft.default_preset_id = preset_ids[0]

            has_upper = self.draft.morph_upper_limit is not None
            self.cb_upper_override.SetValue(has_upper)
            self.sc_upper_limit.SetValue(
                float(self.draft.morph_upper_limit) if has_upper else self._application_g
            )
            overrides = self.draft.generation_overrides
            self.cb_override_hold.SetValue(overrides.closing_hold_frames is not None)
            self.sc_override_hold.SetValue(
                int(overrides.closing_hold_frames)
                if overrides.closing_hold_frames is not None
                else 0
            )
            self.cb_override_softness.SetValue(overrides.closing_softness_frames is not None)
            self.sc_override_softness.SetValue(
                int(overrides.closing_softness_frames)
                if overrides.closing_softness_frames is not None
                else 0
            )
            self.cb_override_vowel_mode.SetValue(overrides.long_vowel_mode is not None)
            self.choice_override_vowel_mode.SetSelection(
                1 if overrides.long_vowel_mode == "decay" else 0
            )
            self._update_g_reference_label()
            self._refresh_vowel_section()
            self._refresh_target_limits_section()
            self._update_enabled_states()
        finally:
            self._suppress_events = False

    def _update_g_reference_label(self) -> None:
        source_label = format_application_g_source_label(self._application_g_source)
        if self.draft.morph_upper_limit is None:
            self.st_g_reference_info.SetLabel(
                f"適用される全体上限 G: アプリ基準値 {self._application_g:.2f}（由来: {source_label}）。"
                f"{APPLICATION_G_LOCK_GUIDANCE}"
            )
        else:
            self.st_g_reference_info.SetLabel(
                f"適用される全体上限 G: プロファイル指定値 {self.draft.morph_upper_limit:.2f}"
                f"（参考: アプリ基準値 {self._application_g:.2f} / {source_label}）"
            )

    def _refresh_vowel_section(self) -> None:
        vowel = self._current_vowel
        enabled = self.draft.vowel_enabled[vowel]
        limit = self.draft.vowel_upper_limits[vowel]
        targets = self.draft.vowel_targets[vowel]

        self.cb_vowel_enabled.SetValue(enabled)
        self.cb_vowel_limit.SetValue(limit is not None)
        self.sc_vowel_limit.SetValue(float(limit) if limit is not None else self._application_g)
        self.st_target_count.SetLabel(f"構成実モーフ: {len(targets)} / {MAX_MORPHS_PER_VOWEL}")
        self.lb_targets.SetItems([f"{name}  (係数: {weight:.4f})" for name, weight in targets])

    def _refresh_target_limits_section(self) -> None:
        items = [
            f"{name}: 上限 {limit:.4f}"
            for name, limit in sorted(self.draft.target_morph_limits.items())
        ]
        self.lb_target_limits.SetItems(items)

        previous_selection = self.choice_limit_morph_name.GetStringSelection()
        owned = list(self.draft.owned_target_morphs())
        self.choice_limit_morph_name.SetItems(owned)
        if previous_selection and previous_selection in owned:
            self.choice_limit_morph_name.SetSelection(owned.index(previous_selection))
        elif owned:
            self.choice_limit_morph_name.SetSelection(0)
        else:
            self.choice_limit_morph_name.SetSelection(wx.NOT_FOUND)

        orphaned = self.draft.orphaned_target_limits()
        if orphaned:
            self.st_orphan_warning.SetLabel(
                f"{ORPHANED_TARGET_LIMIT_WARNING}{', '.join(orphaned)}"
            )
        else:
            self.st_orphan_warning.SetLabel("")

    def _update_enabled_states(self) -> None:
        editable = not self._active_locked
        vowel_enabled = editable and self.draft.vowel_enabled[self._current_vowel]
        self.choice_preset.Enable(editable)
        self.cb_upper_override.Enable(editable)
        self.sc_upper_limit.Enable(editable and self.cb_upper_override.GetValue())
        self.cb_override_hold.Enable(editable)
        self.sc_override_hold.Enable(editable and self.cb_override_hold.GetValue())
        self.cb_override_softness.Enable(editable)
        self.sc_override_softness.Enable(editable and self.cb_override_softness.GetValue())
        self.cb_override_vowel_mode.Enable(editable)
        self.choice_override_vowel_mode.Enable(
            editable and self.cb_override_vowel_mode.GetValue()
        )
        self.cb_vowel_enabled.Enable(editable)
        self.cb_vowel_limit.Enable(vowel_enabled)
        self.sc_vowel_limit.Enable(vowel_enabled and self.cb_vowel_limit.GetValue())
        self.tc_target_name.Enable(vowel_enabled)
        self.sc_target_weight.Enable(vowel_enabled)
        self.btn_add_target.Enable(
            vowel_enabled and len(self.draft.vowel_targets[self._current_vowel]) < MAX_MORPHS_PER_VOWEL
        )
        self.btn_update_target.Enable(
            vowel_enabled and bool(self.draft.vowel_targets[self._current_vowel])
        )
        self.btn_remove_target.Enable(vowel_enabled and bool(self.draft.vowel_targets[self._current_vowel]))
        self.btn_import_vmd.Enable(editable)
        self.btn_load_model.Enable(editable and not self._model_loading)
        self.btn_cancel_model_load.Enable(self._model_loading)
        model_controls_enabled = editable and not self._model_loading
        for panel_cb in (
            self.cb_panel_lip,
            self.cb_panel_eyebrow,
            self.cb_panel_eye,
            self.cb_panel_other,
        ):
            panel_cb.Enable(model_controls_enabled)
        self.clb_model_morphs.Enable(model_controls_enabled)
        checked_model_count = len(self.get_selected_model_morph_names())
        self.st_model_selection_count.SetLabel(f"選択: {checked_model_count} 件")
        self.btn_append_model_morphs.Enable(
            editable and (not self._model_loading) and (checked_model_count > 0)
        )
        has_owned = bool(self.draft.owned_target_morphs())
        self.choice_limit_morph_name.Enable(editable and has_owned)
        self.sc_limit_value.Enable(editable and has_owned)
        self.btn_set_limit.Enable(editable and has_owned)
        self.btn_remove_limit.Enable(editable and bool(self.draft.target_morph_limits))

        has_orphaned = bool(self.draft.orphaned_target_limits())
        self.btn_ok.Enable(bool(self.draft.display_name.strip()) and not has_orphaned)

    def _on_display_name_changed(self, event) -> None:
        event.Skip()
        if self._suppress_events:
            return
        self.draft.display_name = self.tc_display_name.GetValue()
        self._update_enabled_states()

    def _on_preset_changed(self, event) -> None:
        event.Skip()
        if self._suppress_events:
            return
        idx = self.choice_preset.GetSelection()
        if 0 <= idx < len(self._preset_options):
            self.draft.default_preset_id = self._preset_options[idx][0]

    def _on_upper_override_changed(self, event) -> None:
        event.Skip()
        if self._suppress_events:
            return
        if self.cb_upper_override.GetValue():
            self.draft.morph_upper_limit = float(self.sc_upper_limit.GetValue())
        else:
            self.draft.morph_upper_limit = None
        self._update_g_reference_label()
        self._update_enabled_states()

    def _on_upper_limit_changed(self, event) -> None:
        event.Skip()
        if self._suppress_events:
            return
        if self.cb_upper_override.GetValue():
            self.draft.morph_upper_limit = float(self.sc_upper_limit.GetValue())
            self._update_g_reference_label()

    def _on_generation_override_changed(self, event) -> None:
        event.Skip()
        if self._suppress_events:
            return
        self.draft.generation_overrides = ProfileGenerationOverrides(
            closing_hold_frames=(
                int(self.sc_override_hold.GetValue())
                if self.cb_override_hold.GetValue()
                else None
            ),
            closing_softness_frames=(
                int(self.sc_override_softness.GetValue())
                if self.cb_override_softness.GetValue()
                else None
            ),
            long_vowel_mode=(
                ("decay" if self.choice_override_vowel_mode.GetSelection() == 1 else "hold")
                if self.cb_override_vowel_mode.GetValue()
                else None
            ),
        )
        self._update_enabled_states()

    def _on_target_selected(self, event) -> None:
        event.Skip()
        idx = self.lb_targets.GetSelection()
        targets = self.draft.vowel_targets[self._current_vowel]
        if 0 <= idx < len(targets):
            name, weight = targets[idx]
            self.tc_target_name.SetValue(name)
            self.sc_target_weight.SetValue(float(weight))

    def _on_update_target(self, event) -> None:
        event.Skip()
        idx = self.lb_targets.GetSelection()
        if idx == wx.NOT_FOUND:
            return
        name = self.tc_target_name.GetValue()
        weight = float(self.sc_target_weight.GetValue())
        try:
            self.draft.update_target(self._current_vowel, idx, name, weight)
        except (ExtendedProfileContractError, ProfileContractError) as error:
            self.st_error.SetLabel(format_extended_profile_error_ja(error))
            return
        self.st_error.SetLabel("")
        self._refresh_vowel_section()
        self._refresh_target_limits_section()
        self._update_enabled_states()

    def _on_vowel_selected(self, event) -> None:
        event.Skip()
        idx = self.choice_vowel.GetSelection()
        if 0 <= idx < len(SEMANTIC_VOWEL_ORDER):
            self._current_vowel = SEMANTIC_VOWEL_ORDER[idx]
            self._suppress_events = True
            try:
                self._refresh_vowel_section()
                self._update_enabled_states()
            finally:
                self._suppress_events = False

    def _on_vowel_enabled_changed(self, event) -> None:
        event.Skip()
        if self._suppress_events:
            return
        self.draft.set_vowel_enabled(self._current_vowel, self.cb_vowel_enabled.GetValue())
        self._refresh_vowel_section()
        self._refresh_target_limits_section()
        self._update_enabled_states()

    def _on_vowel_limit_toggled(self, event) -> None:
        event.Skip()
        if self._suppress_events:
            return
        if self.cb_vowel_limit.GetValue():
            self.draft.set_vowel_upper_limit(self._current_vowel, float(self.sc_vowel_limit.GetValue()))
        else:
            self.draft.set_vowel_upper_limit(self._current_vowel, None)
        self._update_enabled_states()

    def _on_vowel_limit_changed(self, event) -> None:
        event.Skip()
        if self._suppress_events:
            return
        if self.cb_vowel_limit.GetValue():
            self.draft.set_vowel_upper_limit(self._current_vowel, float(self.sc_vowel_limit.GetValue()))

    def _on_add_target(self, event) -> None:
        event.Skip()
        name = self.tc_target_name.GetValue()
        weight = float(self.sc_target_weight.GetValue())
        try:
            self.draft.add_target(self._current_vowel, name, weight)
        except (ExtendedProfileContractError, ProfileContractError) as error:
            self.st_error.SetLabel(format_extended_profile_error_ja(error))
            return
        self.st_error.SetLabel("")
        self.tc_target_name.SetValue("")
        self._refresh_vowel_section()
        self._refresh_target_limits_section()
        self._update_enabled_states()

    def _on_remove_target(self, event) -> None:
        event.Skip()
        idx = self.lb_targets.GetSelection()
        if idx == wx.NOT_FOUND:
            return
        self.draft.remove_target(self._current_vowel, idx)
        self.st_error.SetLabel("")
        self._refresh_vowel_section()
        self._refresh_target_limits_section()
        self._update_enabled_states()

    def _on_import_vmd(self, event) -> None:
        event.Skip()
        dlg = VmdMorphImportDialog(
            self,
            target_vowel=self._current_vowel,
            call_after=self._call_after,
        )
        try:
            if dlg.ShowModal() == wx.ID_OK and dlg.selected_mappings:
                self.draft.vowel_enabled[self._current_vowel] = True
                self.draft.vowel_targets[self._current_vowel] = [
                    (m.name, m.weight) for m in dlg.selected_mappings
                ]
                self.st_error.SetLabel("")
                self._refresh_vowel_section()
                self._refresh_target_limits_section()
                self._update_enabled_states()
        finally:
            dlg.Destroy()

    def _on_target_limit_selected(self, event) -> None:
        event.Skip()
        idx = self.lb_target_limits.GetSelection()
        keys = sorted(self.draft.target_morph_limits.keys())
        if 0 <= idx < len(keys):
            selected_name = keys[idx]
            limit_val = self.draft.target_morph_limits[selected_name]
            self.sc_limit_value.SetValue(float(limit_val))
            choice_idx = self.choice_limit_morph_name.FindString(selected_name)
            if choice_idx != wx.NOT_FOUND:
                self.choice_limit_morph_name.SetSelection(choice_idx)

    def _on_set_limit(self, event) -> None:
        event.Skip()
        name = self.choice_limit_morph_name.GetStringSelection()
        if not name:
            return
        limit = float(self.sc_limit_value.GetValue())
        try:
            self.draft.set_target_morph_limit(name, limit)
        except (ExtendedProfileContractError, ProfileContractError) as error:
            self.st_error.SetLabel(format_extended_profile_error_ja(error))
            return
        self.st_error.SetLabel("")
        self._refresh_target_limits_section()
        self._update_enabled_states()

    def _on_remove_limit(self, event) -> None:
        event.Skip()
        idx = self.lb_target_limits.GetSelection()
        if idx == wx.NOT_FOUND:
            return
        keys = sorted(self.draft.target_morph_limits.keys())
        if 0 <= idx < len(keys):
            self.draft.remove_target_morph_limit(keys[idx])
        self.st_error.SetLabel("")
        self._refresh_target_limits_section()
        self._update_enabled_states()

    def _selected_model_panels(self) -> tuple[int, ...]:
        panels: list[int] = []
        if self.cb_panel_lip.GetValue():
            panels.append(MODEL_MORPH_PANEL_LIP)
        if self.cb_panel_eyebrow.GetValue():
            panels.append(MODEL_MORPH_PANEL_EYEBROW)
        if self.cb_panel_eye.GetValue():
            panels.append(MODEL_MORPH_PANEL_EYE)
        if self.cb_panel_other.GetValue():
            panels.append(MODEL_MORPH_PANEL_OTHER)
        return tuple(panels)

    def _refresh_model_morph_list(self) -> None:
        if self._loaded_model_result is None:
            self._displayed_model_entries = ()
            self.clb_model_morphs.SetItems([])
            self._update_enabled_states()
            return

        selected_panels = self._selected_model_panels()
        entries = self._loaded_model_result.filter_by_panels(selected_panels)
        self._displayed_model_entries = entries
        show_panel_prefix = len(selected_panels) > 1 or selected_panels != (MODEL_MORPH_PANEL_LIP,)
        if show_panel_prefix:
            labels = [
                f"[{MODEL_MORPH_PANEL_LABELS_JA.get(entry.panel, '?')}] {entry.name}"
                for entry in entries
            ]
        else:
            labels = [entry.name for entry in entries]
        self.clb_model_morphs.SetItems(labels)
        self._update_enabled_states()

    def get_selected_model_morph_names(self) -> tuple[str, ...]:
        checked = self.clb_model_morphs.GetCheckedItems()
        return tuple(
            self._displayed_model_entries[idx].name
            for idx in checked
            if 0 <= idx < len(self._displayed_model_entries)
        )

    def _cancel_active_model_import(self) -> None:
        if self._active_model_cancel_token is not None:
            self._active_model_cancel_token.request_cancel()

    def start_model_import(self, model_path: Path | str) -> ModelMorphImportWorker:
        self._cancel_active_model_import()
        self._model_job_id += 1
        self._model_request_revision += 1
        token = ModelImportCancelToken()
        self._active_model_cancel_token = token
        self._model_loading = True
        self.st_model_status.SetLabel("モデルを読み込み中...")
        self._update_enabled_states()

        worker = ModelMorphImportWorker(
            job_id=self._model_job_id,
            request_revision=self._model_request_revision,
            model_path=Path(model_path),
            result_callback=self._on_model_worker_result,
            cancel_token=token,
            call_after=self._call_after,
        )
        self._active_model_worker = worker
        worker.start()
        return worker

    def _on_browse_model(self, event) -> None:
        event.Skip()
        with wx.FileDialog(
            self,
            message="PMX / PMDモデルファイルを選択",
            wildcard="MMD Model files (*.pmx;*.pmd)|*.pmx;*.pmd|PMX files (*.pmx)|*.pmx|PMD files (*.pmd)|*.pmd|All files (*.*)|*.*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.start_model_import(Path(dlg.GetPath()))

    def _on_cancel_model_load(self, event=None) -> None:
        if event is not None:
            event.Skip()
        self._cancel_active_model_import()
        self.st_model_status.SetLabel("モデル読み込みを中止しています...")

    def _on_model_worker_result(self, worker_result: ModelMorphImportWorkerResult) -> None:
        if self._closed or not self:
            return
        if is_stale_model_import_result(
            worker_result,
            active_job_id=self._model_job_id,
            active_revision=self._model_request_revision,
        ):
            return

        self._model_loading = False
        self._active_model_worker = None

        if worker_result.status == "cancelled":
            self.st_model_status.SetLabel("モデル読み込みを中止しました。")
            self._update_enabled_states()
            return

        if not worker_result.succeeded or worker_result.result is None:
            fake_err = ModelMorphImportError(
                worker_result.error_code or "read_failed",
                worker_result.error_message or "読み込みに失敗しました。",
            )
            self.st_model_status.SetLabel(f"読み込みエラー: {format_model_import_error_ja(fake_err)}")
            self._update_enabled_states()
            return

        result = worker_result.result
        self._loaded_model_result = result

        # Auto-fill profile name ONLY when display name is currently blank
        if not self.tc_display_name.GetValue().strip() and result.suggested_profile_name:
            self._suppress_events = True
            try:
                self.tc_display_name.SetValue(result.suggested_profile_name)
                self.draft.display_name = result.suggested_profile_name
            finally:
                self._suppress_events = False

        self._refresh_model_morph_list()

        display_model_name = result.suggested_profile_name or result.model_path.name
        lip_count = len(result.filter_by_panels((MODEL_MORPH_PANEL_LIP,)))
        total_valid = len(result.morphs)
        excluded_count = result.excluded.contract_excluded_total
        status_parts = [
            f"{display_model_name} ({result.model_format.upper()} {result.format_version}): "
            f"リップ {lip_count}件 / 有効計 {total_valid}件"
        ]
        if excluded_count > 0:
            status_parts.append(f"VMD契約外・重複 {excluded_count}件除外")
        self.st_model_status.SetLabel("（".join(status_parts) + ("）" if len(status_parts) > 1 else ""))
        self._update_enabled_states()

    def _on_model_panel_filter_changed(self, event) -> None:
        event.Skip()
        self._refresh_model_morph_list()

    def _on_model_morph_toggled(self, event) -> None:
        event.Skip()
        self._update_enabled_states()

    def _on_append_model_morphs(self, event) -> None:
        event.Skip()
        selected_names = self.get_selected_model_morph_names()
        if not selected_names:
            return
        try:
            summary = self.draft.append_model_targets(
                self._current_vowel,
                selected_names,
                default_weight=1.0,
            )
        except (ExtendedProfileContractError, ProfileContractError) as error:
            self.st_error.SetLabel(format_extended_profile_error_ja(error))
            return

        for idx in list(self.clb_model_morphs.GetCheckedItems()):
            self.clb_model_morphs.Check(idx, False)

        self.st_error.SetLabel("")
        notes: list[str] = []
        if summary.added_names:
            notes.append(f"母音「{self._current_vowel}」へ {len(summary.added_names)}件追加")
        if summary.skipped_duplicates:
            notes.append(f"重複 {len(summary.skipped_duplicates)}件スキップ")
        if summary.skipped_limit:
            notes.append(f"上限({MAX_MORPHS_PER_VOWEL}件)超過 {len(summary.skipped_limit)}件未追加")
        if notes:
            self.st_model_status.SetLabel(" / ".join(notes))

        self._refresh_vowel_section()
        self._refresh_target_limits_section()
        self._update_enabled_states()

    def try_confirm(self) -> ExtendedModelProfile | None:
        self.draft.display_name = self.tc_display_name.GetValue()
        try:
            profile = self.draft.build_profile(self._profile_id)
        except (ExtendedProfileContractError, ProfileContractError) as error:
            self.st_error.SetLabel(format_extended_profile_error_ja(error))
            return None
        self.st_error.SetLabel("")
        self.result_profile = profile
        return profile

    def _on_confirm(self, event) -> None:
        profile = self.try_confirm()
        if profile is None:
            return
        self._closed = True
        self._cancel_active_model_import()
        if self.IsModal():
            self.EndModal(wx.ID_OK)

    def _on_cancel_dialog(self, event) -> None:
        self._closed = True
        self._cancel_active_model_import()
        if self.IsModal():
            self.EndModal(wx.ID_CANCEL)

    def _on_close(self, event) -> None:
        self._closed = True
        self._cancel_active_model_import()
        event.Skip()


__all__ = [
    "APPLICATION_G_LOCK_GUIDANCE",
    "ExtendedProfileDraftModel",
    "ExtendedProfileEditorDialog",
    "ModelTargetAppendSummary",
    "ORPHANED_TARGET_LIMIT_WARNING",
    "PREVIEW_LOGICAL_VOWEL_NOTICE",
    "VMD_IMPORT_Q1_NOTICE",
    "VmdMorphImportDialog",
    "format_application_g_source_label",
    "format_extended_profile_error_ja",
    "format_model_import_error_ja",
]
