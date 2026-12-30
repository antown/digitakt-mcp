import struct

import pytest

from digitakt.pattern_builder import wrap_sysex
from digitakt.patterns import index_of, summarize


def synthetic():
    raw = bytearray(27648)
    for offset in (0, 25088):
        struct.pack_into(">I", raw, offset, 9)
    raw[24980:24984] = b"TEST"
    raw[25192 + 160 * 7] = 9
    raw[4 + 911 * 7 + 127] = 1
    raw[4 + 911 * 8 + 1] = 1
    raw[14580:14710] = bytes([20, 7]) + b"\xff\xff" * 62 + b"\xff\x00\x0f\x00"
    return raw


def test_pattern_fields():
    result = summarize(wrap_sysex(synthetic(), 127))
    assert (result["bank"], result["pattern"], result["name"]) == ("H", "H16", "TEST")
    tracks = result["tracks"]
    assert len(tracks) == 16
    assert tracks["T8"] == {"steps": [64], "sample": 9, "sample_locks": {"64": 15}}
    assert tracks["MIDI A"] == {"steps": [1]}
    assert tracks["MIDI H"] == {"steps": []}
    assert [index_of(p) for p in ("A01", "A16", "B01", "H16")] == [0, 15, 16, 127]


@pytest.mark.parametrize("bad", ["A1", "A00", "A17", "I01", "A01 ", "", None])
def test_bad_address(bad):
    with pytest.raises(ValueError):
        index_of(bad)


def test_invalid_packet():
    raw = synthetic()
    encoded = wrap_sysex(raw)
    for packet in (encoded[:-1], encoded + encoded, encoded[:16] + b"\x01" + encoded[17:]):
        with pytest.raises(ValueError):
            summarize(packet)
    for pos, value in [(3, 8), (25091, 8), (14709, 1), (14708, 128), (25192, 200)]:
        invalid = raw.copy()
        invalid[pos] = value
        with pytest.raises(ValueError):
            summarize(wrap_sysex(invalid))
    raw[14710:14840] = raw[14580:14710]
    with pytest.raises(ValueError):
        summarize(wrap_sysex(raw))
