"""Synthetic, in-memory vectors for the Mk1 OS 1.51 Transfer payload."""

import struct
import zlib
from unittest.mock import Mock

import pytest

from digitakt import project_payload as payload

BLOCK = 32_768
PROJECT = 3_615_236
HEADER = bytes.fromhex("ac11d303020004000830303838000000010000000e0000000300372a04010c")
SAMPLES = [{"hash": "123", "size": 160, "filename": "Samples/T.wav"}]


def stream(*blocks):
    return b"".join(struct.pack(">I", len(block)) + block for block in blocks) + bytes(4)


def extension(length):
    return b"\xff" * (length // 255) + bytes([length % 255])


def literals(raw):
    return bytes([min(15, len(raw)) << 4]) + (extension(len(raw) - 15) if len(raw) >= 15 else b"") + raw


def repeat_block(size):
    # One literal, a distance-one match, then the five terminal literal bytes.
    return b"\x1f#\x01\x00" + extension(size - 1 - 19 - 5) + b"\x50#####"


def envelope(data):
    return HEADER + data + struct.pack(">III", zlib.crc32(data, 0xFFFFFFFF), len(data), 0xAAA1DAAA)


@pytest.mark.parametrize("size", [1, 14, 15, 269, 270, BLOCK])
def test_literal_length_extensions_and_big_endian_framing(size):
    expected = (bytes(range(256)) * 128)[:size]
    decoded = payload.decode_blocks(stream(literals(expected)), size)
    assert isinstance(decoded, bytes) and decoded == expected


def test_overlapping_match_with_extended_length():
    # Three literal bytes, then 19 + 2 bytes copied at distance three.
    block = b"\x3fabc\x03\x00\x02\x50final"
    assert payload.decode_blocks(stream(block), 29) == b"abc" * 8 + b"final"


def test_missing_final_literal_sequence_even_if_match_fills_output():
    # One literal and a distance-one match yielding eight more bytes.
    with pytest.raises(ValueError):
        payload.decode_blocks(stream(b"\x14x\x01\x00"), 9)


def test_little_endian_match_offset_into_previous_block():
    prior = bytes(range(256)) * 128
    data = stream(literals(prior), b"\x04\x2c\x01\x50final")
    assert payload.decode_blocks(data, BLOCK + 13) == prior + prior[-300:-292] + b"final"


def test_match_can_reach_two_blocks_back():
    first = bytes(range(256)) * 128
    second = b"!" * BLOCK
    data = stream(literals(first), literals(second), b"\x04\xff\xff\x50final")
    assert payload.decode_blocks(data, 2 * BLOCK + 13) == first + second + first[1:9] + b"final"


def test_exact_project_limit_with_short_final_block():
    count, tail = divmod(PROJECT, BLOCK)
    data = stream(*([repeat_block(BLOCK)] * count), repeat_block(tail))
    assert payload.decode_blocks(data, PROJECT) == b"#" * PROJECT
    oversized = stream(*([repeat_block(BLOCK)] * count), repeat_block(tail + 1))
    with pytest.raises(ValueError):
        payload.decode_blocks(oversized, PROJECT + 1)


@pytest.mark.parametrize(
    "data,expected",
    [
        (b"", 1),
        (bytes(4), 0),
        (bytes(4), 1),
        (b"\xff\xff\xff\xff", 1),
        (stream(b"\x10a")[:-4], 1),
        (stream(b"\x10a")[:-1], 1),
        (stream(b"\x10a") + bytes(4), 1),
        (stream(b"\x10a") + b"trailer", 1),
        (stream(b"\x10a"), 2),
        (stream(b"\x20ab"), 1),
        (stream(b"\x10a", b"\x10b"), 2),
        (stream(repeat_block(BLOCK + 1)), BLOCK + 1),
        (stream(repeat_block(BLOCK), b"\x10a"), BLOCK),
    ],
)
def test_bad_stream_boundaries(data, expected):
    with pytest.raises(ValueError):
        payload.decode_blocks(data, expected)


@pytest.mark.parametrize(
    "block",
    [
        b"\xf0\xff",  # unfinished extended literal length
        b"\x30ab",  # truncated literals
        b"\x10x\x01",  # truncated match offset
        b"\x14x\x00\x00\x50final",  # zero offset
        b"\x14x\x02\x00\x50final",  # offset before history
        b"\x1fx\x01\x00\xff",  # unfinished extended match length
        b"\x1fx\x01\x00" + b"\xff" * 200 + b"\x00\x50final",  # excessive match
    ],
)
def test_reject_malformed_lz4_sequences(block):
    with pytest.raises(ValueError):
        payload.decode_blocks(stream(block), 14)


@pytest.mark.parametrize("position", [0, len(HEADER) - 1, len(HEADER) + 4, -12, -8, -1])
def test_invalid_envelope_stops_before_decompression(monkeypatch, position):
    encoded = bytearray(envelope(stream(literals(b"example"))))
    encoded[position] ^= 1
    decoder = Mock(side_effect=AssertionError("invalid envelope reached decompression"))
    monkeypatch.setattr(payload, "decode_blocks", decoder)
    with pytest.raises(ValueError):
        payload.inspect_payload(bytes(encoded), SAMPLES)
    decoder.assert_not_called()


def test_valid_envelope_checksums_do_not_bypass_block_validation():
    invalid = stream(b"\x14x\x00\x00\x50final")
    with pytest.raises(ValueError):
        payload.inspect_payload(envelope(invalid), SAMPLES)
