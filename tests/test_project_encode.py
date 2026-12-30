"""Synthetic, in-memory tests. No project dumps or MIDI connections."""

import ctypes
import ctypes.util
import random
import struct
import sys
import zlib

import pytest

from digitakt import project_encode, project_payload

BLOCK = 32_768
PROJECT = 3_615_236
START = bytes.fromhex("beefbace0000000e")
END = bytes.fromhex("bacef00c")


@pytest.fixture(scope="module")
def raw():
    rng = random.Random(89)
    # Include incompressible data, long matches beyond offset 255 and overlapping runs.
    prefix = START + rng.randbytes(BLOCK - len(START)) + (rng.randbytes(300) * 109).ljust(BLOCK, b"!")
    return prefix.ljust(PROJECT - len(END), b"\x00") + END


@pytest.mark.parametrize("number", [1, 128])
def test_full_saved_project_envelope_and_address(raw, number):
    payload = project_encode.encode_saved(raw, number)
    assert isinstance(payload, bytes)
    assert payload[:24] == bytes.fromhex("ac11d303020004000830303839000000010000000e000000")
    assert payload[24] == number - 1
    assert payload[25:31] == bytes.fromhex("00372a04010c")
    data = payload[31:-12]
    assert data.endswith(bytes(4))
    assert struct.unpack(">III", payload[-12:]) == (zlib.crc32(data, 0xFFFFFFFF), len(data), 0xAAA1DAAA)
    assert len(payload) < PROJECT // 10
    assert project_payload.decode_saved(payload, number) == raw
    with pytest.raises(ValueError, match="header"):
        project_payload.decode_saved(payload, 129 - number)


@pytest.mark.parametrize("number", [0, 129, True, 1.0, "1", None])
def test_invalid_address(raw, number):
    with pytest.raises(ValueError, match="number"):
        project_encode.encode_saved(raw, number)


def test_invalid_image(raw):
    for bad in (bytearray(raw), raw[:-1], raw + b"!", b"!" + raw[1:], raw[:-1] + b"!"):
        with pytest.raises(ValueError):
            project_encode.encode_saved(bad, 1)


def test_round_trip_checks_interior_bytes(monkeypatch, raw):
    original = project_payload.decode_saved

    def corrupted(payload, number):
        decoded = original(payload, number)
        return decoded[:BLOCK] + bytes([decoded[BLOCK] ^ 1]) + decoded[BLOCK + 1 :]

    monkeypatch.setattr(project_payload, "decode_saved", corrupted)
    with pytest.raises(ValueError, match="round-trip"):
        project_encode.encode_saved(raw, 42)


@pytest.mark.parametrize("size", [14, 15, 269, 270])
def test_literal_sequence_length(size):
    literals = random.Random(89).randbytes(size)
    token = bytes([min(15, size) << 4])
    extension = {14: b"", 15: b"\x00", 269: b"\xfe", 270: b"\xff\x00"}[size]
    assert project_encode._compress_block(literals) == token + extension + literals


def test_match_limits_and_extensions():
    compress = project_encode._compress_block
    assert compress(b"#" * 12) == b"\xc0" + b"#" * 12
    assert compress(b"#" * 13) == b"\x13#\x01\x00\x50#####"
    assert compress(b"#" * 25) == b"\x1f#\x01\x00\x00\x50#####"
    assert compress(b"#" * 280) == b"\x1f#\x01\x00\xff\x00\x50#####"


def test_each_block_with_independent_native_decoder(raw):
    library = ctypes.util.find_library("lz4")
    if library:
        decode = ctypes.CDLL(library).LZ4_decompress_safe
        decode.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        decode.restype = ctypes.c_int
    elif sys.platform == "darwin":
        decode = ctypes.CDLL("/usr/lib/libcompression.dylib").compression_decode_buffer
        decode.argtypes = [
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_char_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        decode.restype = ctypes.c_size_t
    else:
        pytest.skip("No system LZ4 decoder available")

    data = project_encode.encode_saved(raw, 42)[31:-12]
    pos = 0
    for start in range(0, PROJECT, BLOCK):
        length = struct.unpack_from(">I", data, pos)[0]
        assert 0 < length <= BLOCK + BLOCK // 255 + 16
        encoded = data[pos + 4 : pos + 4 + length]
        pos += 4 + length
        expected = raw[start : start + BLOCK]
        # An extra byte detects truncation by Apple's buffer API.
        out = ctypes.create_string_buffer(len(expected) + 1)
        if library:
            written = decode(encoded, out, length, len(out))
        else:
            written = decode(out, len(out), encoded, length, None, 0x101)  # COMPRESSION_LZ4_RAW
        assert written == len(expected)
        assert out.raw[:written] == expected
    assert data[pos:] == bytes(4)
