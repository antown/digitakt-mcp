import copy

import pytest

from digitakt import pattern_builder as pb
from digitakt.patterns import decode_pattern, summarize
from digitakt.ram_map import match_ram, remap_decoded, remap_packet

PLAN = [
    {"number": 1, "file": "001 Kick.wav", "frames": 2, "sha256": "a" * 64},
    {"number": 2, "file": "002 Kick.wav", "frames": 9, "sha256": "b" * 64},
]
OBSERVED = [{"number": 127, "file": "002 Kick"}, {"number": 2, "file": "001 Kick.wav"}]


def test_match_filenames_not_positions_or_audio():
    assert match_ram(PLAN, OBSERVED) == {1: 2, 2: 127}
    assert match_ram(PLAN[::-1], OBSERVED[::-1]) == {1: 2, 2: 127}
    alternative = [dict(PLAN[0], frames=1, sha256="d" * 64), PLAN[1]]
    assert match_ram(alternative, OBSERVED) == match_ram(PLAN, OBSERVED)


@pytest.mark.parametrize("number", [0, -1, 128, True, 2.0, "2", None])
def test_bad_number(number):
    with pytest.raises(ValueError):
        match_ram(PLAN, [OBSERVED[0], dict(OBSERVED[1], number=number)])
    with pytest.raises(ValueError):
        match_ram([dict(PLAN[0], number=number), PLAN[1]], OBSERVED)


@pytest.mark.parametrize("name", ["Kick", "001 kick", "001 Kick ", "X/001 Kick.wav", "001 K", None, []])
def test_no_fuzzy_match(name):
    with pytest.raises(ValueError):
        match_ram(PLAN, [OBSERVED[0], dict(OBSERVED[1], file=name)])


@pytest.mark.parametrize(
    "observed",
    [
        [],
        [OBSERVED[0]],
        [*OBSERVED, {"file": "003 Other", "number": 3}],
        [OBSERVED[0], {"file": "001 Kick", "number": 127}],
        [OBSERVED[0], {"file": "002 Kick.wav", "number": 2}],
        [OBSERVED[0], dict(OBSERVED[1], sha256="a" * 64)],
        [OBSERVED[0], {"file": "001 Kick"}],
    ],
)
def test_missing_extra_or_ambiguous_inventory(observed):
    with pytest.raises(ValueError):
        match_ram(PLAN, observed)


def test_invalid_plan():
    with pytest.raises(ValueError):
        match_ram([], [])
    for row in (PLAN[1], dict(PLAN[0], frames=0), dict(PLAN[0], sha256="bad"), dict(PLAN[0], file="002 Kick.wav")):
        with pytest.raises(ValueError):
            match_ram([row, PLAN[1]], OBSERVED)


def fixture_packet():
    raw = bytearray(27648)
    raw[3] = raw[25091] = 9
    raw[24980:24984] = b"TEST"
    raw[25192], raw[25192 + 160 * 7] = 1, 2
    raw[25256:25272] = bytes(range(16))  # Sample file reference must stay intact.
    raw[14580:14710] = b"\x14\x00\x02\x00" + b"\xff\xff" * 61 + b"\x00\x00\xff\x00"
    raw[14710:14840] = b"\x14\x07" + b"\xff\x00" * 63 + b"\x03\x00"
    raw[14840:14970] = b"\x15\x00" + b"\x01\x00" * 64  # Non-SAMP p-lock.
    raw[14970:15100] = b"\x14\x08" + b"\x02\x00" * 64  # MIDI A, not T1–T8.
    return pb.wrap_sysex(raw, 127)


def test_roundtrip_only_changes_defaults_and_sample_locks():
    packet = fixture_packet()
    raw, summary, offsets = decode_pattern(packet)
    original = copy.deepcopy((raw, summary, offsets))
    mapping = {1: 2, 2: 1, 3: 127}
    result = remap_decoded(packet, raw, offsets, mapping)
    assert original == (raw, summary, offsets)
    assert remap_packet(packet, mapping) == result
    expected = raw.copy()
    expected[25192], expected[25192 + 160 * 7] = 2, 1
    expected[14582], expected[14838] = 1, 127
    assert result == pb.wrap_sysex(expected, 127)
    tracks = summarize(result)["tracks"]
    assert tracks["T1"]["sample_locks"] == {"1": 1, "63": 0}
    assert tracks["T8"]["sample_locks"] == {"64": 127}
    assert remap_packet(result, {v: k for k, v in mapping.items()}) == packet
    assert remap_packet(packet, {1: 1, 2: 2, 3: 3}) == packet


@pytest.mark.parametrize(
    "mapping",
    [
        {1: 1, 2: 2},  # Sample used only by a lock.
        {2: 2, 3: 3},  # Sample used only as a default.
        {1: 2, 2: 2, 3: 3},
        {1: 0, 2: 2, 3: 3},
        {1: 1, 2: 2, 3: 128},
        {True: 1, 2: 2, 3: 3},
        {1: 1, 2: 2, 3: 3, 0: 4},
        {1: 1, 2: 2, 3: 3, 4: False},
    ],
)
def test_unsafe_mapping(mapping):
    with pytest.raises(ValueError):
        remap_packet(fixture_packet(), mapping)


def test_reject_stale_decoded_data_or_invalid_packet():
    packet = fixture_packet()
    raw, _, offsets = decode_pattern(packet)
    raw[24980] ^= 1
    with pytest.raises(ValueError, match="outside SAMP"):
        remap_decoded(packet, raw, offsets, {1: 7, 2: 8, 3: 9})
    raw[25192] = 7
    with pytest.raises(ValueError, match="offsets"):
        remap_decoded(packet, raw, offsets, {1: 7, 2: 8, 3: 9})
    with pytest.raises(ValueError):
        remap_packet(packet[:-1], {1: 7, 2: 8, 3: 9})
