from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import hashlib
import json
import math
from types import MappingProxyType
from typing import Any

from .generation_presets import GenerationPreset, GenerationSettings
from .model_profiles import (
    ProfileContractError,
    ProfileGenerationOverrides,
    _normalize_display_name,
    _validate_default_preset_id,
    _validate_profile_id,
)
from .morph_name_sets import SEMANTIC_VOWEL_ORDER


MAX_MORPHS_PER_VOWEL = 8
VMD_MORPH_NAME_MAX_BYTES = 15

EXTENDED_PROFILE_KIND = "extended"
LEGACY_PROFILE_KIND = "legacy"
EXTENDED_PROFILE_SCHEMA_VERSION = 2

PROFILE_SNAPSHOT_DIGEST_SCHEMA = "mp-snapshot/v1"
EXTENDED_NUMERIC_POLICY_ID = "mp-q10000-safe-cap/v1"
EXTENDED_CURVE_POLICY_ID = "mp-linear-candidate/v1"

MORPH_LIMIT_MIN = 0.0
MORPH_LIMIT_MAX = 10.0
MORPH_WEIGHT_MIN = 0.0
MORPH_WEIGHT_MAX = 1.0


class ExtendedProfileContractError(ProfileContractError):
    """Raised when an MS36 extended model profile contract or resolution is invalid."""

    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        field_name: str | None = None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.field_name = field_name
        self.details = dict(details) if details is not None else None


def _normalize_zero(value: float) -> float:
    return 0.0 if value == 0.0 else value


def _float_to_canonical_hex(value: float) -> str:
    return _normalize_zero(float(value)).hex()


def normalize_extended_limit(
    value: object,
    field_name: str = "limit",
    *,
    allow_none: bool = True,
) -> float | None:
    if value is None:
        if allow_none:
            return None
        raise ExtendedProfileContractError(
            "invalid_limit",
            f"{field_name} must be a finite number between {MORPH_LIMIT_MIN} and {MORPH_LIMIT_MAX}",
            field_name=field_name,
        )
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExtendedProfileContractError(
            "invalid_limit",
            f"{field_name} must be a finite number between {MORPH_LIMIT_MIN} and {MORPH_LIMIT_MAX}",
            field_name=field_name,
        )
    normalized = float(value)
    if not math.isfinite(normalized) or not (MORPH_LIMIT_MIN <= normalized <= MORPH_LIMIT_MAX):
        raise ExtendedProfileContractError(
            "invalid_limit",
            f"{field_name} must be between {MORPH_LIMIT_MIN} and {MORPH_LIMIT_MAX}",
            field_name=field_name,
        )
    return _normalize_zero(normalized)


def normalize_extended_weight(
    value: object,
    field_name: str = "weight",
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExtendedProfileContractError(
            "invalid_weight",
            f"{field_name} must be a finite number between {MORPH_WEIGHT_MIN} and {MORPH_WEIGHT_MAX}",
            field_name=field_name,
        )
    normalized = float(value)
    if not math.isfinite(normalized) or not (MORPH_WEIGHT_MIN <= normalized <= MORPH_WEIGHT_MAX):
        raise ExtendedProfileContractError(
            "invalid_weight",
            f"{field_name} must be between {MORPH_WEIGHT_MIN} and {MORPH_WEIGHT_MAX}",
            field_name=field_name,
        )
    return _normalize_zero(normalized)


def validate_target_morph_name(
    value: object,
    field_name: str = "target morph name",
) -> bytes:
    if type(value) is not str or not value:
        raise ExtendedProfileContractError(
            "invalid_target_morph_name",
            f"{field_name} must be a non-empty string",
            field_name=field_name,
        )
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise ExtendedProfileContractError(
            "invalid_target_morph_name",
            f"{field_name} must not contain control characters",
            field_name=field_name,
        )
    try:
        encoded = value.encode("shift_jis", errors="strict")
    except UnicodeEncodeError as error:
        raise ExtendedProfileContractError(
            "target_morph_name_encoding_invalid",
            f"{field_name} must be encodable in strict Shift-JIS",
            field_name=field_name,
        ) from error
    if not (1 <= len(encoded) <= VMD_MORPH_NAME_MAX_BYTES):
        raise ExtendedProfileContractError(
            "target_morph_name_too_long",
            f"{field_name} must be 1 to {VMD_MORPH_NAME_MAX_BYTES} bytes in Shift-JIS",
            field_name=field_name,
        )
    return encoded


def validate_logical_vowel_upper_limits(
    limits: object,
    field_name: str = "logical_vowel_upper_limits",
) -> dict[str, float]:
    if not isinstance(limits, Mapping):
        raise ExtendedProfileContractError(
            "invalid_logical_vowel_limits",
            f"{field_name} must be a mapping for all five semantic vowels",
            field_name=field_name,
        )
    if set(limits.keys()) != set(SEMANTIC_VOWEL_ORDER):
        raise ExtendedProfileContractError(
            "invalid_logical_vowel_limits",
            f"{field_name} must contain exactly the five semantic vowels",
            field_name=field_name,
        )
    normalized: dict[str, float] = {}
    for vowel in SEMANTIC_VOWEL_ORDER:
        limit = normalize_extended_limit(
            limits[vowel],
            f"{field_name}[{vowel}]",
            allow_none=False,
        )
        assert limit is not None
        normalized[vowel] = limit
    return normalized


@dataclass(frozen=True)
class TargetMorphMapping:
    name: str
    weight: float

    def __post_init__(self) -> None:
        validate_target_morph_name(self.name, "target.name")
        normalized_weight = normalize_extended_weight(self.weight, "target.weight")
        object.__setattr__(self, "weight", normalized_weight)


@dataclass(frozen=True)
class LogicalVowelRule:
    enabled: bool
    upper_limit: float | None = None
    targets: tuple[TargetMorphMapping, ...] = ()

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ExtendedProfileContractError(
                "invalid_vowel_rule",
                "LogicalVowelRule.enabled must be a bool",
                field_name="enabled",
            )
        normalized_limit = normalize_extended_limit(
            self.upper_limit,
            "upper_limit",
            allow_none=True,
        )
        object.__setattr__(self, "upper_limit", normalized_limit)

        if self.targets is None or isinstance(self.targets, (str, bytes, bytearray)):
            raise ExtendedProfileContractError(
                "invalid_vowel_rule",
                "LogicalVowelRule.targets must be a sequence of TargetMorphMapping",
                field_name="targets",
            )
        try:
            normalized_targets = tuple(self.targets)
        except TypeError as error:
            raise ExtendedProfileContractError(
                "invalid_vowel_rule",
                "LogicalVowelRule.targets must be a sequence of TargetMorphMapping",
                field_name="targets",
            ) from error
        if any(not isinstance(item, TargetMorphMapping) for item in normalized_targets):
            raise ExtendedProfileContractError(
                "invalid_vowel_rule",
                "LogicalVowelRule.targets must contain TargetMorphMapping items",
                field_name="targets",
            )
        object.__setattr__(self, "targets", normalized_targets)

        if not self.enabled:
            if normalized_targets:
                raise ExtendedProfileContractError(
                    "disabled_vowel_targets_not_empty",
                    "disabled LogicalVowelRule must have empty targets",
                    field_name="targets",
                )
            return

        if not normalized_targets:
            raise ExtendedProfileContractError(
                "enabled_vowel_targets_empty",
                "enabled LogicalVowelRule must have at least one target",
                field_name="targets",
            )
        if len(normalized_targets) > MAX_MORPHS_PER_VOWEL:
            raise ExtendedProfileContractError(
                "vowel_targets_limit_exceeded",
                f"LogicalVowelRule.targets must contain at most {MAX_MORPHS_PER_VOWEL} items",
                field_name="targets",
            )
        if not any(target.weight > 0.0 for target in normalized_targets):
            raise ExtendedProfileContractError(
                "enabled_vowel_all_zero_weights",
                "enabled LogicalVowelRule must have at least one positive target weight",
                field_name="targets",
            )

        seen_names: set[str] = set()
        seen_encoded: dict[bytes, str] = {}
        for target in normalized_targets:
            if target.name in seen_names:
                raise ExtendedProfileContractError(
                    "duplicate_target_morph",
                    f"duplicate target morph name in vowel rule: {target.name!r}",
                    field_name="targets",
                )
            encoded = validate_target_morph_name(target.name, "target.name")
            existing = seen_encoded.get(encoded)
            if existing is not None and existing != target.name:
                raise ExtendedProfileContractError(
                    "target_morph_bytes_collision",
                    "distinct target morph names collide in Shift-JIS bytes",
                    field_name="targets",
                )
            seen_names.add(target.name)
            seen_encoded[encoded] = target.name


def compute_owned_target_morphs(
    vowel_rules: Mapping[str, LogicalVowelRule],
) -> tuple[str, ...]:
    owned_by_bytes: dict[bytes, str] = {}
    for vowel in SEMANTIC_VOWEL_ORDER:
        rule = vowel_rules[vowel]
        if not rule.enabled:
            continue
        for target in rule.targets:
            if target.weight <= 0.0:
                continue
            encoded = validate_target_morph_name(target.name, "target.name")
            existing = owned_by_bytes.get(encoded)
            if existing is not None and existing != target.name:
                raise ExtendedProfileContractError(
                    "target_morph_bytes_collision",
                    "distinct target morph names collide in Shift-JIS bytes",
                    field_name="vowel_rules",
                )
            owned_by_bytes[encoded] = target.name
    return tuple(owned_by_bytes[encoded] for encoded in sorted(owned_by_bytes))


@dataclass(frozen=True)
class ExtendedModelProfile:
    id: str
    display_name: str
    morph_upper_limit: float | None
    generation_overrides: ProfileGenerationOverrides
    default_preset_id: str
    vowel_rules: Mapping[str, LogicalVowelRule]
    target_morph_limits: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        try:
            _validate_profile_id(self.id)
        except ProfileContractError as error:
            raise ExtendedProfileContractError(
                "invalid_profile_id",
                str(error),
                field_name="id",
            ) from error
        try:
            normalized_name = _normalize_display_name(self.display_name)
        except ProfileContractError as error:
            raise ExtendedProfileContractError(
                "invalid_display_name",
                str(error),
                field_name="display_name",
            ) from error
        object.__setattr__(self, "display_name", normalized_name)

        normalized_upper = normalize_extended_limit(
            self.morph_upper_limit,
            "morph_upper_limit",
            allow_none=True,
        )
        object.__setattr__(self, "morph_upper_limit", normalized_upper)

        if not isinstance(self.generation_overrides, ProfileGenerationOverrides):
            raise ExtendedProfileContractError(
                "invalid_generation_overrides",
                "generation_overrides must be ProfileGenerationOverrides",
                field_name="generation_overrides",
            )
        try:
            _validate_default_preset_id(self.default_preset_id)
        except ProfileContractError as error:
            raise ExtendedProfileContractError(
                "invalid_default_preset_id",
                str(error),
                field_name="default_preset_id",
            ) from error

        if not isinstance(self.vowel_rules, Mapping):
            raise ExtendedProfileContractError(
                "invalid_vowel_rules",
                "vowel_rules must be a mapping for all five semantic vowels",
                field_name="vowel_rules",
            )
        if set(self.vowel_rules.keys()) != set(SEMANTIC_VOWEL_ORDER):
            raise ExtendedProfileContractError(
                "invalid_vowel_rules",
                "vowel_rules must contain exactly the five semantic vowels",
                field_name="vowel_rules",
            )
        normalized_rules: dict[str, LogicalVowelRule] = {}
        seen_encoded_across_profile: dict[bytes, str] = {}
        for vowel in SEMANTIC_VOWEL_ORDER:
            rule = self.vowel_rules[vowel]
            if not isinstance(rule, LogicalVowelRule):
                raise ExtendedProfileContractError(
                    "invalid_vowel_rules",
                    f"vowel_rules[{vowel}] must be LogicalVowelRule",
                    field_name="vowel_rules",
                )
            for target in rule.targets:
                encoded = validate_target_morph_name(target.name, "target.name")
                existing = seen_encoded_across_profile.get(encoded)
                if existing is not None and existing != target.name:
                    raise ExtendedProfileContractError(
                        "target_morph_bytes_collision",
                        "distinct target morph names collide in Shift-JIS bytes",
                        field_name="vowel_rules",
                    )
                seen_encoded_across_profile[encoded] = target.name
            normalized_rules[vowel] = rule
        object.__setattr__(self, "vowel_rules", MappingProxyType(normalized_rules))

        owned = compute_owned_target_morphs(normalized_rules)
        owned_set = frozenset(owned)

        if not isinstance(self.target_morph_limits, Mapping):
            raise ExtendedProfileContractError(
                "invalid_target_morph_limits",
                "target_morph_limits must be a mapping",
                field_name="target_morph_limits",
            )
        entries_by_bytes: dict[bytes, tuple[str, float]] = {}
        for raw_name, raw_limit in self.target_morph_limits.items():
            encoded = validate_target_morph_name(raw_name, "target_morph_limits key")
            assert isinstance(raw_name, str)
            if raw_name not in owned_set:
                raise ExtendedProfileContractError(
                    "target_morph_limit_unowned",
                    f"target_morph_limits key is not in owned_target_morphs: {raw_name!r}",
                    field_name="target_morph_limits",
                )
            existing_entry = entries_by_bytes.get(encoded)
            if existing_entry is not None and existing_entry[0] != raw_name:
                raise ExtendedProfileContractError(
                    "target_morph_bytes_collision",
                    "distinct target_morph_limits keys collide in Shift-JIS bytes",
                    field_name="target_morph_limits",
                )
            normalized_limit = normalize_extended_limit(
                raw_limit,
                f"target_morph_limits[{raw_name}]",
                allow_none=False,
            )
            assert normalized_limit is not None
            entries_by_bytes[encoded] = (raw_name, normalized_limit)
        ordered_limits = {
            entries_by_bytes[encoded][0]: entries_by_bytes[encoded][1]
            for encoded in sorted(entries_by_bytes)
        }
        object.__setattr__(self, "target_morph_limits", MappingProxyType(ordered_limits))

    @property
    def owned_target_morphs(self) -> tuple[str, ...]:
        return compute_owned_target_morphs(self.vowel_rules)


@dataclass(frozen=True)
class ResolvedExtendedProfileLimits:
    resolved_g: float
    logical_vowel_limits: Mapping[str, float]
    target_morph_limits: Mapping[str, float]

    def __post_init__(self) -> None:
        normalized_g = normalize_extended_limit(
            self.resolved_g,
            "resolved_g",
            allow_none=False,
        )
        assert normalized_g is not None
        object.__setattr__(self, "resolved_g", normalized_g)

        normalized_logical = validate_logical_vowel_upper_limits(
            self.logical_vowel_limits,
            "logical_vowel_limits",
        )
        object.__setattr__(self, "logical_vowel_limits", MappingProxyType(normalized_logical))

        if not isinstance(self.target_morph_limits, Mapping):
            raise ExtendedProfileContractError(
                "invalid_target_morph_limits",
                "target_morph_limits must be a mapping",
                field_name="target_morph_limits",
            )
        entries_by_bytes: dict[bytes, tuple[str, float]] = {}
        for name, value in self.target_morph_limits.items():
            encoded = validate_target_morph_name(name, "target_morph_limits key")
            assert isinstance(name, str)
            normalized_value = normalize_extended_limit(
                value,
                f"target_morph_limits[{name}]",
                allow_none=False,
            )
            assert normalized_value is not None
            entries_by_bytes[encoded] = (name, normalized_value)
        ordered_targets = {
            entries_by_bytes[encoded][0]: entries_by_bytes[encoded][1]
            for encoded in sorted(entries_by_bytes)
        }
        object.__setattr__(self, "target_morph_limits", MappingProxyType(ordered_targets))


@dataclass(frozen=True)
class ExtendedProfileSnapshot:
    digest_schema: str
    profile_id: str
    profile_display_name: str
    profile_kind: str
    profile_schema: int
    profile_upper_limit: float | None
    resolved_g: float
    default_preset_id: str
    baseline_preset_id: str
    generation_overrides: ProfileGenerationOverrides
    generation_settings: GenerationSettings
    numeric_policy_id: str
    curve_policy_id: str
    vowel_rules: Mapping[str, LogicalVowelRule]
    profile_target_morph_limits: Mapping[str, float]
    owned_target_morphs: tuple[str, ...]
    limits: ResolvedExtendedProfileLimits
    digest: str


@dataclass(frozen=True)
class ResolvedExtendedModelProfile:
    snapshot: ExtendedProfileSnapshot
    baseline_preset_id: str
    fallback_used: bool = False
    fallback_reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.snapshot, ExtendedProfileSnapshot):
            raise ExtendedProfileContractError(
                "invalid_resolution",
                "snapshot must be ExtendedProfileSnapshot",
                field_name="snapshot",
            )
        if type(self.fallback_used) is not bool:
            raise ExtendedProfileContractError(
                "invalid_resolution",
                "fallback_used must be bool",
                field_name="fallback_used",
            )
        if self.baseline_preset_id != self.snapshot.baseline_preset_id:
            raise ExtendedProfileContractError(
                "invalid_resolution",
                "baseline_preset_id must match snapshot.baseline_preset_id",
                field_name="baseline_preset_id",
            )
        if self.fallback_used:
            if type(self.fallback_reason) is not str or not self.fallback_reason:
                raise ExtendedProfileContractError(
                    "invalid_resolution",
                    "fallback_reason must be non-empty when fallback_used is True",
                    field_name="fallback_reason",
                )
        elif self.fallback_reason is not None:
            raise ExtendedProfileContractError(
                "invalid_resolution",
                "fallback_reason must be None when fallback_used is False",
                field_name="fallback_reason",
            )


def _require_non_empty_str(value: object, field_name: str) -> str:
    if type(value) is not str or not value:
        raise ExtendedProfileContractError(
            "invalid_snapshot_field",
            f"{field_name} must be a non-empty string",
            field_name=field_name,
        )
    return value


def _require_positive_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ExtendedProfileContractError(
            "invalid_snapshot_field",
            f"{field_name} must be a positive int",
            field_name=field_name,
        )
    return value


def build_extended_profile_snapshot_payload(
    *,
    profile: ExtendedModelProfile,
    resolved_g: float,
    baseline_preset_id: str,
    generation_settings: GenerationSettings,
    profile_schema: int = EXTENDED_PROFILE_SCHEMA_VERSION,
    numeric_policy_id: str = EXTENDED_NUMERIC_POLICY_ID,
    curve_policy_id: str = EXTENDED_CURVE_POLICY_ID,
    digest_schema: str = PROFILE_SNAPSHOT_DIGEST_SCHEMA,
) -> dict[str, Any]:
    _require_non_empty_str(digest_schema, "digest_schema")
    _require_positive_int(profile_schema, "profile_schema")
    _require_non_empty_str(baseline_preset_id, "baseline_preset_id")
    _require_non_empty_str(numeric_policy_id, "numeric_policy_id")
    _require_non_empty_str(curve_policy_id, "curve_policy_id")
    normalized_g = normalize_extended_limit(resolved_g, "resolved_g", allow_none=False)
    assert normalized_g is not None

    vowel_rules_payload: list[dict[str, Any]] = []
    for vowel in SEMANTIC_VOWEL_ORDER:
        rule = profile.vowel_rules[vowel]
        sorted_targets = sorted(
            rule.targets,
            key=lambda target: validate_target_morph_name(target.name, "target.name"),
        )
        vowel_rules_payload.append(
            {
                "vowel": vowel,
                "enabled": rule.enabled,
                "upper_hex": (
                    None
                    if rule.upper_limit is None
                    else _float_to_canonical_hex(rule.upper_limit)
                ),
                "targets": [
                    {
                        "name": target.name,
                        "weight_hex": _float_to_canonical_hex(target.weight),
                    }
                    for target in sorted_targets
                ],
            }
        )

    sorted_target_limits = sorted(
        profile.target_morph_limits.items(),
        key=lambda item: validate_target_morph_name(item[0], "target_morph_limits key"),
    )
    target_limits_payload = [
        {
            "name": name,
            "upper_hex": _float_to_canonical_hex(limit),
        }
        for name, limit in sorted_target_limits
    ]

    return {
        "digest_schema": digest_schema,
        "profile_id": profile.id,
        "profile_display_name": profile.display_name,
        "profile_kind": EXTENDED_PROFILE_KIND,
        "profile_schema": profile_schema,
        "profile_upper_hex": (
            None
            if profile.morph_upper_limit is None
            else _float_to_canonical_hex(profile.morph_upper_limit)
        ),
        "resolved_g_hex": _float_to_canonical_hex(normalized_g),
        "default_preset_id": profile.default_preset_id,
        "baseline_preset_id": baseline_preset_id,
        "generation_overrides": {
            "closing_hold_frames": profile.generation_overrides.closing_hold_frames,
            "closing_softness_frames": profile.generation_overrides.closing_softness_frames,
            "long_vowel_mode": profile.generation_overrides.long_vowel_mode,
        },
        "generation_settings": {
            "closing_hold_frames": generation_settings.closing_hold_frames,
            "closing_softness_frames": generation_settings.closing_softness_frames,
            "long_vowel_mode": generation_settings.long_vowel_mode,
        },
        "numeric_policy_id": numeric_policy_id,
        "curve_policy_id": curve_policy_id,
        "vowel_rules": vowel_rules_payload,
        "target_limits": target_limits_payload,
    }


def compute_extended_profile_snapshot_digest(payload: Mapping[str, Any]) -> str:
    canonical_json = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def _compose_generation_settings(
    baseline: GenerationSettings,
    overrides: ProfileGenerationOverrides,
) -> GenerationSettings:
    return GenerationSettings(
        closing_hold_frames=(
            baseline.closing_hold_frames
            if overrides.closing_hold_frames is None
            else overrides.closing_hold_frames
        ),
        closing_softness_frames=(
            baseline.closing_softness_frames
            if overrides.closing_softness_frames is None
            else overrides.closing_softness_frames
        ),
        long_vowel_mode=(
            baseline.long_vowel_mode
            if overrides.long_vowel_mode is None
            else overrides.long_vowel_mode
        ),
    )


def resolve_extended_model_profile(
    profile: ExtendedModelProfile,
    presets: Iterable[GenerationPreset],
    application_base_morph_upper_limit: float,
    *,
    runtime_baseline_preset_id: str | None = None,
    profile_schema: int = EXTENDED_PROFILE_SCHEMA_VERSION,
    numeric_policy_id: str = EXTENDED_NUMERIC_POLICY_ID,
    curve_policy_id: str = EXTENDED_CURVE_POLICY_ID,
) -> ResolvedExtendedModelProfile:
    if not isinstance(profile, ExtendedModelProfile):
        raise ExtendedProfileContractError(
            "invalid_profile",
            "profile must be ExtendedModelProfile",
            field_name="profile",
        )
    _require_positive_int(profile_schema, "profile_schema")
    _require_non_empty_str(numeric_policy_id, "numeric_policy_id")
    _require_non_empty_str(curve_policy_id, "curve_policy_id")

    normalized_app_limit = normalize_extended_limit(
        application_base_morph_upper_limit,
        "application_base_morph_upper_limit",
        allow_none=False,
    )
    assert normalized_app_limit is not None

    preset_tuple = tuple(presets)
    if any(not isinstance(item, GenerationPreset) for item in preset_tuple):
        raise ExtendedProfileContractError(
            "invalid_presets",
            "presets must contain GenerationPreset items",
            field_name="presets",
        )
    preset_by_id = {item.id: item for item in preset_tuple}

    if runtime_baseline_preset_id is not None and (
        type(runtime_baseline_preset_id) is not str or not runtime_baseline_preset_id
    ):
        raise ExtendedProfileContractError(
            "invalid_runtime_baseline_preset_id",
            "runtime_baseline_preset_id must be None or a non-empty string",
            field_name="runtime_baseline_preset_id",
        )

    fallback_used = False
    fallback_reason: str | None = None
    baseline_preset: GenerationPreset | None = None
    if runtime_baseline_preset_id is not None:
        baseline_preset = preset_by_id.get(runtime_baseline_preset_id)
        if baseline_preset is None:
            baseline_preset = preset_by_id.get(profile.default_preset_id)
            if baseline_preset is None:
                raise ExtendedProfileContractError(
                    "profile_default_preset_not_found",
                    f"default preset not found: {profile.default_preset_id}",
                    field_name="default_preset_id",
                )
            fallback_used = True
            fallback_reason = "runtime_baseline_preset_not_found"
    else:
        baseline_preset = preset_by_id.get(profile.default_preset_id)
        if baseline_preset is None:
            raise ExtendedProfileContractError(
                "profile_default_preset_not_found",
                f"default preset not found: {profile.default_preset_id}",
                field_name="default_preset_id",
            )

    resolved_g = (
        normalized_app_limit
        if profile.morph_upper_limit is None
        else profile.morph_upper_limit
    )
    resolved_logical_limits = {
        vowel: (
            resolved_g
            if profile.vowel_rules[vowel].upper_limit is None
            else min(resolved_g, profile.vowel_rules[vowel].upper_limit)  # type: ignore[type-var]
        )
        for vowel in SEMANTIC_VOWEL_ORDER
    }
    owned_target_morphs = profile.owned_target_morphs
    resolved_target_limits = {
        target_name: (
            resolved_g
            if target_name not in profile.target_morph_limits
            else min(resolved_g, profile.target_morph_limits[target_name])
        )
        for target_name in owned_target_morphs
    }

    effective_generation_settings = _compose_generation_settings(
        baseline_preset.generation_settings,
        profile.generation_overrides,
    )
    limits = ResolvedExtendedProfileLimits(
        resolved_g=resolved_g,
        logical_vowel_limits=resolved_logical_limits,
        target_morph_limits=resolved_target_limits,
    )
    payload = build_extended_profile_snapshot_payload(
        profile=profile,
        resolved_g=resolved_g,
        baseline_preset_id=baseline_preset.id,
        generation_settings=effective_generation_settings,
        profile_schema=profile_schema,
        numeric_policy_id=numeric_policy_id,
        curve_policy_id=curve_policy_id,
    )
    digest = compute_extended_profile_snapshot_digest(payload)

    snapshot = ExtendedProfileSnapshot(
        digest_schema=PROFILE_SNAPSHOT_DIGEST_SCHEMA,
        profile_id=profile.id,
        profile_display_name=profile.display_name,
        profile_kind=EXTENDED_PROFILE_KIND,
        profile_schema=profile_schema,
        profile_upper_limit=profile.morph_upper_limit,
        resolved_g=resolved_g,
        default_preset_id=profile.default_preset_id,
        baseline_preset_id=baseline_preset.id,
        generation_overrides=profile.generation_overrides,
        generation_settings=effective_generation_settings,
        numeric_policy_id=numeric_policy_id,
        curve_policy_id=curve_policy_id,
        vowel_rules=profile.vowel_rules,
        profile_target_morph_limits=profile.target_morph_limits,
        owned_target_morphs=owned_target_morphs,
        limits=limits,
        digest=digest,
    )
    return ResolvedExtendedModelProfile(
        snapshot=snapshot,
        baseline_preset_id=baseline_preset.id,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
    )
