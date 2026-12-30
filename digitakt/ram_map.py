"""Reconcile a supplied VIEW RAM inventory and preview PatternKit changes in memory."""

import re
import unicodedata

from . import pattern_builder as pb
from .patterns import decode_pattern


def _number(value: int) -> int:
    if type(value) is not int or not 1 <= value < pb.NUM_SAMPLES:
        raise ValueError("Expected a VIEW RAM number from 1 to 127.")
    return value


def wav_stem(name: str) -> str:
    """Keep the stem case-sensitive while accepting the optional WAV extension."""
    return unicodedata.normalize("NFC", re.sub(r"(?i)\.wav\Z", "", name))


def match_ram(expected: list[dict], observed: list[dict]) -> dict[int, int]:
    """Map planned numbers from check_samples to observed numbers by literal filename.

    The observed file may omit the WAV suffix. A name match does not verify the
    contents of a sample on the instrument. No audio or hardware is accessed here.
    """
    if not isinstance(expected, list) or not 1 <= len(expected) < pb.NUM_SAMPLES:
        raise ValueError("Expected a nonempty Mk1 sample plan.")
    if not isinstance(observed, list) or len(observed) != len(expected):
        raise ValueError("VIEW RAM must contain exactly the planned samples.")

    names = {}
    planned = set()
    for row in expected:
        if not isinstance(row, dict) or row.keys() != {"number", "file", "frames", "sha256"}:
            raise ValueError("Expected sample rows from check_samples.")
        number, name = _number(row["number"]), row["file"]
        if not isinstance(name, str) or not re.fullmatch(rf"{number:03} [^/\\:\x00-\x1f]+\.(?i:wav)", name):
            raise ValueError(f"Expected a numbered WAV filename for sample {number:03}.")
        if type(row["frames"]) is not int or row["frames"] <= 0:
            raise ValueError(f"Invalid frame count for {name}.")
        if not isinstance(row["sha256"], str) or not re.fullmatch(r"[a-fA-F0-9]{64}", row["sha256"]):
            raise ValueError(f"Invalid WAV SHA256 for {name}.")
        if number in planned or wav_stem(name) in names:
            raise ValueError(f"Ambiguous planned sample {number:03}.")
        planned.add(number)
        names[wav_stem(name)] = number

    mapping = {}
    occupied = set()
    for row in observed:
        if not isinstance(row, dict) or row.keys() != {"number", "file"}:
            raise ValueError("Each VIEW RAM row must contain only number and file.")
        number, name = _number(row["number"]), row["file"]
        if not isinstance(name, str) or wav_stem(name) not in names:
            raise ValueError(f"Unrecognized VIEW RAM filename at {number:03}.")
        source = names[wav_stem(name)]
        if source in mapping or number in occupied:
            raise ValueError(f"Duplicate VIEW RAM name or number at {number:03}.")
        mapping[source] = number
        occupied.add(number)
    return dict(sorted(mapping.items()))


def remap_decoded(packet: bytes, raw: bytearray, offsets: dict[int, int], mapping: dict[int, int]) -> bytes:
    """Use the unmodified raw data and SAMP offsets returned by decode_pattern(packet)."""
    if not isinstance(mapping, dict) or len(mapping) >= pb.NUM_SAMPLES:
        raise ValueError("Expected a VIEW RAM number mapping.")
    targets = {_number(old): _number(new) for old, new in mapping.items()}
    if len(set(targets.values())) != len(targets):
        raise ValueError("VIEW RAM destinations must be unique.")
    targets[0] = 0  # OFF, including explicit OFF locks.

    # All SAMP values fit in seven bits. The packed frame may therefore change
    # only at the corresponding data bytes and the two checksum bytes. Compare
    # an independent wire-level edit with the normally re-encoded PatternKit.
    edited = raw.copy()
    allowed = bytearray(packet)
    for pos, original in offsets.items():
        if original not in targets:
            raise ValueError(f"Missing VIEW RAM mapping for sample {original:03}.")
        group, index = divmod(pos, 7)
        wire = 10 + 8 * group + 1 + index
        if raw[pos] != original or packet[wire] != original:
            raise ValueError("SAMP offsets do not match the source packet.")
        edited[pos] = allowed[wire] = targets[original]
    allowed[-5:-3] = pb.build_uint14be(sum(allowed[10:-5]) & 0x3FFF)
    result = pb.wrap_sysex(edited, packet[9])
    if result != allowed:
        raise ValueError("Unexpected change outside SAMP assignments and Sample Locks.")
    return result


def remap_packet(packet: bytes, mapping: dict[int, int]) -> bytes:
    """Return one verified Mk1 v9 PatternKit with new sample numbers, without any I/O."""
    raw, _, offsets = decode_pattern(packet)
    return remap_decoded(packet, raw, offsets, mapping)
