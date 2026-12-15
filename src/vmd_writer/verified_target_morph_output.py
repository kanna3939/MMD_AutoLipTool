from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import math
from pathlib import Path
import struct

from src.core.final_morph_shadow import (
    ShadowComparisonError,
    WireReadbackPoint,
    compare_wire_readback,
    read_morph_vmd,
)
from src.core.target_morph_projection import (
    TargetMorphProjection,
    TargetMorphWirePoint,
)
from src.vmd_writer.writer import MAX_MORPH_FRAMES


_VMD_HEADER = b"Vocaloid Motion Data 0002".ljust(30, b"\0")
_NEGATIVE_ZERO_BYTES = b"\x00\x00\x00\x80"


class VerifiedTargetMorphOutputError(ValueError):
    """Raised when multi-target verified VMD wire output cannot be written or proven."""


@dataclass(frozen=True, slots=True)
class VerifiedTargetMorphVmdEvidence:
    path: Path
    file_size_bytes: int
    file_sha256: str
    file_identity: tuple[int | None, int | None, int | None, int]
    model_name: str
    logical_identity_digest: str
    profile_snapshot_digest: str
    projection_digest: str
    binding_digest: str
    owned_target_morphs: tuple[str, ...]
    record_count: int
    closure_verified: bool


def _fixed_shift_jis(value: str, width: int, field_name: str) -> bytes:
    if type(value) is not str or not value or any(
        ord(character) < 0x20 or ord(character) == 0x7F for character in value
    ):
        raise VerifiedTargetMorphOutputError(f"{field_name} is invalid")
    try:
        encoded = value.encode("shift_jis", errors="strict")
    except UnicodeEncodeError as error:
        raise VerifiedTargetMorphOutputError(
            f"{field_name} cannot be encoded as Shift-JIS"
        ) from error
    if not encoded or len(encoded) > width or b"\0" in encoded:
        raise VerifiedTargetMorphOutputError(
            f"{field_name} exceeds its fixed VMD field"
        )
    return encoded.ljust(width, b"\0")


def _encode_target_morph_name(value: str) -> bytes:
    if type(value) is not str or not value or any(
        ord(character) < 0x20 or ord(character) == 0x7F for character in value
    ):
        raise VerifiedTargetMorphOutputError("morph name is invalid")
    try:
        encoded = value.encode("shift_jis", errors="strict")
    except UnicodeEncodeError as error:
        raise VerifiedTargetMorphOutputError(
            "morph name cannot be encoded as Shift-JIS"
        ) from error
    if not encoded or len(encoded) > 15 or b"\0" in encoded:
        raise VerifiedTargetMorphOutputError(
            "morph name exceeds its fixed VMD field"
        )
    return encoded


def _validated_rows(
    projection: TargetMorphProjection,
) -> tuple[tuple[TargetMorphWirePoint, bytes, bytes], ...]:
    if not isinstance(projection, TargetMorphProjection):
        raise VerifiedTargetMorphOutputError("projection must be TargetMorphProjection")
    wire_points = projection.wire_points
    if not isinstance(wire_points, tuple):
        raise VerifiedTargetMorphOutputError("projection.wire_points must be a tuple")
    if len(wire_points) > MAX_MORPH_FRAMES:
        raise VerifiedTargetMorphOutputError(
            "wire point count exceeds the VMD frame limit"
        )

    rows: list[tuple[TargetMorphWirePoint, bytes, bytes]] = []
    previous_key: tuple[bytes, int] | None = None
    for index, point in enumerate(wire_points):
        if not isinstance(point, TargetMorphWirePoint):
            raise VerifiedTargetMorphOutputError(f"wire point {index} is invalid")
        if (
            isinstance(point.frame_no, bool)
            or not isinstance(point.frame_no, int)
            or point.frame_no < 0
            or point.frame_no > 0xFFFFFFFF
        ):
            raise VerifiedTargetMorphOutputError(
                f"wire point {index} has an invalid frame"
            )
        encoded_name = _encode_target_morph_name(point.target_morph_name)
        name_field = encoded_name.ljust(15, b"\0")
        order_key = (encoded_name, point.frame_no)
        if previous_key is not None and order_key <= previous_key:
            raise VerifiedTargetMorphOutputError(
                "wire points are not in strict canonical (shift_jis, frame_no) order"
            )
        previous_key = order_key

        try:
            raw = bytes.fromhex(point.binary32_hex)
        except (TypeError, ValueError) as error:
            raise VerifiedTargetMorphOutputError(
                f"wire point {index} has invalid binary32 bytes"
            ) from error
        if len(raw) != 4 or raw.hex() != point.binary32_hex:
            raise VerifiedTargetMorphOutputError(
                f"wire point {index} has non-canonical binary32 bytes"
            )
        if raw == _NEGATIVE_ZERO_BYTES:
            raise VerifiedTargetMorphOutputError(
                f"wire point {index} uses forbidden negative zero (-0.0)"
            )
        value = struct.unpack("<f", raw)[0]
        if not math.isfinite(value) or value < 0.0 or value != point.binary32_value:
            raise VerifiedTargetMorphOutputError(
                f"wire point {index} has an invalid binary32 value"
            )
        if value == 0.0 and raw != b"\x00\x00\x00\x00":
            raise VerifiedTargetMorphOutputError(
                f"wire point {index} uses non-canonical zero bytes"
            )
        rows.append((point, name_field, raw))
    return tuple(rows)


def write_verified_target_morph_vmd(
    output_path: str | Path,
    projection: TargetMorphProjection,
    *,
    model_name: str,
) -> Path:
    """Write validated multi-target binary32 wire records without re-quantizing them."""
    rows = _validated_rows(projection)
    model_field = _fixed_shift_jis(model_name, 20, "model name")
    output = Path(output_path)
    with output.open("wb") as stream:
        stream.write(_VMD_HEADER)
        stream.write(model_field)
        stream.write(struct.pack("<I", 0))
        stream.write(struct.pack("<I", len(rows)))
        for point, name_field, value_bytes in rows:
            stream.write(name_field)
            stream.write(struct.pack("<I", point.frame_no))
            stream.write(value_bytes)
        stream.write(struct.pack("<IIII", 0, 0, 0, 0))
    return output


def _stat_identity(path: Path) -> tuple[int | None, int | None, int | None, int]:
    file_stat = path.stat()
    return (
        getattr(file_stat, "st_dev", None),
        getattr(file_stat, "st_ino", None),
        getattr(file_stat, "st_mtime_ns", None),
        int(file_stat.st_size),
    )


def _wire_curve_fraction_at(
    frames: tuple[int, ...],
    values: tuple[Fraction, ...],
    frame: int,
) -> Fraction:
    if not frames:
        return Fraction(0)
    if frame < frames[0]:
        return Fraction(0)
    if frame == frames[0]:
        return values[0]
    if frame >= frames[-1]:
        return values[-1]
    index = bisect_right(frames, frame) - 1
    left_frame = frames[index]
    if frame == left_frame:
        return values[index]
    right_frame = frames[index + 1]
    left_value = values[index]
    right_value = values[index + 1]
    ratio = Fraction(frame - left_frame, right_frame - left_frame)
    return left_value + (right_value - left_value) * ratio


def _verify_target_morph_wire_closure(
    actual_points: tuple[WireReadbackPoint, ...],
    projection: TargetMorphProjection,
) -> None:
    points_by_morph: dict[str, list[WireReadbackPoint]] = {}
    for point in actual_points:
        points_by_morph.setdefault(point.morph_name, []).append(point)

    owned_set = set(projection.owned_target_morphs)
    if any(morph_name not in owned_set for morph_name in points_by_morph):
        raise VerifiedTargetMorphOutputError(
            "VMD readback contains target morph outside owned_target_morphs"
        )

    zero = Fraction(0)
    domain_end = projection.domain_end_frame
    terminal_frame = projection.terminal_frame
    silence_ranges = projection.global_silence_core_ranges

    for morph_name in projection.owned_target_morphs:
        curve_points = tuple(points_by_morph.get(morph_name, ()))
        frames = tuple(pt.frame_no for pt in curve_points)
        values = tuple(Fraction.from_float(pt.value) for pt in curve_points)

        if _wire_curve_fraction_at(frames, values, domain_end) != zero:
            raise VerifiedTargetMorphOutputError(
                f"target morph {morph_name!r} is non-zero at domain_end_frame {domain_end}"
            )
        if terminal_frame is not None:
            if _wire_curve_fraction_at(frames, values, terminal_frame) != zero:
                raise VerifiedTargetMorphOutputError(
                    f"target morph {morph_name!r} is non-zero at terminal_frame {terminal_frame}"
                )
        for silence_range in silence_ranges:
            start = silence_range.start_frame
            end = silence_range.end_frame
            if (
                _wire_curve_fraction_at(frames, values, start) != zero
                or _wire_curve_fraction_at(frames, values, end) != zero
            ):
                raise VerifiedTargetMorphOutputError(
                    f"target morph {morph_name!r} is non-zero at silence core boundary [{start}, {end}]"
                )
            for pt in curve_points:
                if start <= pt.frame_no <= end and pt.value_bytes != b"\x00\x00\x00\x00":
                    raise VerifiedTargetMorphOutputError(
                        f"target morph {morph_name!r} is non-zero inside silence core [{start}, {end}]"
                    )


def validate_verified_target_morph_readback(
    output_path: str | Path,
    binding: object,
    *,
    model_name: str,
) -> VerifiedTargetMorphVmdEvidence:
    """Independently decode a written multi-target VMD and prove wire/closure fidelity."""
    from src.core.final_output_projection import ExtendedTargetOutputBinding

    if not isinstance(binding, ExtendedTargetOutputBinding):
        raise VerifiedTargetMorphOutputError(
            "binding must be ExtendedTargetOutputBinding"
        )
    projection = binding.projection
    rows = _validated_rows(projection)
    _fixed_shift_jis(model_name, 20, "model name")

    try:
        path = Path(output_path).resolve(strict=True)
        identity_before = _stat_identity(path)
        payload = path.read_bytes()
        identity_after = _stat_identity(path)
    except OSError as error:
        raise VerifiedTargetMorphOutputError(
            "verified target morph VMD could not be read back"
        ) from error
    if identity_before != identity_after or len(payload) != identity_after[3]:
        raise VerifiedTargetMorphOutputError(
            "verified target morph VMD changed during independent readback"
        )

    try:
        decoded_model, actual_points = read_morph_vmd(payload)
    except ShadowComparisonError as error:
        raise VerifiedTargetMorphOutputError(str(error)) from error

    if decoded_model != model_name:
        raise VerifiedTargetMorphOutputError(
            "VMD readback model name differs from expected model_name"
        )
    if len(actual_points) > MAX_MORPH_FRAMES:
        raise VerifiedTargetMorphOutputError(
            "VMD readback record count exceeds MAX_MORPH_FRAMES"
        )

    previous_key: tuple[bytes, int] | None = None
    for index, point in enumerate(actual_points):
        if point.value_bytes == _NEGATIVE_ZERO_BYTES:
            raise VerifiedTargetMorphOutputError(
                f"VMD readback record {index} contains forbidden negative zero (-0.0)"
            )
        if point.value == 0.0 and point.value_bytes != b"\x00\x00\x00\x00":
            raise VerifiedTargetMorphOutputError(
                f"VMD readback record {index} contains non-canonical zero bytes"
            )
        encoded_name = _encode_target_morph_name(point.morph_name)
        order_key = (encoded_name, point.frame_no)
        if previous_key is not None and order_key <= previous_key:
            raise VerifiedTargetMorphOutputError(
                "VMD readback records are not in strict canonical order"
            )
        previous_key = order_key

    expected_rows = tuple(
        (point.frame_no, point.target_morph_name, value_bytes)
        for point, _name_field, value_bytes in rows
    )
    comparison = compare_wire_readback(expected_rows, actual_points)
    if not comparison["equal"]:
        raise VerifiedTargetMorphOutputError(
            "VMD readback records differ from expected TargetMorphProjection wire points"
        )

    _verify_target_morph_wire_closure(actual_points, projection)

    return VerifiedTargetMorphVmdEvidence(
        path=path,
        file_size_bytes=len(payload),
        file_sha256=hashlib.sha256(payload).hexdigest(),
        file_identity=identity_after,
        model_name=decoded_model,
        logical_identity_digest=binding.logical_identity_digest,
        profile_snapshot_digest=binding.profile_snapshot.digest,
        projection_digest=projection.projection_digest,
        binding_digest=binding.binding_digest,
        owned_target_morphs=projection.owned_target_morphs,
        record_count=len(actual_points),
        closure_verified=True,
    )


def verify_target_morph_evidence_unchanged(
    evidence: VerifiedTargetMorphVmdEvidence,
) -> bool:
    """Confirm that the verified multi-target VMD on disk still matches its evidence."""
    if not isinstance(evidence, VerifiedTargetMorphVmdEvidence):
        return False
    try:
        path = evidence.path.resolve(strict=True)
        identity_before = _stat_identity(path)
        payload = path.read_bytes()
        identity_after = _stat_identity(path)
    except OSError:
        return False
    if identity_before != identity_after or identity_after != evidence.file_identity:
        return False
    if len(payload) != evidence.file_size_bytes:
        return False
    return hashlib.sha256(payload).hexdigest() == evidence.file_sha256


__all__ = [
    "VerifiedTargetMorphOutputError",
    "VerifiedTargetMorphVmdEvidence",
    "validate_verified_target_morph_readback",
    "verify_target_morph_evidence_unchanged",
    "write_verified_target_morph_vmd",
]
