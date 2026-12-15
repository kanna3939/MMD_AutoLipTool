from __future__ import annotations

import json
import math
import os
import unicodedata
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from .event_adjustment import validate_long_vowel_mode
from .morph_name_sets import SEMANTIC_VOWEL_ORDER, get_builtin_morph_name_set
from .settings_store import SettingsStore
from .windows_file_guard import (
    BackupVerificationError,
    FileAlreadyExistsError,
    FileConflictError,
    FileGuardError,
    FileLockedError,
    atomic_create_new_file,
    compute_bytes_sha256,
    exclusive_verified_update,
)

if TYPE_CHECKING:
    from .extended_model_profiles import ExtendedModelProfile


PROFILES_FILE_NAME = "profiles.json"
PROFILES_SCHEMA_VERSION = 1
PROFILES_SCHEMA_VERSION_V2 = 2
MAX_USER_PROFILES = 100

_PROFILE_ENTRY_KEYS = frozenset(
    {
        "id",
        "display_name",
        "morph_name_set_id",
        "morph_upper_limit",
        "generation_overrides",
        "default_preset_id",
    }
)
_PROFILE_V2_LEGACY_KEYS = _PROFILE_ENTRY_KEYS | frozenset({"profile_kind"})
_PROFILE_V2_EXTENDED_KEYS = frozenset(
    {
        "profile_kind",
        "id",
        "display_name",
        "morph_upper_limit",
        "generation_overrides",
        "default_preset_id",
        "vowel_rules",
        "target_morph_limits",
    }
)
_VOWEL_RULE_KEYS = frozenset({"enabled", "upper_limit", "targets"})
_TARGET_MORPH_KEYS = frozenset({"name", "weight"})
_PROFILE_ROOT_KEYS = frozenset({"schema_version", "user_profiles"})
_OVERRIDE_KEYS = frozenset(
    {
        "closing_hold_frames",
        "closing_softness_frames",
        "long_vowel_mode",
    }
)


class ProfileContractError(ValueError):
    """Raised when an MS23 model profile contract is invalid."""


ModelProfileError = ProfileContractError


class _ProfileFileError(ProfileContractError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def _require_bounded_optional_int(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProfileContractError(f"{field_name} must be an int or null")
    if not 0 <= value <= 100:
        raise ProfileContractError(f"{field_name} must be between 0 and 100")
    return value


def _normalize_display_name(value: object) -> str:
    if type(value) is not str:
        raise ProfileContractError("display_name must be a string")
    normalized = value.strip()
    if not normalized or len(normalized) > 100:
        raise ProfileContractError("display_name must contain 1 to 100 characters")
    if any(unicodedata.category(character) == "Cc" for character in normalized):
        raise ProfileContractError("display_name must not contain control characters")
    if "\r" in normalized or "\n" in normalized:
        raise ProfileContractError("display_name must be single-line")
    return normalized


def _validate_profile_id(value: object) -> str:
    if type(value) is not str or not value:
        raise ProfileContractError("model profile id must be a canonical UUID")
    if value.startswith("builtin:"):
        raise ProfileContractError("model profile id must not use the built-in prefix")
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, ValueError) as error:
        raise ProfileContractError("model profile id must be a canonical UUID") from error
    if str(parsed) != value:
        raise ProfileContractError("model profile id must be a canonical lowercase UUID")
    return value


def _validate_morph_upper_limit(value: object) -> float | None:
    if value is None:
        return None
    if type(value) is not float:
        raise ProfileContractError("morph_upper_limit must be a finite float or null")
    if not math.isfinite(value) or not 0.0 <= value <= 10.0:
        raise ProfileContractError("morph_upper_limit must be between 0.0 and 10.0")
    return value


def _validate_default_preset_id(value: object) -> str:
    if type(value) is not str or not value:
        raise ProfileContractError("default_preset_id must be a stable string")
    if value != value.strip() or any(character.isspace() for character in value):
        raise ProfileContractError("default_preset_id must not contain whitespace")
    if any(unicodedata.category(character) == "Cc" for character in value):
        raise ProfileContractError("default_preset_id must not contain control characters")
    if value.startswith("builtin:"):
        if not value.removeprefix("builtin:"):
            raise ProfileContractError("built-in default_preset_id must have a suffix")
        return value
    return _validate_profile_reference_uuid(value)


def _validate_profile_reference_uuid(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, ValueError) as error:
        raise ProfileContractError(
            "default_preset_id must be a canonical UUID or a built-in reference"
        ) from error
    if str(parsed) != value:
        raise ProfileContractError("default_preset_id must use a canonical lowercase UUID")
    return value


@dataclass(frozen=True)
class ProfileGenerationOverrides:
    closing_hold_frames: int | None = None
    closing_softness_frames: int | None = None
    long_vowel_mode: str | None = None

    def __post_init__(self) -> None:
        _require_bounded_optional_int(self.closing_hold_frames, "closing_hold_frames")
        _require_bounded_optional_int(self.closing_softness_frames, "closing_softness_frames")
        if self.long_vowel_mode is not None:
            try:
                validate_long_vowel_mode(self.long_vowel_mode)
            except ValueError as error:
                raise ProfileContractError(str(error)) from error

    def to_dict(self) -> dict[str, object]:
        return {
            "closing_hold_frames": self.closing_hold_frames,
            "closing_softness_frames": self.closing_softness_frames,
            "long_vowel_mode": self.long_vowel_mode,
        }

    @classmethod
    def from_dict(cls, value: object) -> "ProfileGenerationOverrides":
        if type(value) is not dict or frozenset(value) != _OVERRIDE_KEYS:
            raise ProfileContractError("generation_overrides has an invalid key set")
        return cls(
            closing_hold_frames=value["closing_hold_frames"],
            closing_softness_frames=value["closing_softness_frames"],
            long_vowel_mode=value["long_vowel_mode"],
        )


@dataclass(frozen=True)
class ModelProfile:
    id: str
    display_name: str
    morph_name_set_id: str
    morph_upper_limit: float | None
    generation_overrides: ProfileGenerationOverrides
    default_preset_id: str

    def __post_init__(self) -> None:
        _validate_profile_id(self.id)
        object.__setattr__(self, "display_name", _normalize_display_name(self.display_name))
        try:
            get_builtin_morph_name_set(self.morph_name_set_id)
        except ValueError as error:
            raise ProfileContractError(str(error)) from error
        _validate_morph_upper_limit(self.morph_upper_limit)
        if not isinstance(self.generation_overrides, ProfileGenerationOverrides):
            raise ProfileContractError(
                "generation_overrides must be ProfileGenerationOverrides"
            )
        _validate_default_preset_id(self.default_preset_id)

    def to_json_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "morph_name_set_id": self.morph_name_set_id,
            "morph_upper_limit": self.morph_upper_limit,
            "generation_overrides": self.generation_overrides.to_dict(),
            "default_preset_id": self.default_preset_id,
        }

    @classmethod
    def from_dict(cls, value: object) -> "ModelProfile":
        if type(value) is not dict or frozenset(value) != _PROFILE_ENTRY_KEYS:
            raise ProfileContractError("model profile entry has an invalid key set")
        return cls(
            id=value["id"],
            display_name=value["display_name"],
            morph_name_set_id=value["morph_name_set_id"],
            morph_upper_limit=value["morph_upper_limit"],
            generation_overrides=ProfileGenerationOverrides.from_dict(
                value["generation_overrides"]
            ),
            default_preset_id=value["default_preset_id"],
        )


@dataclass(frozen=True)
class ProfileLoadResult:
    user_profiles: tuple[ModelProfile, ...]
    profiles_path: Path
    file_exists: bool
    mutation_available: bool
    error_code: str | None
    error_message: str | None
    extended_profiles: tuple[ExtendedModelProfile, ...] = ()
    all_profiles: tuple[ModelProfile | ExtendedModelProfile, ...] = ()
    schema_version: int = PROFILES_SCHEMA_VERSION
    raw_bytes_sha256: str | None = None

    def __post_init__(self) -> None:
        user_tuple = tuple(self.user_profiles)
        extended_tuple = tuple(self.extended_profiles)
        all_tuple = tuple(self.all_profiles)
        if not all_tuple and (user_tuple or extended_tuple):
            all_tuple = (*user_tuple, *extended_tuple)
        object.__setattr__(self, "user_profiles", user_tuple)
        object.__setattr__(self, "extended_profiles", extended_tuple)
        object.__setattr__(self, "all_profiles", all_tuple)
        object.__setattr__(self, "profiles_path", Path(self.profiles_path))


@dataclass(frozen=True)
class ProfileMutationResult:
    operation: str
    succeeded: bool
    user_profiles: tuple[ModelProfile, ...]
    mutation_available: bool
    error_code: str | None
    error_message: str | None
    extended_profiles: tuple[ExtendedModelProfile, ...] = ()
    all_profiles: tuple[ModelProfile | ExtendedModelProfile, ...] = ()
    schema_version: int = PROFILES_SCHEMA_VERSION
    backup_path: Path | None = None

    def __post_init__(self) -> None:
        if self.operation not in {"create", "update", "delete"}:
            raise ProfileContractError("mutation operation is invalid")
        if self.succeeded:
            if self.error_code is not None or self.error_message is not None:
                raise ProfileContractError("successful mutation must not have an error")
        elif not self.error_code:
            raise ProfileContractError("failed mutation must have an error code")
        user_tuple = tuple(self.user_profiles)
        extended_tuple = tuple(self.extended_profiles)
        all_tuple = tuple(self.all_profiles)
        if not all_tuple and (user_tuple or extended_tuple):
            all_tuple = (*user_tuple, *extended_tuple)
        object.__setattr__(self, "user_profiles", user_tuple)
        object.__setattr__(self, "extended_profiles", extended_tuple)
        object.__setattr__(self, "all_profiles", all_tuple)
        if self.backup_path is not None:
            object.__setattr__(self, "backup_path", Path(self.backup_path))


def _coerce_overrides(value: ProfileGenerationOverrides | Mapping[str, Any]) -> ProfileGenerationOverrides:
    if isinstance(value, ProfileGenerationOverrides):
        return value
    if isinstance(value, Mapping):
        return ProfileGenerationOverrides.from_dict(dict(value))
    raise ProfileContractError(
        "generation_overrides must be ProfileGenerationOverrides or a mapping"
    )


def _loads_strict_json(raw_text: str) -> object:
    def _object_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise _ProfileFileError("duplicate_key", f"duplicate JSON key: {key!r}")
            result[key] = value
        return result

    def _reject_constant(token: str) -> Any:
        raise _ProfileFileError("invalid_json", f"non-finite JSON constant is not allowed: {token}")

    return json.loads(
        raw_text,
        object_pairs_hook=_object_pairs_hook,
        parse_constant=_reject_constant,
    )


def _extended_profile_from_dict(entry: dict[str, Any]) -> ExtendedModelProfile:
    from .extended_model_profiles import (
        ExtendedModelProfile,
        LogicalVowelRule,
        TargetMorphMapping,
    )

    if frozenset(entry) != _PROFILE_V2_EXTENDED_KEYS:
        raise ProfileContractError("extended model profile entry has an invalid key set")

    raw_vowel_rules = entry["vowel_rules"]
    if type(raw_vowel_rules) is not dict or frozenset(raw_vowel_rules) != frozenset(SEMANTIC_VOWEL_ORDER):
        raise ProfileContractError("vowel_rules must contain exactly the five semantic vowels")

    parsed_rules: dict[str, LogicalVowelRule] = {}
    for vowel in SEMANTIC_VOWEL_ORDER:
        raw_rule = raw_vowel_rules[vowel]
        if type(raw_rule) is not dict or frozenset(raw_rule) != _VOWEL_RULE_KEYS:
            raise ProfileContractError(f"vowel_rules[{vowel}] has an invalid key set")
        raw_targets = raw_rule["targets"]
        if type(raw_targets) is not list:
            raise ProfileContractError(f"vowel_rules[{vowel}].targets must be a list")
        parsed_targets: list[TargetMorphMapping] = []
        for raw_target in raw_targets:
            if type(raw_target) is not dict or frozenset(raw_target) != _TARGET_MORPH_KEYS:
                raise ProfileContractError(f"vowel_rules[{vowel}].targets entry has an invalid key set")
            parsed_targets.append(
                TargetMorphMapping(
                    name=raw_target["name"],
                    weight=raw_target["weight"],
                )
            )
        parsed_rules[vowel] = LogicalVowelRule(
            enabled=raw_rule["enabled"],
            upper_limit=raw_rule["upper_limit"],
            targets=tuple(parsed_targets),
        )

    raw_target_limits = entry["target_morph_limits"]
    if type(raw_target_limits) is not dict:
        raise ProfileContractError("target_morph_limits must be an object")

    return ExtendedModelProfile(
        id=entry["id"],
        display_name=entry["display_name"],
        morph_upper_limit=entry["morph_upper_limit"],
        generation_overrides=ProfileGenerationOverrides.from_dict(
            entry["generation_overrides"]
        ),
        default_preset_id=entry["default_preset_id"],
        vowel_rules=parsed_rules,
        target_morph_limits=raw_target_limits,
    )


def _extended_profile_to_json_dict(profile: ExtendedModelProfile) -> dict[str, object]:
    vowel_rules_dict: dict[str, object] = {}
    for vowel in SEMANTIC_VOWEL_ORDER:
        rule = profile.vowel_rules[vowel]
        vowel_rules_dict[vowel] = {
            "enabled": rule.enabled,
            "upper_limit": rule.upper_limit,
            "targets": [
                {"name": target.name, "weight": target.weight}
                for target in rule.targets
            ],
        }
    return {
        "profile_kind": "extended",
        "id": profile.id,
        "display_name": profile.display_name,
        "morph_upper_limit": profile.morph_upper_limit,
        "generation_overrides": profile.generation_overrides.to_dict(),
        "default_preset_id": profile.default_preset_id,
        "vowel_rules": vowel_rules_dict,
        "target_morph_limits": dict(profile.target_morph_limits),
    }


def _decode_profiles_document(
    payload: object,
) -> tuple[int, tuple[ModelProfile | ExtendedModelProfile, ...]]:
    if type(payload) is not dict or frozenset(payload) != _PROFILE_ROOT_KEYS:
        raise _ProfileFileError("invalid_schema", "profiles.json root has an invalid key set")
    schema_version = payload["schema_version"]
    if type(schema_version) is not int or schema_version not in (
        PROFILES_SCHEMA_VERSION,
        PROFILES_SCHEMA_VERSION_V2,
    ):
        raise _ProfileFileError("unsupported_schema", "profiles.json schema_version is unsupported")
    entries = payload["user_profiles"]
    if type(entries) is not list:
        raise _ProfileFileError("invalid_schema", "user_profiles must be a list")
    if len(entries) > MAX_USER_PROFILES:
        raise _ProfileFileError("limit_exceeded", "user_profiles exceeds the 100 profile limit")

    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    decoded: list[ModelProfile | ExtendedModelProfile] = []
    for entry in entries:
        try:
            if schema_version == PROFILES_SCHEMA_VERSION:
                profile: ModelProfile | ExtendedModelProfile = ModelProfile.from_dict(entry)
            else:
                if type(entry) is not dict:
                    raise ProfileContractError("profile entry must be an object")
                kind = entry.get("profile_kind")
                if kind == "legacy":
                    if frozenset(entry) != _PROFILE_V2_LEGACY_KEYS:
                        raise ProfileContractError("legacy profile entry has an invalid key set")
                    legacy_dict = {k: v for k, v in entry.items() if k != "profile_kind"}
                    profile = ModelProfile.from_dict(legacy_dict)
                elif kind == "extended":
                    profile = _extended_profile_from_dict(entry)
                else:
                    raise ProfileContractError("profile_kind must be 'legacy' or 'extended'")
        except ProfileContractError as error:
            raise _ProfileFileError("invalid_schema", str(error)) from error
        if profile.id in seen_ids:
            raise _ProfileFileError("duplicate_id", "model profile id is duplicated")
        if profile.display_name in seen_names:
            raise _ProfileFileError("duplicate_display_name", "display name is duplicated")
        seen_ids.add(profile.id)
        seen_names.add(profile.display_name)
        decoded.append(profile)
    return (schema_version, tuple(decoded))


def _decode_user_profiles(payload: object) -> tuple[ModelProfile, ...]:
    schema_version, all_profiles = _decode_profiles_document(payload)
    if schema_version != PROFILES_SCHEMA_VERSION:
        raise _ProfileFileError("unsupported_schema", "profiles.json schema_version is unsupported")
    return tuple(item for item in all_profiles if isinstance(item, ModelProfile))


def _build_document(user_profiles: tuple[ModelProfile, ...]) -> dict[str, object]:
    return {
        "schema_version": PROFILES_SCHEMA_VERSION,
        "user_profiles": [profile.to_json_dict() for profile in user_profiles],
    }


def _build_document_v2(
    all_profiles: tuple[ModelProfile | ExtendedModelProfile, ...],
) -> dict[str, object]:
    serialized: list[dict[str, object]] = []
    for profile in all_profiles:
        if isinstance(profile, ModelProfile):
            entry = {"profile_kind": "legacy", **profile.to_json_dict()}
        else:
            entry = _extended_profile_to_json_dict(profile)
        serialized.append(entry)
    return {
        "schema_version": PROFILES_SCHEMA_VERSION_V2,
        "user_profiles": serialized,
    }


def _serialize_and_verify_v2_bytes(
    all_profiles: tuple[ModelProfile | ExtendedModelProfile, ...],
) -> bytes:
    document = _build_document_v2(all_profiles)
    serialized = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    encoded = serialized.encode("utf-8")
    parsed = _loads_strict_json(encoded.decode("utf-8"))
    verified_schema, verified_profiles = _decode_profiles_document(parsed)
    if verified_schema != PROFILES_SCHEMA_VERSION_V2 or len(verified_profiles) != len(all_profiles):
        raise _ProfileFileError("write_failed", "serialized schema 2 document failed round-trip verification")
    return encoded


def _split_profiles(
    all_profiles: tuple[ModelProfile | ExtendedModelProfile, ...],
) -> tuple[tuple[ModelProfile, ...], tuple[ExtendedModelProfile, ...]]:
    legacy = tuple(item for item in all_profiles if isinstance(item, ModelProfile))
    extended = tuple(item for item in all_profiles if not isinstance(item, ModelProfile))
    return (legacy, extended)


class ModelProfileStore:
    def __init__(
        self,
        settings_path: Path | SettingsStore | None = None,
        *,
        settings_store: SettingsStore | None = None,
        profiles_path: Path | None = None,
    ) -> None:
        if settings_store is not None and settings_path is not None:
            raise ValueError("settings_path and settings_store are mutually exclusive")
        if isinstance(settings_path, SettingsStore):
            settings_store = settings_path
            settings_path = None
        if settings_store is not None:
            resolved_settings_path = settings_store.settings_path
        elif settings_path is not None:
            resolved_settings_path = Path(settings_path)
        else:
            resolved_settings_path = SettingsStore().settings_path

        self._settings_path = Path(resolved_settings_path)
        self._profiles_path = Path(profiles_path) if profiles_path is not None else (
            self._settings_path.parent / PROFILES_FILE_NAME
        )
        self._user_profiles: tuple[ModelProfile, ...] = ()
        self._extended_profiles: tuple[ExtendedModelProfile, ...] = ()
        self._all_profiles: tuple[ModelProfile | ExtendedModelProfile, ...] = ()
        self._schema_version: int = PROFILES_SCHEMA_VERSION
        self._file_exists: bool = False
        self._loaded_sha256: str | None = None
        self._load_completed = False
        self._mutation_available = False
        self._last_error_code: str | None = None
        self._last_error_message: str | None = None
        self._last_load_result: ProfileLoadResult | None = None

    @property
    def settings_path(self) -> Path:
        return self._settings_path

    @property
    def profiles_path(self) -> Path:
        return self._profiles_path

    @property
    def user_profiles(self) -> tuple[ModelProfile, ...]:
        return self._user_profiles

    @property
    def profiles(self) -> tuple[ModelProfile, ...]:
        return self._user_profiles

    @property
    def extended_profiles(self) -> tuple[ExtendedModelProfile, ...]:
        return self._extended_profiles

    @property
    def all_profiles(self) -> tuple[ModelProfile | ExtendedModelProfile, ...]:
        return self._all_profiles

    @property
    def schema_version(self) -> int:
        return self._schema_version

    @property
    def loaded_sha256(self) -> str | None:
        return self._loaded_sha256

    @property
    def load_completed(self) -> bool:
        return self._load_completed

    @property
    def mutation_available(self) -> bool:
        return self._mutation_available

    @property
    def last_error_code(self) -> str | None:
        return self._last_error_code

    @property
    def last_error_message(self) -> str | None:
        return self._last_error_message

    @property
    def last_load_result(self) -> ProfileLoadResult | None:
        return self._last_load_result

    def load(self) -> ProfileLoadResult:
        self._user_profiles = ()
        self._extended_profiles = ()
        self._all_profiles = ()
        self._schema_version = PROFILES_SCHEMA_VERSION
        self._file_exists = False
        self._loaded_sha256 = None
        self._load_completed = True
        self._mutation_available = True
        self._last_error_code = None
        self._last_error_message = None
        file_exists = self._profiles_path.exists()

        if not file_exists:
            return self._set_load_result(
                ProfileLoadResult(
                    user_profiles=(),
                    profiles_path=self._profiles_path,
                    file_exists=False,
                    mutation_available=True,
                    error_code=None,
                    error_message=None,
                    extended_profiles=(),
                    all_profiles=(),
                    schema_version=PROFILES_SCHEMA_VERSION,
                    raw_bytes_sha256=None,
                )
            )

        if not self._profiles_path.is_file():
            return self._load_failure(
                file_exists=True,
                error_code="read_failed",
                error_message="profiles.json is not a regular file",
            )

        raw_sha256: str | None = None
        try:
            raw_bytes = self._profiles_path.read_bytes()
            raw_sha256 = compute_bytes_sha256(raw_bytes)
            raw_text = raw_bytes.decode("utf-8")
            payload = _loads_strict_json(raw_text)
            schema_version, all_profiles = _decode_profiles_document(payload)
        except json.JSONDecodeError as error:
            return self._load_failure(
                file_exists=True,
                error_code="invalid_json",
                error_message=str(error),
                raw_bytes_sha256=raw_sha256,
            )
        except UnicodeError as error:
            return self._load_failure(
                file_exists=True,
                error_code="read_failed",
                error_message=str(error),
                raw_bytes_sha256=raw_sha256,
            )
        except OSError as error:
            return self._load_failure(
                file_exists=True,
                error_code="read_failed",
                error_message=str(error),
                raw_bytes_sha256=raw_sha256,
            )
        except _ProfileFileError as error:
            return self._load_failure(
                file_exists=True,
                error_code=error.error_code,
                error_message=str(error),
                raw_bytes_sha256=raw_sha256,
            )

        legacy_profiles, extended_profiles = _split_profiles(all_profiles)
        self._user_profiles = legacy_profiles
        self._extended_profiles = extended_profiles
        self._all_profiles = all_profiles
        self._schema_version = schema_version
        self._file_exists = True
        self._loaded_sha256 = raw_sha256
        return self._set_load_result(
            ProfileLoadResult(
                user_profiles=legacy_profiles,
                profiles_path=self._profiles_path,
                file_exists=True,
                mutation_available=True,
                error_code=None,
                error_message=None,
                extended_profiles=extended_profiles,
                all_profiles=all_profiles,
                schema_version=schema_version,
                raw_bytes_sha256=raw_sha256,
            )
        )

    def get_profile(self, profile_id: object) -> ModelProfile | None:
        if not self._load_completed:
            raise ProfileContractError("model profile store has not been loaded")
        if type(profile_id) is not str:
            return None
        return next(
            (profile for profile in self._user_profiles if profile.id == profile_id),
            None,
        )

    def get_extended_profile(self, profile_id: object) -> ExtendedModelProfile | None:
        if not self._load_completed:
            raise ProfileContractError("model profile store has not been loaded")
        if type(profile_id) is not str:
            return None
        return next(
            (profile for profile in self._extended_profiles if profile.id == profile_id),
            None,
        )

    def get_any_profile(self, profile_id: object) -> ModelProfile | ExtendedModelProfile | None:
        if not self._load_completed:
            raise ProfileContractError("model profile store has not been loaded")
        if type(profile_id) is not str:
            return None
        return next(
            (profile for profile in self._all_profiles if profile.id == profile_id),
            None,
        )

    def create(
        self,
        display_name: str,
        morph_name_set_id: str,
        morph_upper_limit: float | None,
        generation_overrides: ProfileGenerationOverrides | Mapping[str, Any],
        default_preset_id: str,
        *,
        profile_id: str | None = None,
    ) -> ProfileMutationResult:
        if not self._load_completed:
            return self._mutation_failure("create", "store_not_loaded", "profile store has not been loaded")
        if not self._mutation_available:
            return self._mutation_failure("create", "store_unavailable", self._last_error_message)
        if len(self._all_profiles) >= MAX_USER_PROFILES:
            return self._mutation_failure("create", "limit_exceeded", "user profile limit exceeded")

        candidate_id = str(uuid.uuid4()) if profile_id is None else profile_id
        try:
            profile = ModelProfile(
                id=candidate_id,
                display_name=display_name,
                morph_name_set_id=morph_name_set_id,
                morph_upper_limit=morph_upper_limit,
                generation_overrides=_coerce_overrides(generation_overrides),
                default_preset_id=default_preset_id,
            )
        except ProfileContractError as error:
            return self._mutation_failure("create", "invalid_input", str(error))
        if profile.id in {item.id for item in self._all_profiles}:
            return self._mutation_failure("create", "duplicate_id", "model profile id is duplicated")
        if profile.display_name in {item.display_name for item in self._all_profiles}:
            return self._mutation_failure(
                "create", "duplicate_display_name", "display name is duplicated"
            )
        return self._commit_mutation(
            "create",
            self._all_profiles + (profile,),
            target_schema=self._schema_version,
            use_legacy_v1_writer=(self._schema_version == PROFILES_SCHEMA_VERSION),
        )

    def update(
        self,
        profile_id: str,
        display_name: str,
        morph_name_set_id: str,
        morph_upper_limit: float | None,
        generation_overrides: ProfileGenerationOverrides | Mapping[str, Any],
        default_preset_id: str,
    ) -> ProfileMutationResult:
        if not self._load_completed:
            return self._mutation_failure("update", "store_not_loaded", "profile store has not been loaded")
        if not self._mutation_available:
            return self._mutation_failure("update", "store_unavailable", self._last_error_message)
        try:
            target_id = _validate_profile_id(profile_id)
        except ProfileContractError as error:
            return self._mutation_failure("update", "invalid_input", str(error))
        index = next(
            (
                idx
                for idx, profile in enumerate(self._all_profiles)
                if isinstance(profile, ModelProfile) and profile.id == target_id
            ),
            None,
        )
        if index is None:
            return self._mutation_failure("update", "profile_not_found", "model profile was not found")
        try:
            updated = ModelProfile(
                id=target_id,
                display_name=display_name,
                morph_name_set_id=morph_name_set_id,
                morph_upper_limit=morph_upper_limit,
                generation_overrides=_coerce_overrides(generation_overrides),
                default_preset_id=default_preset_id,
            )
        except ProfileContractError as error:
            return self._mutation_failure("update", "invalid_input", str(error))
        conflicting_names = {
            profile.display_name for profile in self._all_profiles if profile.id != target_id
        }
        if updated.display_name in conflicting_names:
            return self._mutation_failure(
                "update", "duplicate_display_name", "display name is duplicated"
            )
        candidate = list(self._all_profiles)
        candidate[index] = updated
        return self._commit_mutation(
            "update",
            tuple(candidate),
            target_schema=self._schema_version,
            use_legacy_v1_writer=(self._schema_version == PROFILES_SCHEMA_VERSION),
        )

    def delete(self, profile_id: str) -> ProfileMutationResult:
        if not self._load_completed:
            return self._mutation_failure("delete", "store_not_loaded", "profile store has not been loaded")
        if not self._mutation_available:
            return self._mutation_failure("delete", "store_unavailable", self._last_error_message)
        try:
            target_id = _validate_profile_id(profile_id)
        except ProfileContractError as error:
            return self._mutation_failure("delete", "invalid_input", str(error))
        found = any(
            isinstance(profile, ModelProfile) and profile.id == target_id
            for profile in self._all_profiles
        )
        if not found:
            return self._mutation_failure("delete", "profile_not_found", "model profile was not found")
        candidate = tuple(profile for profile in self._all_profiles if profile.id != target_id)
        return self._commit_mutation(
            "delete",
            candidate,
            target_schema=self._schema_version,
            use_legacy_v1_writer=(self._schema_version == PROFILES_SCHEMA_VERSION),
        )

    def create_extended(
        self,
        profile: ExtendedModelProfile,
    ) -> ProfileMutationResult:
        from .extended_model_profiles import ExtendedModelProfile

        if not self._load_completed:
            return self._mutation_failure("create", "store_not_loaded", "profile store has not been loaded")
        if not self._mutation_available:
            return self._mutation_failure("create", "store_unavailable", self._last_error_message)
        if len(self._all_profiles) >= MAX_USER_PROFILES:
            return self._mutation_failure("create", "limit_exceeded", "user profile limit exceeded")
        if not isinstance(profile, ExtendedModelProfile):
            return self._mutation_failure(
                "create", "invalid_input", "profile must be an ExtendedModelProfile"
            )
        if profile.id in {item.id for item in self._all_profiles}:
            return self._mutation_failure("create", "duplicate_id", "model profile id is duplicated")
        if profile.display_name in {item.display_name for item in self._all_profiles}:
            return self._mutation_failure(
                "create", "duplicate_display_name", "display name is duplicated"
            )
        return self._commit_mutation(
            "create",
            self._all_profiles + (profile,),
            target_schema=PROFILES_SCHEMA_VERSION_V2,
            use_legacy_v1_writer=False,
        )

    def update_extended(
        self,
        profile: ExtendedModelProfile,
    ) -> ProfileMutationResult:
        from .extended_model_profiles import ExtendedModelProfile

        if not self._load_completed:
            return self._mutation_failure("update", "store_not_loaded", "profile store has not been loaded")
        if not self._mutation_available:
            return self._mutation_failure("update", "store_unavailable", self._last_error_message)
        if not isinstance(profile, ExtendedModelProfile):
            return self._mutation_failure(
                "update", "invalid_input", "profile must be an ExtendedModelProfile"
            )
        index = next(
            (
                idx
                for idx, item in enumerate(self._all_profiles)
                if isinstance(item, ExtendedModelProfile) and item.id == profile.id
            ),
            None,
        )
        if index is None:
            return self._mutation_failure("update", "profile_not_found", "extended model profile was not found")
        conflicting_names = {
            item.display_name for item in self._all_profiles if item.id != profile.id
        }
        if profile.display_name in conflicting_names:
            return self._mutation_failure(
                "update", "duplicate_display_name", "display name is duplicated"
            )
        candidate = list(self._all_profiles)
        candidate[index] = profile
        return self._commit_mutation(
            "update",
            tuple(candidate),
            target_schema=PROFILES_SCHEMA_VERSION_V2,
            use_legacy_v1_writer=False,
        )

    def delete_extended(self, profile_id: str) -> ProfileMutationResult:
        from .extended_model_profiles import ExtendedModelProfile

        if not self._load_completed:
            return self._mutation_failure("delete", "store_not_loaded", "profile store has not been loaded")
        if not self._mutation_available:
            return self._mutation_failure("delete", "store_unavailable", self._last_error_message)
        try:
            target_id = _validate_profile_id(profile_id)
        except ProfileContractError as error:
            return self._mutation_failure("delete", "invalid_input", str(error))
        found = any(
            isinstance(item, ExtendedModelProfile) and item.id == target_id
            for item in self._all_profiles
        )
        if not found:
            return self._mutation_failure("delete", "profile_not_found", "extended model profile was not found")
        candidate = tuple(item for item in self._all_profiles if item.id != target_id)
        return self._commit_mutation(
            "delete",
            candidate,
            target_schema=self._schema_version,
            use_legacy_v1_writer=False,
        )

    def create_profile(self, *args: Any, **kwargs: Any) -> ProfileMutationResult:
        return self.create(*args, **kwargs)

    def update_profile(self, *args: Any, **kwargs: Any) -> ProfileMutationResult:
        return self.update(*args, **kwargs)

    def delete_profile(self, *args: Any, **kwargs: Any) -> ProfileMutationResult:
        return self.delete(*args, **kwargs)

    def _set_load_result(self, result: ProfileLoadResult) -> ProfileLoadResult:
        self._last_load_result = result
        return result

    def _load_failure(
        self,
        *,
        file_exists: bool,
        error_code: str,
        error_message: str,
        raw_bytes_sha256: str | None = None,
    ) -> ProfileLoadResult:
        self._user_profiles = ()
        self._extended_profiles = ()
        self._all_profiles = ()
        self._schema_version = PROFILES_SCHEMA_VERSION
        self._file_exists = file_exists
        self._loaded_sha256 = raw_bytes_sha256
        self._load_completed = True
        self._mutation_available = False
        self._last_error_code = error_code
        self._last_error_message = error_message
        return self._set_load_result(
            ProfileLoadResult(
                user_profiles=(),
                profiles_path=self._profiles_path,
                file_exists=file_exists,
                mutation_available=False,
                error_code=error_code,
                error_message=error_message,
                extended_profiles=(),
                all_profiles=(),
                schema_version=PROFILES_SCHEMA_VERSION,
                raw_bytes_sha256=raw_bytes_sha256,
            )
        )

    def _mutation_failure(
        self,
        operation: str,
        error_code: str,
        error_message: str | None,
    ) -> ProfileMutationResult:
        return ProfileMutationResult(
            operation=operation,
            succeeded=False,
            user_profiles=self._user_profiles,
            mutation_available=self._mutation_available,
            error_code=error_code,
            error_message=error_message or error_code,
            extended_profiles=self._extended_profiles,
            all_profiles=self._all_profiles,
            schema_version=self._schema_version,
            backup_path=None,
        )

    def _commit_mutation(
        self,
        operation: str,
        candidate_all: tuple[ModelProfile | ExtendedModelProfile, ...],
        *,
        target_schema: int,
        use_legacy_v1_writer: bool,
    ) -> ProfileMutationResult:
        legacy_profiles, extended_profiles = _split_profiles(candidate_all)
        backup_path: Path | None = None

        if use_legacy_v1_writer:
            error = self._write_candidate(legacy_profiles)
            if error is not None:
                error_code, error_message = error
                return self._mutation_failure(operation, error_code, error_message)
            self._file_exists = True
            try:
                self._loaded_sha256 = compute_bytes_sha256(self._profiles_path.read_bytes())
            except OSError:
                self._loaded_sha256 = None
        else:
            try:
                payload_bytes = _serialize_and_verify_v2_bytes(candidate_all)
            except (_ProfileFileError, TypeError, ValueError) as error:
                error_code, error_message = self._mark_unavailable("write_failed", str(error))
                return self._mutation_failure(operation, error_code, error_message)

            if not self._file_exists:
                try:
                    new_sha256 = atomic_create_new_file(
                        self._profiles_path,
                        payload_bytes,
                        temp_prefix="mmd_autoliptool_profiles_",
                    )
                except FileAlreadyExistsError as error:
                    error_code, error_message = self._mark_unavailable(
                        "conflict_reload_required", str(error)
                    )
                    return self._mutation_failure(operation, error_code, error_message)
                except (FileGuardError, OSError) as error:
                    error_code, error_message = self._mark_unavailable("write_failed", str(error))
                    return self._mutation_failure(operation, error_code, error_message)
                self._file_exists = True
                self._loaded_sha256 = new_sha256
            else:
                migration_backup_tag = (
                    "schema1_backup"
                    if (
                        self._schema_version == PROFILES_SCHEMA_VERSION
                        and target_schema == PROFILES_SCHEMA_VERSION_V2
                    )
                    else None
                )
                try:
                    update_result = exclusive_verified_update(
                        self._profiles_path,
                        expected_sha256=self._loaded_sha256,
                        build_new_bytes=lambda _current: payload_bytes,
                        backup_tag=migration_backup_tag,
                    )
                except FileConflictError as error:
                    error_code, error_message = self._mark_unavailable(
                        "conflict_reload_required", str(error)
                    )
                    return self._mutation_failure(operation, error_code, error_message)
                except FileLockedError as error:
                    error_code, error_message = self._mark_unavailable("file_locked", str(error))
                    return self._mutation_failure(operation, error_code, error_message)
                except BackupVerificationError as error:
                    error_code, error_message = self._mark_unavailable("backup_failed", str(error))
                    return self._mutation_failure(operation, error_code, error_message)
                except (FileGuardError, OSError) as error:
                    error_code, error_message = self._mark_unavailable("write_failed", str(error))
                    return self._mutation_failure(operation, error_code, error_message)
                self._loaded_sha256 = update_result.new_sha256
                backup_path = update_result.backup_path

        self._user_profiles = legacy_profiles
        self._extended_profiles = extended_profiles
        self._all_profiles = candidate_all
        self._schema_version = target_schema
        self._last_error_code = None
        self._last_error_message = None
        return ProfileMutationResult(
            operation=operation,
            succeeded=True,
            user_profiles=legacy_profiles,
            mutation_available=True,
            error_code=None,
            error_message=None,
            extended_profiles=extended_profiles,
            all_profiles=candidate_all,
            schema_version=target_schema,
            backup_path=backup_path,
        )

    def _write_candidate(
        self,
        candidate: tuple[ModelProfile, ...],
    ) -> tuple[str, str] | None:
        temp_path: Path | None = None
        try:
            self._profiles_path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                "w",
                encoding="utf-8",
                delete=False,
                dir=str(self._profiles_path.parent),
                prefix="mmd_autoliptool_profiles_",
                suffix=".tmp",
            ) as handle:
                temp_path = Path(handle.name)
                json.dump(_build_document(candidate), handle, ensure_ascii=False, indent=2)
                handle.write("\n")
        except (OSError, TypeError, ValueError) as error:
            self._cleanup_temp(temp_path)
            return self._mark_unavailable("write_failed", str(error))

        try:
            os.replace(temp_path, self._profiles_path)
        except OSError as error:
            self._cleanup_temp(temp_path)
            return self._mark_unavailable("replace_failed", str(error))

        self._last_error_code = None
        self._last_error_message = None
        return None

    def _mark_unavailable(self, error_code: str, error_message: str) -> tuple[str, str]:
        self._mutation_available = False
        self._last_error_code = error_code
        self._last_error_message = error_message or error_code
        return (error_code, self._last_error_message)

    @staticmethod
    def _cleanup_temp(temp_path: Path | None) -> None:
        if temp_path is None:
            return
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


ModelProfileStoreError = ProfileContractError
ProfileStore = ModelProfileStore


__all__ = [
    "MAX_USER_PROFILES",
    "ModelProfile",
    "ModelProfileError",
    "ModelProfileStore",
    "ModelProfileStoreError",
    "PROFILES_FILE_NAME",
    "PROFILES_SCHEMA_VERSION",
    "PROFILES_SCHEMA_VERSION_V2",
    "ProfileContractError",
    "ProfileGenerationOverrides",
    "ProfileLoadResult",
    "ProfileMutationResult",
    "ProfileStore",
]
