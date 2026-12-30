"""Read Mk1 project data, builds 0088 (Transfer archive) and 0089 (saved USB project).

The container is a stream of dependent raw LZ4 blocks, not one .syx or an LZ4 frame.
Layout references: https://github.com/Mazuzel/tontonMediaPlayer/blob/main/tontonLiveMachine/doc/elektron-retro-ingenierie.md
and https://github.com/NoiseAndMatter/DNX/blob/main/packages/core/src/project/checksum.ts
Offsets and checks below apply only to the observed Digitakt layout. No writer.
"""

import struct
import zlib
from collections import defaultdict

from . import pattern_builder as pb
from .pattern_fx import inspect_shared
from .patterns import decode_pattern

_HEADER = bytes.fromhex("ac11d303020004000830303838000000010000000e0000000300372a04010c")
_EXPANDED = 3_615_236
_BLOCK = 32_768
_PATTERN = 512
_KIT = _PATTERN + 128 * pb.PATTERN_SIZEOF[9]
_POOL = 3_560_518  # entry zero is OFF. Each 16-byte row starts with a flag and local reference.


def _expand(block: bytes, result: bytearray, end: int) -> None:
    pos = 0

    def length(n: int) -> int:
        nonlocal pos
        if n == 15:
            while pos < len(block):
                extra = block[pos]
                pos += 1
                n += extra
                if extra < 255:
                    break
            else:
                raise ValueError("Truncated LZ4 length.")
        return n

    while pos < len(block):
        token = block[pos]
        pos += 1
        literals = length(token >> 4)
        if pos + literals > len(block) or len(result) + literals > end:
            raise ValueError("LZ4 literal overrun.")
        result.extend(block[pos : pos + literals])
        pos += literals
        if pos == len(block):
            return
        if pos + 2 > len(block):
            raise ValueError("Truncated LZ4 match offset.")
        offset = int.from_bytes(block[pos : pos + 2], "little")
        pos += 2
        n = length(token & 15) + 4
        if offset == 0 or offset > len(result) or len(result) + n > end:
            raise ValueError("Invalid LZ4 match.")
        start = len(result) - offset
        # A match may reference prior blocks or overlap its own output.
        chunk = result[start : start + min(offset, n)]
        result.extend((chunk * ((n + len(chunk) - 1) // len(chunk)))[:n])
    raise ValueError("Missing final LZ4 literal sequence.")


def decode_blocks(data: bytes, expected: int) -> bytes:
    """Bound both compressed and expanded bytes, preserving history between blocks."""
    if type(expected) is not int or not 1 <= expected <= _EXPANDED or not isinstance(data, bytes):
        raise ValueError("Invalid project stream size.")
    result = bytearray()
    pos = 0
    while len(result) < expected:
        n = int.from_bytes(data[pos : pos + 4], "big")
        pos += 4
        if not 0 < n <= _BLOCK + _BLOCK // 255 + 16 or pos + n > len(data):
            raise ValueError("Truncated or oversized LZ4 block.")
        end = min(expected, len(result) + _BLOCK)
        _expand(data[pos : pos + n], result, end)
        if len(result) != end:
            raise ValueError("Wrong expanded block length.")
        pos += n
    if len(data) != pos + 4 or data[pos:] != bytes(4):
        raise ValueError("Missing or misplaced project terminator.")
    return bytes(result)


def _references(raw: bytes, samples: list[dict]) -> tuple[dict, dict]:
    """Candidates are metadata matches only. Repeated numbers and unbundled samples are common."""
    numbers = defaultdict(list)
    occupied = {}
    for number in range(1, 128):
        flag, sample_hash, length = struct.unpack_from(">III", raw, _POOL + 16 * number)
        if (flag, sample_hash, length) == (0xFFFFFFFF, 0, 0):
            continue
        if sample_hash and length > 16:
            numbers[sample_hash, length].append(number)
            occupied[number] = (sample_hash, length)
    matches = []
    matched = set()
    for item in samples:
        # Observed in the 0088 payload: internal length = manifest FileSize + 16.
        key = int(item["hash"]), item["size"] + 16
        candidates = numbers.get(key, [])
        matched.update(candidates)
        matches.append({"filename": item["filename"], "candidate_numbers": candidates})
    return {
        "sample_links": matches,
        "unmatched_numbers": sorted(occupied.keys() - matched),
        "sample_content_verified": False,
    }, occupied


def decode_blocks_checked(payload: bytes) -> bytes:
    """Validate the CRC and length after the caller has checked the exact status-specific header."""
    if len(payload) < len(_HEADER) + 16:
        raise ValueError("Truncated project stream.")
    data = payload[len(_HEADER) : -12]
    if struct.unpack_from(">III", payload, len(payload) - 12) != (zlib.crc32(data, 0xFFFFFFFF), len(data), 0xAAA1DAAA):
        raise ValueError("Project CRC, stored length or terminator differs.")
    return decode_blocks(data, _EXPANDED)


def _decode_checked(payload: bytes) -> bytes:
    raw = decode_blocks_checked(payload)
    if raw[:8] != bytes.fromhex("beefbace0000000e") or raw[-4:] != bytes.fromhex("bacef00c"):
        raise ValueError("Unexpected Mk1 project boundaries.")
    return raw


def decode_saved(payload: bytes, number: int) -> bytes:
    """Only decode the saved 1.51A / 0089 project at the independently resolved address."""
    if type(number) is not int or not 1 <= number <= 128:
        raise ValueError("Expected project number 1–128.")
    header = bytearray(_HEADER)
    header[9:13] = b"0089"
    header[24] = number - 1
    if not isinstance(payload, bytes) or not 47 <= len(payload) <= 4194304 or not payload.startswith(header):
        raise ValueError("Unexpected Mk1 build 0089 header or saved project number.")
    return _decode_checked(payload)


def inspect_payload(payload: bytes, samples: list[dict]) -> dict:
    """Check envelope, block sizes, v9 structure and references. No rendering, extraction or sends."""
    if not isinstance(payload, bytes) or len(payload) < 47 or not payload.startswith(_HEADER):
        raise ValueError("Only the Mk1 OS 1.51 build 0088 project header is supported.")
    raw = _decode_checked(payload)
    links, occupied = _references(raw, samples)
    referenced = set()
    matching = mismatches = 0
    fx = set()
    for index in range(128):
        start = _PATTERN + index * pb.PATTERN_SIZEOF[9]
        kit = _KIT + index * pb.KIT_SIZEOF[9]
        combined = raw[start : start + pb.PATTERN_SIZEOF[9]] + raw[kit : kit + pb.KIT_SIZEOF[9]]
        if combined[pb.PATTERN_KIT_INDEX[9]] != index:
            raise ValueError("Unexpected kit index in project.")
        decoded, _, offsets = decode_pattern(pb.wrap_sysex(combined, index))
        if combined != decoded:
            raise ValueError("Project PatternKit did not round-trip.")
        fx.add(tuple(inspect_shared(combined)["values"].values()))
        referenced.update(offsets.values())
        for track in range(8):
            sound = kit + pb.KIT_TRACK_SOUNDS[9] + track * pb.SOUND_SIZEOF[2]
            number = raw[sound + pb.SOUND_SAMPLE_SLOT[2]]
            pair = struct.unpack_from(">II", raw, sound + 136)
            if pair != (0, 0):
                if occupied.get(number) == pair:
                    matching += 1
                else:
                    mismatches += 1
    return {
        "build": "0088",
        "expanded_bytes": len(raw),
        "lz4_blocks": (len(raw) + _BLOCK - 1) // _BLOCK,
        "project_crc_verified": True,
        "pattern_kit_pairs": 128,
        "pattern_kit_version": 9,
        "distinct_shared_fx_settings": len(fx),
        "matching_sound_references": matching,
        "conflicting_sound_references": mismatches,
        "numbers_without_pool_entry": sorted(referenced - {0} - occupied.keys()),
        **links,
        "limitations": (
            "Candidate VIEW RAM numbers use the stored hash and length relationship observed on build 0088. "
            "Missing bundled WAVs may include factory content. Stored references alone do not prove audio, "
            "SONG MODE, project compatibility or instrument state."
        ),
    }
