from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
import math
import re
import struct
from types import MappingProxyType
from typing import Any

from .canonical_morph_value import (
    QUANTUM,
    CanonicalMorphValue,
    canonicalize_morph_value,
)
from .extended_model_profiles import (
    EXTENDED_CURVE_POLICY_ID,
    EXTENDED_NUMERIC_POLICY_ID,
    ExtendedProfileSnapshot,
    validate_target_morph_name,
)
from .morph_name_sets import SEMANTIC_VOWEL_ORDER
from src.vmd_writer.writer import MAX_MORPH_FRAMES


TARGET_PROJECTION_SCHEMA_ID = "mp-target-projection/v1"
MAX_VMD_FRAME_NO = 0xFFFFFFFF

_SHA256_HEX_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_BINARY32_HEX_PATTERN = re.compile(r"[0-9a-f]{8}\Z")


class TargetMorphProjectionError(ValueError):
    """Raised when an MS36-B2 target morph projection input or output contract fails."""

    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.details = dict(details) if details is not None else None


def _require_frame_no(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TargetMorphProjectionError(
            "frame_out_of_range",
            f"{field_name} must be an integer between 0 and {MAX_VMD_FRAME_NO}",
        )
    if not (0 <= value <= MAX_VMD_FRAME_NO):
        raise TargetMorphProjectionError(
            "frame_out_of_range",
            f"{field_name} must be between 0 and {MAX_VMD_FRAME_NO}",
        )
    return value


def _require_non_negative_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TargetMorphProjectionError(
            "invalid_curve_value",
            f"{field_name} must be a finite non-negative number",
        )
    normalized = float(value)
    if not math.isfinite(normalized) or normalized < 0.0:
        raise TargetMorphProjectionError(
            "invalid_curve_value",
            f"{field_name} must be finite and >= 0.0",
        )
    return 0.0 if normalized == 0.0 else normalized


def _require_sha256_hex(value: object, field_name: str) -> str:
    if type(value) is not str or _SHA256_HEX_PATTERN.fullmatch(value) is None:
        raise TargetMorphProjectionError(
            "invalid_digest",
            f"{field_name} must be a lowercase 64-character SHA-256 hex digest",
        )
    return value


@dataclass(frozen=True, slots=True)
class LogicalCurvePoint:
    frame_no: int
    value: float

    def __post_init__(self) -> None:
        _require_frame_no(self.frame_no, "frame_no")
        normalized_value = _require_non_negative_float(self.value, "value")
        object.__setattr__(self, "value", normalized_value)


@dataclass(frozen=True, slots=True)
class GlobalSilenceCoreRange:
    start_frame: int
    end_frame: int

    def __post_init__(self) -> None:
        _require_frame_no(self.start_frame, "start_frame")
        _require_frame_no(self.end_frame, "end_frame")
        if self.start_frame > self.end_frame:
            raise TargetMorphProjectionError(
                "invalid_silence_core_range",
                "GlobalSilenceCoreRange requires start_frame <= end_frame",
            )


def _normalize_silence_core_ranges(
    ranges: object,
) -> tuple[GlobalSilenceCoreRange, ...]:
    if ranges is None or isinstance(ranges, (str, bytes, bytearray)):
        raise TargetMorphProjectionError(
            "invalid_silence_core_range",
            "global_silence_core_ranges must be a sequence of GlobalSilenceCoreRange",
        )
    try:
        items = tuple(ranges)  # type: ignore[arg-type]
    except TypeError as error:
        raise TargetMorphProjectionError(
            "invalid_silence_core_range",
            "global_silence_core_ranges must be a sequence of GlobalSilenceCoreRange",
        ) from error
    if any(not isinstance(item, GlobalSilenceCoreRange) for item in items):
        raise TargetMorphProjectionError(
            "invalid_silence_core_range",
            "global_silence_core_ranges must contain GlobalSilenceCoreRange items",
        )
    if not items:
        return ()

    ordered = sorted(items, key=lambda item: (item.start_frame, item.end_frame))
    merged: list[GlobalSilenceCoreRange] = [ordered[0]]
    for current in ordered[1:]:
        previous = merged[-1]
        if current.start_frame <= previous.end_frame:
            if current.end_frame > previous.end_frame:
                merged[-1] = GlobalSilenceCoreRange(
                    start_frame=previous.start_frame,
                    end_frame=current.end_frame,
                )
        else:
            merged.append(current)
    return tuple(merged)


@dataclass(frozen=True, slots=True)
class LogicalCurveSetInput:
    curves: Mapping[str, tuple[LogicalCurvePoint, ...]]
    logical_identity_digest: str
    global_silence_core_ranges: tuple[GlobalSilenceCoreRange, ...] = ()
    terminal_frame: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.curves, Mapping):
            raise TargetMorphProjectionError(
                "invalid_curves",
                "curves must be a mapping for all five semantic vowels",
            )
        if set(self.curves.keys()) != set(SEMANTIC_VOWEL_ORDER):
            raise TargetMorphProjectionError(
                "invalid_curves",
                "curves must contain exactly the five semantic vowels",
            )
        normalized_curves: dict[str, tuple[LogicalCurvePoint, ...]] = {}
        for vowel in SEMANTIC_VOWEL_ORDER:
            raw_points = self.curves[vowel]
            if raw_points is None or isinstance(raw_points, (str, bytes, bytearray)):
                raise TargetMorphProjectionError(
                    "invalid_curves",
                    f"curves[{vowel}] must be a sequence of LogicalCurvePoint",
                )
            try:
                points = tuple(raw_points)
            except TypeError as error:
                raise TargetMorphProjectionError(
                    "invalid_curves",
                    f"curves[{vowel}] must be a sequence of LogicalCurvePoint",
                ) from error
            if any(not isinstance(point, LogicalCurvePoint) for point in points):
                raise TargetMorphProjectionError(
                    "invalid_curves",
                    f"curves[{vowel}] must contain LogicalCurvePoint items",
                )
            for index in range(1, len(points)):
                prev_frame = points[index - 1].frame_no
                curr_frame = points[index].frame_no
                if curr_frame == prev_frame:
                    raise TargetMorphProjectionError(
                        "duplicate_frame",
                        f"duplicate frame_no {curr_frame} in logical curve for vowel {vowel!r}",
                    )
                if curr_frame < prev_frame:
                    raise TargetMorphProjectionError(
                        "unsorted_frames",
                        f"logical curve frames must be strictly increasing for vowel {vowel!r}",
                    )
            normalized_curves[vowel] = points
        object.__setattr__(self, "curves", MappingProxyType(normalized_curves))

        _require_sha256_hex(self.logical_identity_digest, "logical_identity_digest")

        normalized_ranges = _normalize_silence_core_ranges(self.global_silence_core_ranges)
        object.__setattr__(self, "global_silence_core_ranges", normalized_ranges)

        if self.terminal_frame is not None:
            _require_frame_no(self.terminal_frame, "terminal_frame")


@dataclass(frozen=True, slots=True)
class TargetMorphWirePoint:
    target_morph_name: str
    frame_no: int
    canonical_value: CanonicalMorphValue
    binary32_hex: str
    binary32_value: float

    def __post_init__(self) -> None:
        try:
            validate_target_morph_name(self.target_morph_name, "target_morph_name")
        except ValueError as error:
            raise TargetMorphProjectionError(
                "invalid_target_morph_name",
                str(error),
            ) from error
        _require_frame_no(self.frame_no, "frame_no")
        if not isinstance(self.canonical_value, CanonicalMorphValue):
            raise TargetMorphProjectionError(
                "invalid_canonical_value",
                "canonical_value must be CanonicalMorphValue",
            )
        if self.canonical_value.value_kind != "quantized":
            raise TargetMorphProjectionError(
                "non_quantized_wire_value",
                "extended target morph wire points must use value_kind='quantized'",
            )
        if (
            type(self.binary32_hex) is not str
            or _BINARY32_HEX_PATTERN.fullmatch(self.binary32_hex) is None
            or self.binary32_hex != self.canonical_value.binary32_hex
        ):
            raise TargetMorphProjectionError(
                "binary32_hex_mismatch",
                "binary32_hex does not match canonical_value.binary32_hex",
            )
        if self.binary32_hex == "80000000":
            raise TargetMorphProjectionError(
                "negative_zero_wire_value",
                "negative zero (-0.0) wire value is forbidden",
            )
        expected_wire_value = struct.unpack("<f", self.canonical_value.binary32_bytes)[0]
        if (
            isinstance(self.binary32_value, bool)
            or not isinstance(self.binary32_value, float)
            or not math.isfinite(self.binary32_value)
            or self.binary32_value != expected_wire_value
            or (self.binary32_value == 0.0 and math.copysign(1.0, self.binary32_value) < 0.0)
        ):
            raise TargetMorphProjectionError(
                "binary32_value_mismatch",
                "binary32_value does not match canonical_value.binary32_bytes",
            )


@dataclass(frozen=True, slots=True)
class TargetMorphProjection:
    schema_id: str
    numeric_policy_id: str
    curve_policy_id: str
    logical_identity_digest: str
    profile_snapshot_digest: str
    domain_end_frame: int
    global_silence_core_ranges: tuple[GlobalSilenceCoreRange, ...]
    terminal_frame: int | None
    owned_target_morphs: tuple[str, ...]
    wire_points: tuple[TargetMorphWirePoint, ...]
    candidate_point_count_before_reduction: int
    removed_key_count: int
    projection_digest: str


class _RationalLogicalCurve:
    """Piecewise-linear rational curve defined on [0, T] with exact Fraction evaluation."""

    __slots__ = ("_frames", "_values")

    def __init__(self, points: Sequence[LogicalCurvePoint]) -> None:
        self._frames = tuple(point.frame_no for point in points)
        self._values = tuple(Fraction.from_float(point.value) for point in points)

    @property
    def frames(self) -> tuple[int, ...]:
        return self._frames

    @property
    def values(self) -> tuple[Fraction, ...]:
        return self._values

    def eval(self, frame_no: int) -> Fraction:
        frames = self._frames
        if not frames:
            return Fraction(0)
        if frame_no < frames[0]:
            return Fraction(0)
        if frame_no == frames[0]:
            return self._values[0]
        if frame_no >= frames[-1]:
            return self._values[-1]

        idx = bisect_right(frames, frame_no) - 1
        f0 = frames[idx]
        if frame_no == f0:
            return self._values[idx]
        f1 = frames[idx + 1]
        v0 = self._values[idx]
        v1 = self._values[idx + 1]
        return v0 + (v1 - v0) * Fraction(frame_no - f0, f1 - f0)


def _eval_wire_points_rational(
    points: Sequence[TargetMorphWirePoint],
    frame_no: int,
) -> Fraction:
    if not points:
        return Fraction(0)
    frames = [pt.frame_no for pt in points]
    if frame_no <= frames[0]:
        return Fraction.from_float(points[0].binary32_value)
    if frame_no >= frames[-1]:
        return Fraction.from_float(points[-1].binary32_value)
    idx = bisect_right(frames, frame_no) - 1
    p0 = points[idx]
    if frame_no == p0.frame_no:
        return Fraction.from_float(p0.binary32_value)
    p1 = points[idx + 1]
    v0 = Fraction.from_float(p0.binary32_value)
    v1 = Fraction.from_float(p1.binary32_value)
    return v0 + (v1 - v0) * Fraction(frame_no - p0.frame_no, p1.frame_no - p0.frame_no)


def _validate_logical_silence_and_terminal(
    rational_curves: Mapping[str, _RationalLogicalCurve],
    silence_ranges: tuple[GlobalSilenceCoreRange, ...],
    terminal_frame: int | None,
) -> None:
    zero = Fraction(0)
    for vowel in SEMANTIC_VOWEL_ORDER:
        curve = rational_curves[vowel]
        for silence_range in silence_ranges:
            start = silence_range.start_frame
            end = silence_range.end_frame
            if curve.eval(start) != zero or curve.eval(end) != zero:
                raise TargetMorphProjectionError(
                    "logical_silence_core_violation",
                    f"logical curve for vowel {vowel!r} is non-zero at silence core boundary [{start}, {end}]",
                )
            for frame_no, value in zip(curve.frames, curve.values):
                if start < frame_no < end and value != zero:
                    raise TargetMorphProjectionError(
                        "logical_silence_core_violation",
                        f"logical curve for vowel {vowel!r} is non-zero inside silence core [{start}, {end}] at frame {frame_no}",
                    )
        if terminal_frame is not None and curve.eval(terminal_frame) != zero:
            raise TargetMorphProjectionError(
                "logical_silence_core_violation",
                f"logical curve for vowel {vowel!r} is non-zero at terminal_frame {terminal_frame}",
            )


def _build_candidate_frames_for_target(
    *,
    contributors: Sequence[tuple[str, Fraction]],
    rational_curves: Mapping[str, _RationalLogicalCurve],
    lm_frac: Fraction,
    domain_end_frame: int,
    silence_ranges: tuple[GlobalSilenceCoreRange, ...],
    terminal_frame: int | None,
) -> list[int]:
    base_frame_set: set[int] = {0, domain_end_frame}
    for vowel, _ in contributors:
        base_frame_set.update(rational_curves[vowel].frames)
    for silence_range in silence_ranges:
        base_frame_set.add(silence_range.start_frame)
        base_frame_set.add(silence_range.end_frame)
    if terminal_frame is not None:
        base_frame_set.add(terminal_frame)

    base_frames = sorted(f for f in base_frame_set if 0 <= f <= domain_end_frame)
    candidate_frames = set(base_frames)

    def _eval_sum(frame_no: int) -> Fraction:
        total = Fraction(0)
        for vowel, weight in contributors:
            val = rational_curves[vowel].eval(frame_no)
            if val:
                total += val * weight
        return total

    if len(base_frames) >= 2:
        s_left = _eval_sum(base_frames[0])
        for index in range(len(base_frames) - 1):
            t_left = base_frames[index]
            t_right = base_frames[index + 1]
            s_right = _eval_sum(t_right)
            if (s_left < lm_frac < s_right) or (s_right < lm_frac < s_left):
                t_cross = Fraction(t_left) + Fraction(t_right - t_left) * (lm_frac - s_left) / (
                    s_right - s_left
                )
                if t_cross.denominator == 1:
                    cross_int = int(t_cross)
                    if 0 <= cross_int <= domain_end_frame:
                        candidate_frames.add(cross_int)
                else:
                    floor_f = t_cross.numerator // t_cross.denominator
                    if 0 <= floor_f <= domain_end_frame:
                        candidate_frames.add(floor_f)
                    ceil_f = floor_f + 1
                    if 0 <= ceil_f <= domain_end_frame:
                        candidate_frames.add(ceil_f)
            s_left = s_right

    return sorted(candidate_frames)


def _quantize_safe_cap(
    y_val: Fraction,
    lm_frac: Fraction,
) -> tuple[CanonicalMorphValue, float]:
    units, remainder = divmod(y_val.numerator * QUANTUM, y_val.denominator)
    doubled = remainder * 2
    if doubled > y_val.denominator or (doubled == y_val.denominator and units % 2 == 1):
        units += 1

    while units > 0:
        grid_scalar = units / QUANTUM
        wire_value = struct.unpack("<f", struct.pack("<f", grid_scalar))[0]
        if (
            Fraction.from_float(grid_scalar) <= lm_frac
            and Fraction.from_float(wire_value) <= lm_frac
        ):
            break
        units -= 1

    canonical = canonicalize_morph_value(0.0 if units == 0 else units / QUANTUM)
    if canonical.value_kind != "quantized" or canonical.units != units:
        raise TargetMorphProjectionError(
            "quantization_contract_mismatch",
            "canonicalize_morph_value did not produce an exact quantized value",
        )
    wire_value = struct.unpack("<f", canonical.binary32_bytes)[0]
    if wire_value == 0.0:
        wire_value = 0.0
    return canonical, wire_value


def _reduce_collinear_wire_points(
    points: Sequence[TargetMorphWirePoint],
) -> list[TargetMorphWirePoint]:
    if len(points) <= 2:
        return list(points)

    values = [Fraction.from_float(pt.binary32_value) for pt in points]
    kept: list[TargetMorphWirePoint] = [points[0]]
    kept_values: list[Fraction] = [values[0]]

    for index in range(1, len(points) - 1):
        prev_pt = kept[-1]
        prev_val = kept_values[-1]
        curr_pt = points[index]
        curr_val = values[index]
        next_pt = points[index + 1]
        next_val = values[index + 1]

        lhs = (curr_val - prev_val) * (next_pt.frame_no - prev_pt.frame_no)
        rhs = (next_val - prev_val) * (curr_pt.frame_no - prev_pt.frame_no)
        if lhs == rhs:
            continue
        kept.append(curr_pt)
        kept_values.append(curr_val)

    kept.append(points[-1])
    return kept


def _verify_target_wire_closure(
    target_morph_name: str,
    kept_points: Sequence[TargetMorphWirePoint],
    *,
    domain_end_frame: int,
    silence_ranges: tuple[GlobalSilenceCoreRange, ...],
    terminal_frame: int | None,
) -> None:
    if not kept_points or kept_points[-1].frame_no != domain_end_frame or kept_points[-1].binary32_value != 0.0:
        raise TargetMorphProjectionError(
            "target_closure_violation",
            f"target morph {target_morph_name!r} is not closed (0.0) at domain_end_frame {domain_end_frame}",
        )
    zero = Fraction(0)
    for silence_range in silence_ranges:
        start = silence_range.start_frame
        end = silence_range.end_frame
        if (
            _eval_wire_points_rational(kept_points, start) != zero
            or _eval_wire_points_rational(kept_points, end) != zero
        ):
            raise TargetMorphProjectionError(
                "target_closure_violation",
                f"target morph {target_morph_name!r} is non-zero at silence core boundary [{start}, {end}]",
            )
        for pt in kept_points:
            if start < pt.frame_no < end and pt.binary32_value != 0.0:
                raise TargetMorphProjectionError(
                    "target_closure_violation",
                    f"target morph {target_morph_name!r} is non-zero inside silence core [{start}, {end}] at frame {pt.frame_no}",
                )
    if terminal_frame is not None and _eval_wire_points_rational(kept_points, terminal_frame) != zero:
        raise TargetMorphProjectionError(
            "target_closure_violation",
            f"target morph {target_morph_name!r} is non-zero at terminal_frame {terminal_frame}",
        )


def _compute_projection_digest(
    *,
    schema_id: str,
    numeric_policy_id: str,
    curve_policy_id: str,
    logical_identity_digest: str,
    profile_snapshot_digest: str,
    domain_end_frame: int,
    global_silence_core_ranges: tuple[GlobalSilenceCoreRange, ...],
    terminal_frame: int | None,
    owned_target_morphs: tuple[str, ...],
    wire_points: tuple[TargetMorphWirePoint, ...],
) -> str:
    payload: dict[str, Any] = {
        "schema_id": schema_id,
        "numeric_policy_id": numeric_policy_id,
        "curve_policy_id": curve_policy_id,
        "logical_identity_digest": logical_identity_digest,
        "profile_snapshot_digest": profile_snapshot_digest,
        "domain_end_frame": domain_end_frame,
        "global_silence_core_ranges": [
            [item.start_frame, item.end_frame]
            for item in global_silence_core_ranges
        ],
        "terminal_frame": terminal_frame,
        "owned_target_morphs": list(owned_target_morphs),
        "wire_points": [
            [pt.target_morph_name, pt.frame_no, pt.binary32_hex]
            for pt in wire_points
        ],
    }
    canonical_json = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def build_target_morph_projection(
    curve_input: LogicalCurveSetInput,
    profile_snapshot: ExtendedProfileSnapshot,
) -> TargetMorphProjection:
    if not isinstance(curve_input, LogicalCurveSetInput):
        raise TargetMorphProjectionError(
            "invalid_curve_input",
            "curve_input must be LogicalCurveSetInput",
        )
    if not isinstance(profile_snapshot, ExtendedProfileSnapshot):
        raise TargetMorphProjectionError(
            "invalid_profile_snapshot",
            "profile_snapshot must be ExtendedProfileSnapshot",
        )
    if profile_snapshot.numeric_policy_id != EXTENDED_NUMERIC_POLICY_ID:
        raise TargetMorphProjectionError(
            "unsupported_numeric_policy",
            f"unsupported numeric_policy_id: {profile_snapshot.numeric_policy_id!r}",
        )
    if profile_snapshot.curve_policy_id != EXTENDED_CURVE_POLICY_ID:
        raise TargetMorphProjectionError(
            "unsupported_curve_policy",
            f"unsupported curve_policy_id: {profile_snapshot.curve_policy_id!r}",
        )

    # Determine domain_end_frame T
    domain_candidates: list[int] = []
    for vowel in SEMANTIC_VOWEL_ORDER:
        pts = curve_input.curves[vowel]
        if pts:
            domain_candidates.append(pts[-1].frame_no)
    for silence_range in curve_input.global_silence_core_ranges:
        domain_candidates.append(silence_range.end_frame)
    if curve_input.terminal_frame is not None:
        domain_candidates.append(curve_input.terminal_frame)

    if not domain_candidates:
        raise TargetMorphProjectionError(
            "domain_evidence_missing",
            "cannot determine domain_end_frame T without non-empty curves, silence cores, or terminal_frame",
        )
    domain_end_frame = _require_frame_no(max(domain_candidates), "domain_end_frame")

    # Validate logical curves against Lv[v] and boundary contracts
    logical_limits = profile_snapshot.limits.logical_vowel_limits
    rational_curves: dict[str, _RationalLogicalCurve] = {}
    for vowel in SEMANTIC_VOWEL_ORDER:
        pts = curve_input.curves[vowel]
        lv = logical_limits[vowel]
        if pts:
            if pts[0].frame_no > 0 and pts[0].value != 0.0:
                raise TargetMorphProjectionError(
                    "non_zero_curve_start_after_zero",
                    f"logical curve for vowel {vowel!r} starts at frame {pts[0].frame_no} > 0 with non-zero value {pts[0].value}",
                )
            if pts[-1].value != 0.0:
                raise TargetMorphProjectionError(
                    "non_zero_curve_end",
                    f"logical curve for vowel {vowel!r} ends at frame {pts[-1].frame_no} with non-zero value {pts[-1].value}",
                )
            for pt in pts:
                if pt.value > lv:
                    raise TargetMorphProjectionError(
                        "logical_upper_limit_exceeded",
                        f"logical curve value {pt.value} exceeds Lv[{vowel}]={lv} at frame {pt.frame_no}",
                    )
        rational_curves[vowel] = _RationalLogicalCurve(pts)

    _validate_logical_silence_and_terminal(
        rational_curves,
        curve_input.global_silence_core_ranges,
        curve_input.terminal_frame,
    )

    owned_targets = profile_snapshot.owned_target_morphs
    # Ensure canonical Shift-JIS bytes ordering of owned_target_morphs
    ordered_owned = tuple(
        sorted(
            owned_targets,
            key=lambda name: validate_target_morph_name(name, "owned_target_morph"),
        )
    )
    if ordered_owned != owned_targets:
        raise TargetMorphProjectionError(
            "owned_target_order_invalid",
            "profile_snapshot.owned_target_morphs must be sorted by strict Shift-JIS bytes",
        )

    # Pre-index positive-weight contributors per target morph
    contributors_by_target: dict[str, list[tuple[str, Fraction]]] = {
        name: [] for name in owned_targets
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

    all_wire_points: list[TargetMorphWirePoint] = []
    candidate_total = 0

    for target_name in owned_targets:
        contributors = contributors_by_target[target_name]
        if not contributors:
            raise TargetMorphProjectionError(
                "owned_target_missing_contributors",
                f"owned target morph {target_name!r} has no positive-weight contributors",
            )
        lm_frac = Fraction.from_float(
            profile_snapshot.limits.target_morph_limits[target_name]
        )
        candidate_frames = _build_candidate_frames_for_target(
            contributors=contributors,
            rational_curves=rational_curves,
            lm_frac=lm_frac,
            domain_end_frame=domain_end_frame,
            silence_ranges=curve_input.global_silence_core_ranges,
            terminal_frame=curve_input.terminal_frame,
        )
        candidate_total += len(candidate_frames)

        raw_points: list[TargetMorphWirePoint] = []
        for frame_no in candidate_frames:
            s_val = Fraction(0)
            for vowel, weight in contributors:
                v_val = rational_curves[vowel].eval(frame_no)
                if v_val:
                    s_val += v_val * weight
            y_val = s_val if s_val <= lm_frac else lm_frac
            canonical, wire_value = _quantize_safe_cap(y_val, lm_frac)
            raw_points.append(
                TargetMorphWirePoint(
                    target_morph_name=target_name,
                    frame_no=frame_no,
                    canonical_value=canonical,
                    binary32_hex=canonical.binary32_hex,
                    binary32_value=wire_value,
                )
            )

        kept_points = _reduce_collinear_wire_points(raw_points)
        _verify_target_wire_closure(
            target_name,
            kept_points,
            domain_end_frame=domain_end_frame,
            silence_ranges=curve_input.global_silence_core_ranges,
            terminal_frame=curve_input.terminal_frame,
        )

        if len(all_wire_points) + len(kept_points) > MAX_MORPH_FRAMES:
            raise TargetMorphProjectionError(
                "morph_frame_limit_exceeded",
                f"projected morph keyframe count exceeds MAX_MORPH_FRAMES ({MAX_MORPH_FRAMES})",
            )
        all_wire_points.extend(kept_points)

    wire_points_tuple = tuple(all_wire_points)
    # Final canonical order & uniqueness guard: (encoded_bytes, frame_no) strictly increasing
    if len(wire_points_tuple) >= 2:
        prev_key = (
            validate_target_morph_name(wire_points_tuple[0].target_morph_name),
            wire_points_tuple[0].frame_no,
        )
        for pt in wire_points_tuple[1:]:
            curr_key = (validate_target_morph_name(pt.target_morph_name), pt.frame_no)
            if curr_key <= prev_key:
                raise TargetMorphProjectionError(
                    "canonical_order_violation",
                    "projected wire_points are not in strict canonical order",
                )
            prev_key = curr_key

    removed_key_count = candidate_total - len(wire_points_tuple)
    projection_digest = _compute_projection_digest(
        schema_id=TARGET_PROJECTION_SCHEMA_ID,
        numeric_policy_id=profile_snapshot.numeric_policy_id,
        curve_policy_id=profile_snapshot.curve_policy_id,
        logical_identity_digest=curve_input.logical_identity_digest,
        profile_snapshot_digest=profile_snapshot.digest,
        domain_end_frame=domain_end_frame,
        global_silence_core_ranges=curve_input.global_silence_core_ranges,
        terminal_frame=curve_input.terminal_frame,
        owned_target_morphs=owned_targets,
        wire_points=wire_points_tuple,
    )

    return TargetMorphProjection(
        schema_id=TARGET_PROJECTION_SCHEMA_ID,
        numeric_policy_id=profile_snapshot.numeric_policy_id,
        curve_policy_id=profile_snapshot.curve_policy_id,
        logical_identity_digest=curve_input.logical_identity_digest,
        profile_snapshot_digest=profile_snapshot.digest,
        domain_end_frame=domain_end_frame,
        global_silence_core_ranges=curve_input.global_silence_core_ranges,
        terminal_frame=curve_input.terminal_frame,
        owned_target_morphs=owned_targets,
        wire_points=wire_points_tuple,
        candidate_point_count_before_reduction=candidate_total,
        removed_key_count=removed_key_count,
        projection_digest=projection_digest,
    )
