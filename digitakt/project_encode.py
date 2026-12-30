"""In-memory encoder for a saved Mk1 build 0089 project, without MIDI or file I/O."""

import struct
import zlib

from . import project_payload


def _extension(out: bytearray, length: int) -> None:
    if length >= 15:
        count, rest = divmod(length - 15, 255)
        out.extend(b"\xff" * count)
        out.append(rest)  # Mandatory even when the remainder is zero.


def _compress_block(block: bytes) -> bytes:
    """Greedy raw LZ4. Independent matches are valid in the Mk1's dependent stream.

    https://github.com/lz4/lz4/blob/dev/doc/lz4_Block_format.md
    """
    out = bytearray()
    seen: dict[bytes, int] = {}
    anchor = pos = 0
    # Leave five final literals and start the last match at least 12 bytes before EOF.
    limit = len(block) - 5
    while pos <= len(block) - 12:
        key = block[pos : pos + 4]
        previous = seen.get(key)
        seen[key] = pos
        if previous is None:
            pos += 1
            continue

        distance = pos - previous  # Fits in 16 bits within a 32 KiB block.
        end = pos + 4
        while end + 64 <= limit and block[end : end + 64] == block[end - distance : end - distance + 64]:
            end += 64
        while end < limit and block[end] == block[end - distance]:
            end += 1

        literals = pos - anchor
        match = end - pos - 4
        out.append((min(literals, 15) << 4) | min(match, 15))
        _extension(out, literals)
        out.extend(block[anchor:pos])
        out.extend(struct.pack("<H", distance))
        _extension(out, match)
        anchor = pos = end

    tail = len(block) - anchor
    out.append(min(tail, 15) << 4)
    _extension(out, tail)
    out.extend(block[anchor:])
    return bytes(out)


def encode_saved(raw: bytes, number: int) -> bytes:
    """Wrap a full expanded image at project number 1–128 and verify every byte."""
    if type(number) is not int or not 1 <= number <= 128:
        raise ValueError("Expected project number 1–128.")
    if not isinstance(raw, bytes) or len(raw) != project_payload._EXPANDED:
        raise ValueError("Invalid expanded Mk1 project size or type.")
    if raw[:8] != bytes.fromhex("beefbace0000000e") or raw[-4:] != bytes.fromhex("bacef00c"):
        raise ValueError("Unexpected Mk1 project boundaries.")

    header = bytearray(project_payload._HEADER)
    header[9:13] = b"0089"
    header[24] = number - 1
    data = bytearray()
    size = project_payload._BLOCK
    for start in range(0, len(raw), size):
        compressed = _compress_block(raw[start : start + size])
        data.extend(struct.pack(">I", len(compressed)))
        data.extend(compressed)
    data.extend(bytes(4))
    trailer = struct.pack(">III", zlib.crc32(data, 0xFFFFFFFF), len(data), 0xAAA1DAAA)
    payload = bytes(header + data + trailer)
    if project_payload.decode_saved(payload, number) != raw:
        raise ValueError("Saved Mk1 project failed byte-for-byte round-trip.")
    return payload
