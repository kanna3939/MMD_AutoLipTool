from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
import math
import struct
from typing import Any

from .canonical_morph_value import CanonicalMorphValue, POLICY_ID, QUANTUM
from .extended_model_profiles import (
    EXTENDED_CURVE_POLICY_ID,
    EXTENDED_NUMERIC_POLICY_ID,
    EXTENDED_PROFILE_KIND,
    PROFILE_SNAPSHOT_DIGEST_SCHEMA,
    ExtendedProfileSnapshot,
    validate_target_morph_name,
)
from .morph_name_sets import SEMANTIC_VOWEL_ORDER
from .target_morph_projection import (
    TARGET_PROJECTION_SCHEMA_ID,
    GlobalSilenceCoreRange,
    LogicalCurvePoint,
    LogicalCurveSetInput,
    TargetMorphProjection,
    TargetMorphWirePoint,
)
from src.vmd_writer.writer import MAX_MORPH_FRAMES


MAX_WIRE_ERROR_BOUND = Fraction(101, 1_000_000)


@dataclass(frozen=True, slots=True)
class TargetMorphValidationIssue:
    code: str
    message: str
    target_morph_name: str | None = None
    frame_no: int | None = None


@dataclass(frozen=True, slots=True)
class TargetMorphValidationResult:
    valid: bool
    issues: tuple[TargetMorphValidationIssue, ...]
    max_integer_frame_error: Fraction | None
    max_continuous_excess_over_k: Fraction | None
    checked_morph_count: int
    checked_wire_point_count: int


class TargetMorphValidationError(ValueError):
    """Raised by assert_valid_target_morph_projection when independent validation fails."""

    def __init__(
        self,
        issues: Sequence[TargetMorphValidationIssue],
        message: str | None = None,
    ) -> None:
        issue_tuple = tuple(issues)
        if message is None:
            if issue_tuple:
                first = issue_tuple[0]
                message = f"target morph projection validation failed ({first.code}): {first.message}"
            else:
                message = "target morph projection validation failed"
        super().__init__(message)
        self.issues = issue_tuple


def _canon_zero(value: float) -> float:
    return 0.0 if value == 0.0 else float(value)


def _canon_hex(value: float) -> str:
    return _canon_zero(value).hex()


def _recompute_profile_snapshot_digest(snapshot: ExtendedProfileSnapshot) -> str:
    vowel_rules_payload: list[dict[str, Any]] = []
    for vowel in SEMANTIC_VOWEL_ORDER:
        rule = snapshot.vowel_rules[vowel]
        sorted_targets = sorted(
            rule.targets,
            key=lambda target: validate_target_morph_name(target.name, "target.name"),
        )
        vowel_rules_payload.append(
            {
                "vowel": vowel,
                "enabled": rule.enabled,
                "upper_hex": (
                    None if rule.upper_limit is None else _canon_hex(rule.upper_limit)
                ),
                "targets": [
                    {
                        "name": target.name,
                        "weight_hex": _canon_hex(target.weight),
                    }
                    for target in sorted_targets
                ],
            }
        )
    sorted_target_limits = sorted(
        snapshot.profile_target_morph_limits.items(),
        key=lambda item: validate_target_morph_name(item[0], "target_morph_limits key"),
    )
    payload: dict[str, Any] = {
        "digest_schema": snapshot.digest_schema,
        "profile_id": snapshot.profile_id,
        "profile_display_name": snapshot.profile_display_name,
        "profile_kind": snapshot.profile_kind,
        "profile_schema": snapshot.profile_schema,
        "profile_upper_hex": (
            None
            if snapshot.profile_upper_limit is None
            else _canon_hex(snapshot.profile_upper_limit)
        ),
        "resolved_g_hex": _canon_hex(snapshot.resolved_g),
        "default_preset_id": snapshot.default_preset_id,
        "baseline_preset_id": snapshot.baseline_preset_id,
        "generation_overrides": {
            "closing_hold_frames": snapshot.generation_overrides.closing_hold_frames,
            "closing_softness_frames": snapshot.generation_overrides.closing_softness_frames,
            "long_vowel_mode": snapshot.generation_overrides.long_vowel_mode,
        },
        "generation_settings": {
            "closing_hold_frames": snapshot.generation_settings.closing_hold_frames,
            "closing_softness_frames": snapshot.generation_settings.closing_softness_frames,
            "long_vowel_mode": snapshot.generation_settings.long_vowel_mode,
        },
        "numeric_policy_id": snapshot.numeric_policy_id,
        "curve_policy_id": snapshot.curve_policy_id,
        "vowel_rules": vowel_rules_payload,
        "target_limits": [
            {"name": name, "upper_hex": _canon_hex(limit)}
            for name, limit in sorted_target_limits
        ],
    }
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _recompute_projection_digest(projection: TargetMorphProjection) -> str:
    payload: dict[str, Any] = {
        "schema_id": projection.schema_id,
        "numeric_policy_id": projection.numeric_policy_id,
        "curve_policy_id": projection.curve_policy_id,
        "logical_identity_digest": projection.logical_identity_digest,
        "profile_snapshot_digest": projection.profile_snapshot_digest,
        "domain_end_frame": projection.domain_end_frame,
        "global_silence_core_ranges": [
            [item.start_frame, item.end_frame]
            for item in projection.global_silence_core_ranges
        ],
        "terminal_frame": projection.terminal_frame,
        "owned_target_morphs": list(projection.owned_target_morphs),
        "wire_points": [
            [pt.target_morph_name, pt.frame_no, pt.binary32_hex]
            for pt in projection.wire_points
        ],
    }
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class _IndependentPiecewiseLinear:
    """Independent exact rational piecewise-linear evaluator over Fraction timestamps."""

    __slots__ = ("_times", "_values")

    def __init__(self, times: Sequence[Fraction], values: Sequence[Fraction]) -> None:
        self._times = tuple(times)
        self._values = tuple(values)

    @property
    def times(self) -> tuple[Fraction, ...]:
        return self._times

    @property
    def values(self) -> tuple[Fraction, ...]:
        return self._values

    def eval_at(self, t: Fraction) -> Fraction:
        times = self._times
        if not times:
            return Fraction(0)
        if t < times[0]:
            return Fraction(0)
        if t == times[0]:
            return self._values[0]
        if t >= times[-1]:
            return self._values[-1]
        idx = bisect_right(times, t) - 1
        t0 = times[idx]
        if t == t0:
            return self._values[idx]
        t1 = times[idx + 1]
        v0 = self._values[idx]
        v1 = self._values[idx + 1]
        return v0 + (v1 - v0) * (t - t0) / (t1 - t0)


def _build_independent_reference_curve(
    *,
    contributors: Sequence[tuple[str, Fraction]],
    logical_curves: Mapping[str, _IndependentPiecewiseLinear],
    lm_frac: Fraction,
    domain_end_frame: int,
) -> _IndependentPiecewiseLinear:
    knot_set: set[Fraction] = {Fraction(0), Fraction(domain_end_frame)}
    for vowel, _ in contributors:
        knot_set.update(logical_curves[vowel].times)
    knots = sorted(t for t in knot_set if Fraction(0) <= t <= Fraction(domain_end_frame))

    def _eval_sum(t: Fraction) -> Fraction:
        total = Fraction(0)
        for vowel, weight in contributors:
            val = logical_curves[vowel].eval_at(t)
            if val:
                total += val * weight
        return total

    ref_times: list[Fraction] = []
    ref_values: list[Fraction] = []
    for index, t_left in enumerate(knots):
        s_left = _eval_sum(t_left)
        y_left = s_left if s_left <= lm_frac else lm_frac
        ref_times.append(t_left)
        ref_values.append(y_left)

        if index + 1 < len(knots):
            t_right = knots[index + 1]
            s_right = _eval_sum(t_right)
            if (s_left < lm_frac < s_right) or (s_right < lm_frac < s_left):
                t_cross = t_left + (t_right - t_left) * (lm_frac - s_left) / (s_right - s_left)
                if t_left < t_cross < t_right:
                    ref_times.append(t_cross)
                    ref_values.append(lm_frac)

    return _IndependentPiecewiseLinear(ref_times, ref_values)


def _validate_profile_snapshot_independently(
    snapshot: ExtendedProfileSnapshot,
    issues: list[TargetMorphValidationIssue],
) -> tuple[tuple[str, ...], dict[str, float], dict[str, float]] | None:
    try:
        if snapshot.digest_schema != PROFILE_SNAPSHOT_DIGEST_SCHEMA:
            issues.append(
                TargetMorphValidationIssue(
                    "profile_snapshot_invalid",
                    f"unsupported snapshot digest_schema: {snapshot.digest_schema!r}",
                )
            )
        if snapshot.profile_kind != EXTENDED_PROFILE_KIND:
            issues.append(
                TargetMorphValidationIssue(
                    "profile_snapshot_invalid",
                    f"unsupported profile_kind: {snapshot.profile_kind!r}",
                )
            )
        if (
            isinstance(snapshot.profile_schema, bool)
            or not isinstance(snapshot.profile_schema, int)
            or snapshot.profile_schema < 1
        ):
            issues.append(
                TargetMorphValidationIssue(
                    "profile_snapshot_invalid",
                    "profile_schema must be a positive integer",
                )
            )
        if set(snapshot.vowel_rules.keys()) != set(SEMANTIC_VOWEL_ORDER):
            issues.append(
                TargetMorphValidationIssue(
                    "profile_snapshot_invalid",
                    "snapshot.vowel_rules must contain all five semantic vowels",
                )
            )
            return None

        recomputed_digest = _recompute_profile_snapshot_digest(snapshot)
        if recomputed_digest != snapshot.digest:
            issues.append(
                TargetMorphValidationIssue(
                    "profile_snapshot_invalid",
                    "profile_snapshot.digest does not match independently recomputed digest",
                )
            )

        resolved_g = float(snapshot.resolved_g)
        if not math.isfinite(resolved_g) or not (0.0 <= resolved_g <= 10.0):
            issues.append(
                TargetMorphValidationIssue(
                    "profile_snapshot_invalid",
                    "profile_snapshot.resolved_g is out of range",
                )
            )
            return None

        expected_lv: dict[str, float] = {}
        owned_by_bytes: dict[bytes, str] = {}
        for vowel in SEMANTIC_VOWEL_ORDER:
            rule = snapshot.vowel_rules[vowel]
            expected_lv[vowel] = (
                resolved_g if rule.upper_limit is None else min(resolved_g, rule.upper_limit)
            )
            if rule.enabled:
                for target in rule.targets:
                    if target.weight > 0.0:
                        encoded = validate_target_morph_name(target.name, "target.name")
                        existing = owned_by_bytes.get(encoded)
                        if existing is not None and existing != target.name:
                            issues.append(
                                TargetMorphValidationIssue(
                                    "profile_snapshot_invalid",
                                    "distinct target morph names collide in Shift-JIS bytes",
                                )
                            )
                            return None
                        owned_by_bytes[encoded] = target.name

        expected_owned = tuple(owned_by_bytes[enc] for enc in sorted(owned_by_bytes))
        expected_owned_set = frozenset(expected_owned)
        for raw_target_name in snapshot.profile_target_morph_limits:
            if raw_target_name not in expected_owned_set:
                issues.append(
                    TargetMorphValidationIssue(
                        "profile_snapshot_invalid",
                        f"profile_snapshot.profile_target_morph_limits contains unowned morph {raw_target_name!r}",
                        target_morph_name=raw_target_name if isinstance(raw_target_name, str) else None,
                    )
                )
        expected_lm = {
            name: (
                resolved_g
                if name not in snapshot.profile_target_morph_limits
                else min(resolved_g, snapshot.profile_target_morph_limits[name])
            )
            for name in expected_owned
        }

        if snapshot.owned_target_morphs != expected_owned:
            issues.append(
                TargetMorphValidationIssue(
                    "profile_snapshot_invalid",
                    "profile_snapshot.owned_target_morphs does not match vowel_rules",
                )
            )
        if dict(snapshot.limits.logical_vowel_limits) != expected_lv:
            issues.append(
                TargetMorphValidationIssue(
                    "profile_snapshot_invalid",
                    "profile_snapshot.limits.logical_vowel_limits does not match resolved_g and Cv",
                )
            )
        if dict(snapshot.limits.target_morph_limits) != expected_lm:
            issues.append(
                TargetMorphValidationIssue(
                    "profile_snapshot_invalid",
                    "profile_snapshot.limits.target_morph_limits does not match resolved_g and Cm",
                )
            )
        return expected_owned, expected_lv, expected_lm
    except Exception as error:
        issues.append(
            TargetMorphValidationIssue(
                "profile_snapshot_invalid",
                f"failed to validate profile_snapshot: {error}",
            )
        )
        return None


def _validate_curve_input_independently(
    curve_input: LogicalCurveSetInput,
    expected_lv: Mapping[str, float],
    issues: list[TargetMorphValidationIssue],
) -> tuple[int, dict[str, _IndependentPiecewiseLinear]] | None:
    try:
        if set(curve_input.curves.keys()) != set(SEMANTIC_VOWEL_ORDER):
            issues.append(
                TargetMorphValidationIssue(
                    "input_curve_invalid",
                    "curve_input.curves must contain all five semantic vowels",
                )
            )
            return None

        domain_candidates: list[int] = []
        logical_curves: dict[str, _IndependentPiecewiseLinear] = {}
        has_input_error = False

        for vowel in SEMANTIC_VOWEL_ORDER:
            pts = curve_input.curves[vowel]
            lv = expected_lv[vowel]
            if pts:
                for idx in range(1, len(pts)):
                    if pts[idx].frame_no <= pts[idx - 1].frame_no:
                        issues.append(
                            TargetMorphValidationIssue(
                                "input_curve_invalid",
                                f"logical curve frames are not strictly increasing for vowel {vowel!r}",
                                frame_no=pts[idx].frame_no,
                            )
                        )
                        has_input_error = True
                if pts[0].frame_no > 0 and pts[0].value != 0.0:
                    issues.append(
                        TargetMorphValidationIssue(
                            "input_curve_invalid",
                            f"logical curve for vowel {vowel!r} starts non-zero after frame 0",
                            frame_no=pts[0].frame_no,
                        )
                    )
                    has_input_error = True
                if pts[-1].value != 0.0:
                    issues.append(
                        TargetMorphValidationIssue(
                            "input_curve_invalid",
                            f"logical curve for vowel {vowel!r} ends non-zero",
                            frame_no=pts[-1].frame_no,
                        )
                    )
                    has_input_error = True
                for pt in pts:
                    if not math.isfinite(pt.value) or pt.value < 0.0 or pt.value > lv:
                        issues.append(
                            TargetMorphValidationIssue(
                                "input_curve_invalid",
                                f"logical curve value {pt.value} out of [0.0, {lv}] for vowel {vowel!r}",
                                frame_no=pt.frame_no,
                            )
                        )
                        has_input_error = True
                domain_candidates.append(pts[-1].frame_no)

            logical_curves[vowel] = _IndependentPiecewiseLinear(
                [Fraction(pt.frame_no) for pt in pts],
                [Fraction.from_float(pt.value) for pt in pts],
            )

        for silence_range in curve_input.global_silence_core_ranges:
            domain_candidates.append(silence_range.end_frame)
        if curve_input.terminal_frame is not None:
            domain_candidates.append(curve_input.terminal_frame)

        if not domain_candidates:
            issues.append(
                TargetMorphValidationIssue(
                    "input_curve_invalid",
                    "cannot determine domain_end_frame T from curve_input",
                )
            )
            return None

        expected_t = max(domain_candidates)
        zero = Fraction(0)
        for vowel in SEMANTIC_VOWEL_ORDER:
            curve = logical_curves[vowel]
            for silence_range in curve_input.global_silence_core_ranges:
                s_frac = Fraction(silence_range.start_frame)
                e_frac = Fraction(silence_range.end_frame)
                if curve.eval_at(s_frac) != zero or curve.eval_at(e_frac) != zero:
                    issues.append(
                        TargetMorphValidationIssue(
                            "input_curve_invalid",
                            f"logical curve for vowel {vowel!r} is non-zero at silence core boundary [{silence_range.start_frame}, {silence_range.end_frame}]",
                            frame_no=silence_range.start_frame,
                        )
                    )
                    has_input_error = True
                for t_val, v_val in zip(curve.times, curve.values):
                    if s_frac < t_val < e_frac and v_val != zero:
                        issues.append(
                            TargetMorphValidationIssue(
                                "input_curve_invalid",
                                f"logical curve for vowel {vowel!r} is non-zero inside silence core [{silence_range.start_frame}, {silence_range.end_frame}]",
                                frame_no=int(t_val),
                            )
                        )
                        has_input_error = True
            if curve_input.terminal_frame is not None:
                if curve.eval_at(Fraction(curve_input.terminal_frame)) != zero:
                    issues.append(
                        TargetMorphValidationIssue(
                            "input_curve_invalid",
                            f"logical curve for vowel {vowel!r} is non-zero at terminal_frame {curve_input.terminal_frame}",
                            frame_no=curve_input.terminal_frame,
                        )
                    )
                    has_input_error = True

        if has_input_error:
            return None
        return expected_t, logical_curves
    except Exception as error:
        issues.append(
            TargetMorphValidationIssue(
                "input_curve_invalid",
                f"failed to validate curve_input: {error}",
            )
        )
        return None


def validate_target_morph_projection(
    projection: object,
    curve_input: object,
    profile_snapshot: object,
) -> TargetMorphValidationResult:
    issues: list[TargetMorphValidationIssue] = []

    if not isinstance(projection, TargetMorphProjection):
        issues.append(
            TargetMorphValidationIssue(
                "contract_type_invalid",
                "projection must be TargetMorphProjection",
            )
        )
    if not isinstance(curve_input, LogicalCurveSetInput):
        issues.append(
            TargetMorphValidationIssue(
                "contract_type_invalid",
                "curve_input must be LogicalCurveSetInput",
            )
        )
    if not isinstance(profile_snapshot, ExtendedProfileSnapshot):
        issues.append(
            TargetMorphValidationIssue(
                "contract_type_invalid",
                "profile_snapshot must be ExtendedProfileSnapshot",
            )
        )
    if issues:
        return TargetMorphValidationResult(
            valid=False,
            issues=tuple(issues),
            max_integer_frame_error=None,
            max_continuous_excess_over_k=None,
            checked_morph_count=0,
            checked_wire_point_count=0,
        )

    assert isinstance(projection, TargetMorphProjection)
    assert isinstance(curve_input, LogicalCurveSetInput)
    assert isinstance(profile_snapshot, ExtendedProfileSnapshot)

    snapshot_check = _validate_profile_snapshot_independently(profile_snapshot, issues)
    if snapshot_check is None or issues:
        return TargetMorphValidationResult(
            valid=False,
            issues=tuple(issues),
            max_integer_frame_error=None,
            max_continuous_excess_over_k=None,
            checked_morph_count=0,
            checked_wire_point_count=0,
        )
    expected_owned, expected_lv, expected_lm = snapshot_check

    curve_check = _validate_curve_input_independently(curve_input, expected_lv, issues)
    if curve_check is None:
        return TargetMorphValidationResult(
            valid=False,
            issues=tuple(issues),
            max_integer_frame_error=None,
            max_continuous_excess_over_k=None,
            checked_morph_count=0,
            checked_wire_point_count=0,
        )
    expected_t, logical_curves = curve_check

    # Policy, schema, domain, binding metadata checks
    if projection.schema_id != TARGET_PROJECTION_SCHEMA_ID:
        issues.append(
            TargetMorphValidationIssue(
                "policy_mismatch",
                f"unsupported projection schema_id: {projection.schema_id!r}",
            )
        )
    if (
        projection.numeric_policy_id != EXTENDED_NUMERIC_POLICY_ID
        or projection.numeric_policy_id != profile_snapshot.numeric_policy_id
    ):
        issues.append(
            TargetMorphValidationIssue(
                "policy_mismatch",
                f"numeric_policy_id mismatch: {projection.numeric_policy_id!r}",
            )
        )
    if (
        projection.curve_policy_id != EXTENDED_CURVE_POLICY_ID
        or projection.curve_policy_id != profile_snapshot.curve_policy_id
    ):
        issues.append(
            TargetMorphValidationIssue(
                "policy_mismatch",
                f"curve_policy_id mismatch: {projection.curve_policy_id!r}",
            )
        )
    if projection.domain_end_frame != expected_t:
        issues.append(
            TargetMorphValidationIssue(
                "domain_mismatch",
                f"projection.domain_end_frame ({projection.domain_end_frame}) != expected T ({expected_t})",
            )
        )
    if projection.logical_identity_digest != curve_input.logical_identity_digest:
        issues.append(
            TargetMorphValidationIssue(
                "binding_mismatch",
                "projection.logical_identity_digest does not match curve_input",
            )
        )
    if projection.profile_snapshot_digest != profile_snapshot.digest:
        issues.append(
            TargetMorphValidationIssue(
                "binding_mismatch",
                "projection.profile_snapshot_digest does not match profile_snapshot.digest",
            )
        )
    if projection.global_silence_core_ranges != curve_input.global_silence_core_ranges:
        issues.append(
            TargetMorphValidationIssue(
                "binding_mismatch",
                "projection.global_silence_core_ranges does not match curve_input",
            )
        )
    if projection.terminal_frame != curve_input.terminal_frame:
        issues.append(
            TargetMorphValidationIssue(
                "binding_mismatch",
                "projection.terminal_frame does not match curve_input",
            )
        )
    if projection.owned_target_morphs != expected_owned:
        issues.append(
            TargetMorphValidationIssue(
                "owned_morphs_mismatch",
                "projection.owned_target_morphs does not match independently derived owned set",
            )
        )

    wire_points = projection.wire_points
    if len(wire_points) > MAX_MORPH_FRAMES:
        issues.append(
            TargetMorphValidationIssue(
                "morph_frame_limit_exceeded",
                f"wire_points length ({len(wire_points)}) exceeds MAX_MORPH_FRAMES ({MAX_MORPH_FRAMES})",
            )
        )
    expected_removed = projection.candidate_point_count_before_reduction - len(wire_points)
    if (
        isinstance(projection.removed_key_count, bool)
        or not isinstance(projection.removed_key_count, int)
        or projection.removed_key_count < 0
        or projection.removed_key_count != expected_removed
    ):
        issues.append(
            TargetMorphValidationIssue(
                "removed_key_count_mismatch",
                "projection.removed_key_count is inconsistent with candidate and wire counts",
            )
        )

    # Independent projection_digest verification
    try:
        recomputed_proj_digest = _recompute_projection_digest(projection)
        if recomputed_proj_digest != projection.projection_digest:
            issues.append(
                TargetMorphValidationIssue(
                    "projection_digest_mismatch",
                    "projection.projection_digest does not match independently recomputed digest",
                )
            )
    except Exception as error:
        issues.append(
            TargetMorphValidationIssue(
                "projection_digest_mismatch",
                f"failed to recompute projection_digest: {error}",
            )
        )

    # Inspect all wire points: format, ownership, Shift-JIS, canonical order, uniqueness
    owned_set = frozenset(expected_owned)
    points_by_morph: dict[str, list[TargetMorphWirePoint]] = {name: [] for name in expected_owned}
    prev_sort_key: tuple[bytes, int] | None = None
    seen_keys: set[tuple[bytes, int]] = set()
    invalid_morphs: set[str] = set()

    for pt in wire_points:
        if not isinstance(pt, TargetMorphWirePoint):
            issues.append(
                TargetMorphValidationIssue(
                    "wire_format_invalid",
                    "wire_points entry is not TargetMorphWirePoint",
                )
            )
            continue

        try:
            encoded_name = validate_target_morph_name(pt.target_morph_name, "target_morph_name")
        except Exception as error:
            issues.append(
                TargetMorphValidationIssue(
                    "invalid_morph_name",
                    str(error),
                    target_morph_name=pt.target_morph_name if isinstance(pt.target_morph_name, str) else None,
                    frame_no=pt.frame_no if isinstance(pt.frame_no, int) else None,
                )
            )
            continue

        if pt.target_morph_name not in owned_set:
            issues.append(
                TargetMorphValidationIssue(
                    "unowned_morph_present",
                    f"wire point references unowned target morph: {pt.target_morph_name!r}",
                    target_morph_name=pt.target_morph_name,
                    frame_no=pt.frame_no,
                )
            )

        sort_key = (encoded_name, pt.frame_no)
        if sort_key in seen_keys:
            issues.append(
                TargetMorphValidationIssue(
                    "duplicate_wire_key",
                    f"duplicate wire key for {pt.target_morph_name!r} at frame {pt.frame_no}",
                    target_morph_name=pt.target_morph_name,
                    frame_no=pt.frame_no,
                )
            )
            invalid_morphs.add(pt.target_morph_name)
        else:
            seen_keys.add(sort_key)

        if prev_sort_key is not None and sort_key < prev_sort_key:
            issues.append(
                TargetMorphValidationIssue(
                    "non_canonical_order",
                    f"wire points are not in strict canonical (Shift-JIS bytes, frame_no) order at {pt.target_morph_name!r} frame {pt.frame_no}",
                    target_morph_name=pt.target_morph_name,
                    frame_no=pt.frame_no,
                )
            )
            invalid_morphs.add(pt.target_morph_name)
        prev_sort_key = sort_key

        # Wire format integrity (catches bypassed/tampered instances)
        cv = pt.canonical_value
        wire_ok = True
        if not isinstance(cv, CanonicalMorphValue):
            wire_ok = False
        elif (
            cv.policy_id != POLICY_ID
            or cv.quantum != QUANTUM
            or cv.value_kind != "quantized"
            or cv.legacy_value_hex is not None
        ):
            wire_ok = False
        else:
            expected_hex = struct.pack("<f", cv.scalar).hex()
            if (
                pt.binary32_hex != expected_hex
                or pt.binary32_hex != cv.binary32_hex
                or pt.binary32_hex == "80000000"
            ):
                wire_ok = False
            else:
                expected_wire_val = struct.unpack("<f", bytes.fromhex(expected_hex))[0]
                if (
                    isinstance(pt.binary32_value, bool)
                    or not isinstance(pt.binary32_value, float)
                    or not math.isfinite(pt.binary32_value)
                    or pt.binary32_value != expected_wire_val
                    or (pt.binary32_value == 0.0 and math.copysign(1.0, pt.binary32_value) < 0.0)
                ):
                    wire_ok = False

        if not wire_ok:
            issues.append(
                TargetMorphValidationIssue(
                    "wire_format_invalid",
                    f"invalid quantized wire format for {pt.target_morph_name!r} at frame {pt.frame_no}",
                    target_morph_name=pt.target_morph_name,
                    frame_no=pt.frame_no,
                )
            )
            invalid_morphs.add(pt.target_morph_name)
            continue

        if pt.target_morph_name in points_by_morph:
            points_by_morph[pt.target_morph_name].append(pt)

    # Empty owned set -> no morphs to evaluate numerically
    if not expected_owned:
        return TargetMorphValidationResult(
            valid=len(issues) == 0,
            issues=tuple(issues),
            max_integer_frame_error=Fraction(0),
            max_continuous_excess_over_k=Fraction(0),
            checked_morph_count=0,
            checked_wire_point_count=len(wire_points),
        )

    # Pre-index positive-weight contributors independently from profile_snapshot.vowel_rules
    contributors_by_target: dict[str, list[tuple[str, Fraction]]] = {
        name: [] for name in expected_owned
    }
    for vowel in SEMANTIC_VOWEL_ORDER:
        rule = profile_snapshot.vowel_rules[vowel]
        if not rule.enabled:
            continue
        for target in rule.targets:
            if target.weight > 0.0 and target.name in contributors_by_target:
                contributors_by_target[target.name].append(
                    (vowel, Fraction.from_float(target.weight))
                )

    max_int_err = Fraction(0)
    max_cont_excess = Fraction(0)
    checked_morphs = 0

    for target_name in expected_owned:
        morph_pts = points_by_morph[target_name]
        if not morph_pts:
            issues.append(
                TargetMorphValidationIssue(
                    "owned_morphs_mismatch",
                    f"owned target morph {target_name!r} has no wire points",
                    target_morph_name=target_name,
                )
            )
            continue
        if target_name in invalid_morphs:
            continue
        if morph_pts[0].frame_no != 0 or morph_pts[-1].frame_no != expected_t:
            issues.append(
                TargetMorphValidationIssue(
                    "domain_mismatch",
                    f"target morph {target_name!r} endpoints ({morph_pts[0].frame_no}, {morph_pts[-1].frame_no}) do not match [0, {expected_t}]",
                    target_morph_name=target_name,
                )
            )
            continue

        checked_morphs += 1
        lm_frac = Fraction.from_float(expected_lm[target_name])

        # 1. Absolute upper limit check (strictly independent of error tolerance)
        for pt in morph_pts:
            wire_frac = Fraction.from_float(pt.binary32_value)
            scalar_frac = Fraction.from_float(pt.canonical_value.scalar)
            if wire_frac > lm_frac or scalar_frac > lm_frac:
                issues.append(
                    TargetMorphValidationIssue(
                        "upper_limit_exceeded",
                        f"target morph {target_name!r} exceeds Lm={expected_lm[target_name]} at frame {pt.frame_no} (wire={pt.binary32_value}, scalar={pt.canonical_value.scalar})",
                        target_morph_name=target_name,
                        frame_no=pt.frame_no,
                    )
                )

        # 2. Build independent rational reference curve Y_ref[m] and wire evaluator W_wire[m]
        ref_curve = _build_independent_reference_curve(
            contributors=contributors_by_target[target_name],
            logical_curves=logical_curves,
            lm_frac=lm_frac,
            domain_end_frame=expected_t,
        )
        wire_curve = _IndependentPiecewiseLinear(
            [Fraction(pt.frame_no) for pt in morph_pts],
            [Fraction.from_float(pt.binary32_value) for pt in morph_pts],
        )

        # 3. Exact all-integer-frame error check (O(knots), including T == 0 single-point case)
        if expected_t == 0:
            err_0 = abs(wire_curve.eval_at(Fraction(0)) - ref_curve.eval_at(Fraction(0)))
            if err_0 > max_int_err:
                max_int_err = err_0
            if err_0 > MAX_WIRE_ERROR_BOUND:
                issues.append(
                    TargetMorphValidationIssue(
                        "integer_frame_error_exceeded",
                        f"target morph {target_name!r} integer-frame error {float(err_0)} exceeds {float(MAX_WIRE_ERROR_BOUND)} at frame 0",
                        target_morph_name=target_name,
                        frame_no=0,
                    )
                )
        else:
            merged_knots = sorted(set(ref_curve.times).union(wire_curve.times))
            morph_int_failed = False
            for idx in range(len(merged_knots) - 1):
                u_left = merged_knots[idx]
                u_right = merged_knots[idx + 1]
                f_min = math.ceil(u_left)
                f_max = math.floor(u_right)
                if f_min > f_max:
                    continue
                check_frames = (f_min,) if f_min == f_max else (f_min, f_max)
                for f_int in check_frames:
                    f_frac = Fraction(f_int)
                    err = abs(wire_curve.eval_at(f_frac) - ref_curve.eval_at(f_frac))
                    if err > max_int_err:
                        max_int_err = err
                    if err > MAX_WIRE_ERROR_BOUND and not morph_int_failed:
                        morph_int_failed = True
                        issues.append(
                            TargetMorphValidationIssue(
                                "integer_frame_error_exceeded",
                                f"target morph {target_name!r} integer-frame error {float(err)} exceeds {float(MAX_WIRE_ERROR_BOUND)} at frame {f_int}",
                                target_morph_name=target_name,
                                frame_no=f_int,
                            )
                        )

        # 4. Exact continuous-time error check <= K + MAX_WIRE_ERROR_BOUND (including T == 0)
        if expected_t == 0:
            err_cont_0 = abs(wire_curve.eval_at(Fraction(0)) - ref_curve.eval_at(Fraction(0)))
            if err_cont_0 > max_cont_excess:
                max_cont_excess = err_cont_0
            if err_cont_0 > MAX_WIRE_ERROR_BOUND:
                issues.append(
                    TargetMorphValidationIssue(
                        "continuous_error_exceeded",
                        f"target morph {target_name!r} continuous error {float(err_cont_0)} exceeds K + {float(MAX_WIRE_ERROR_BOUND)} at frame 0",
                        target_morph_name=target_name,
                        frame_no=0,
                    )
                )
        else:
            ref_times = ref_curve.times
            morph_cont_failed = False
            for idx in range(len(morph_pts) - 1):
                f_left = Fraction(morph_pts[idx].frame_no)
                f_right = Fraction(morph_pts[idx + 1].frame_no)
                span = f_right - f_left
                y_left = ref_curve.eval_at(f_left)
                y_right = ref_curve.eval_at(f_right)

                lo = bisect_left(ref_times, f_left)
                hi = bisect_right(ref_times, f_right)
                eval_points: list[Fraction] = [f_left]
                for ref_t in ref_times[lo:hi]:
                    if f_left < ref_t < f_right:
                        eval_points.append(ref_t)
                eval_points.append(f_right)

                k_interval = Fraction(0)
                e_cont = Fraction(0)
                for t_eval in eval_points:
                    y_val = ref_curve.eval_at(t_eval)
                    w_val = wire_curve.eval_at(t_eval)
                    l_ideal = y_left + (y_right - y_left) * (t_eval - f_left) / span
                    k_diff = abs(y_val - l_ideal)
                    if k_diff > k_interval:
                        k_interval = k_diff
                    e_diff = abs(w_val - y_val)
                    if e_diff > e_cont:
                        e_cont = e_diff

                excess = e_cont - k_interval
                if excess > max_cont_excess:
                    max_cont_excess = excess
                if e_cont > k_interval + MAX_WIRE_ERROR_BOUND and not morph_cont_failed:
                    morph_cont_failed = True
                    issues.append(
                        TargetMorphValidationIssue(
                            "continuous_error_exceeded",
                            f"target morph {target_name!r} continuous error {float(e_cont)} exceeds K({float(k_interval)}) + {float(MAX_WIRE_ERROR_BOUND)} on [{int(f_left)}, {int(f_right)}]",
                            target_morph_name=target_name,
                            frame_no=int(f_left),
                        )
                    )

        # 5. Global closure check (T, terminal_frame, and global_silence_core_ranges)
        zero = Fraction(0)
        if wire_curve.eval_at(Fraction(expected_t)) != zero:
            issues.append(
                TargetMorphValidationIssue(
                    "target_closure_violation",
                    f"target morph {target_name!r} is non-zero at domain_end_frame {expected_t}",
                    target_morph_name=target_name,
                    frame_no=expected_t,
                )
            )
        if curve_input.terminal_frame is not None:
            if wire_curve.eval_at(Fraction(curve_input.terminal_frame)) != zero:
                issues.append(
                    TargetMorphValidationIssue(
                        "target_closure_violation",
                        f"target morph {target_name!r} is non-zero at terminal_frame {curve_input.terminal_frame}",
                        target_morph_name=target_name,
                        frame_no=curve_input.terminal_frame,
                    )
                )
        for silence_range in curve_input.global_silence_core_ranges:
            s_frame = silence_range.start_frame
            e_frame = silence_range.end_frame
            if (
                wire_curve.eval_at(Fraction(s_frame)) != zero
                or wire_curve.eval_at(Fraction(e_frame)) != zero
            ):
                issues.append(
                    TargetMorphValidationIssue(
                        "target_closure_violation",
                        f"target morph {target_name!r} is non-zero at silence core boundary [{s_frame}, {e_frame}]",
                        target_morph_name=target_name,
                        frame_no=s_frame,
                    )
                )
            for pt in morph_pts:
                if s_frame <= pt.frame_no <= e_frame and pt.binary32_value != 0.0:
                    issues.append(
                        TargetMorphValidationIssue(
                            "target_closure_violation",
                            f"target morph {target_name!r} is non-zero inside silence core [{s_frame}, {e_frame}] at frame {pt.frame_no}",
                            target_morph_name=target_name,
                            frame_no=pt.frame_no,
                        )
                    )

    return TargetMorphValidationResult(
        valid=len(issues) == 0,
        issues=tuple(issues),
        max_integer_frame_error=max_int_err,
        max_continuous_excess_over_k=max_cont_excess,
        checked_morph_count=checked_morphs,
        checked_wire_point_count=len(wire_points),
    )


def assert_valid_target_morph_projection(
    projection: object,
    curve_input: object,
    profile_snapshot: object,
) -> TargetMorphValidationResult:
    result = validate_target_morph_projection(
        projection,
        curve_input,
        profile_snapshot,
    )
    if not result.valid:
        raise TargetMorphValidationError(result.issues)
    return result
