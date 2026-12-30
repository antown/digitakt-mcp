"""Pure shared-FX checks on synthetic inputs and Pattern Builder's blank Mk1 template."""

import pytest

from digitakt import pattern_builder as pb
from digitakt.pattern_fx import inspect_shared, patch_shared
from digitakt.patterns import decode_pattern

DEFAULTS = {
    "delay_time": 23,
    "delay_pingpong": 0,
    "delay_stereo_width": 64,
    "delay_feedback": 32,
    "delay_hpf": 32,
    "delay_lpf": 96,
    "delay_reverb_send": 0,
    "delay_mix": 110,
    "reverb_predelay": 8,
    "reverb_decay": 16,
    "reverb_shelving_freq": 64,
    "reverb_shelving_gain": 32,
    "reverb_hpf": 32,
    "reverb_lpf": 96,
    "reverb_mix": 110,
    "reverb_pre_post_comp": 1,
}


def test_template_and_no_change():
    raw = pb._get_v9_blank_template()
    before = bytes(raw)
    assert inspect_shared(raw)["values"] == DEFAULTS
    assert inspect_shared(before)["low_bytes"] == dict.fromkeys(DEFAULTS, 0)
    assert bytes(raw) == before
    packet = pb.wrap_sysex(raw)
    result, report = patch_shared(packet, DEFAULTS)
    assert result == packet
    assert report["changed"] == []
    assert (report["bank"], report["pattern"]) == ("A", "A01")


def test_all_words_and_full_byte_round_trip():
    raw = bytearray(pb.build_pattern_kit(9, kit_index=127))
    # All low bytes round up. The switches have unrelated flags in the same byte.
    raw[0x672A:0x674A:2] = bytes([22, 0xFE, 63, 31, 31, 95, 10, 109, 7, 15, 63, 31, 31, 95, 109, 0xAB])
    raw[0x672B:0x674A:2] = bytes(range(240, 256))
    raw[0x6729], raw[0x674A] = 199, 205
    packet = pb.wrap_sysex(raw, 127)
    requested = [127, 1, 2, 3, 4, 5, 6, 7, 1, 9, 10, 11, 12, 13, 14, 0]
    values = dict(zip(DEFAULTS, requested, strict=True))
    modified, report = patch_shared(packet, values)
    assert (report["bank"], report["pattern"]) == ("H", "H16")
    assert report["changed"] == list(values)
    assert report["before"] == {**DEFAULTS, "delay_reverb_send": 11} and report["after"] == values
    expected = raw.copy()
    expected[0x672A:0x674A:2] = bytes([126, 0xFF, 1, 2, 3, 4, 5, 6, 0, 8, 9, 10, 11, 12, 13, 0xAA])
    unpacked = decode_pattern(modified)[0]
    assert unpacked == expected
    assert inspect_shared(unpacked)["low_bytes"] == dict(zip(DEFAULTS, range(240, 256), strict=True))
    restored, _ = patch_shared(modified, report["before"])
    assert restored == packet


@pytest.mark.parametrize("fraction,carry", [(0, 0), (1, 0), (127, 0), (128, 1), (255, 1)])
def test_fixed_point_values_preserve_fraction_and_round_half_up(fraction, carry):
    raw = pb._get_v9_blank_template()
    raw[0x672A:0x672C] = bytes((20, fraction))
    packet = pb.wrap_sysex(raw)
    assert inspect_shared(raw)["values"]["delay_time"] == 20 + carry
    assert patch_shared(packet, {"delay_time": 20 + carry})[0] == packet
    result, report = patch_shared(packet, {"delay_time": 90})
    assert report["after"]["delay_time"] == 90
    assert decode_pattern(result)[0][0x672A:0x672C] == bytes((90 - carry, fraction))
    assert patch_shared(result, report["before"])[0] == packet


@pytest.mark.parametrize("high,target", [(1, 0), (127, 90)])
def test_reject_irreversible_fractional_edit_without_blocking_other_controls(high, target):
    raw = pb._get_v9_blank_template()
    raw[0x672A:0x672C] = bytes((high, 128))
    packet = pb.wrap_sysex(raw)
    assert inspect_shared(raw)["values"]["delay_time"] == min(high + 1, 127)
    with pytest.raises(ValueError, match="fractional"):
        patch_shared(packet, {"delay_time": target})
    edited, report = patch_shared(packet, {"delay_pingpong": 1})
    assert patch_shared(edited, report["before"])[0] == packet


@pytest.mark.parametrize("pos,key", [(0x672C, "delay_pingpong"), (0x6748, "reverb_pre_post_comp")])
def test_switch_uses_only_bit_zero(pos, key):
    raw = pb._get_v9_blank_template()
    raw[pos : pos + 2] = b"\x82\xfe"
    packet = pb.wrap_sysex(raw)
    result, report = patch_shared(packet, {key: 1})
    assert report["before"][key] == 0 and report["after"][key] == 1
    raw[pos] = 0x83
    assert decode_pattern(result)[0] == raw
    assert patch_shared(result, report["before"])[0] == packet


def test_sparse_edit_changes_only_one_wire_byte_and_checksum():
    packet = pb.wrap_sysex(pb._get_v9_blank_template())
    modified, report = patch_shared(packet, {"delay_pingpong": 0, "reverb_mix": 127})
    assert report["changed"] == ["reverb_mix"]
    assert report["after"] == {**DEFAULTS, "reverb_mix": 127}
    diff = {i for i, (a, b) in enumerate(zip(packet, modified, strict=True)) if a != b}
    assert diff - {len(packet) - 5, len(packet) - 4} == {11 + 0x6746 + 0x6746 // 7}
    assert patch_shared(modified, {"reverb_mix": 110})[0] == packet


@pytest.mark.parametrize(
    "bad",
    [
        {},
        None,
        [],
        {0: 1},
        {"delay_time": 128},
        {"delay_time": True},
        {"delay_time": 2.0},
        {"reverb_decay": -1},
        {"delay_pingpong": 2},
        {"reverb_pre_post_comp": 127},
        {"reverb_mix": 5, "delay_send": 50},
        {"DELAY_TIME": 25},
    ],
)
def test_invalid_requests(bad):
    with pytest.raises(ValueError):
        patch_shared(pb.wrap_sysex(pb._get_v9_blank_template()), bad)


@pytest.mark.parametrize("pos,value", [(3, 8), (25091, 8), (25008, 128), (0x672A, 128), (0x6746, 255)])
def test_unsupported_stored_values(pos, value):
    raw = pb._get_v9_blank_template()
    raw[pos] = value
    with pytest.raises(ValueError):
        inspect_shared(raw)
    with pytest.raises(ValueError):
        patch_shared(pb.wrap_sysex(raw), {"delay_time": 1})


def test_bad_address_truncation_or_corruption():
    raw = pb._get_v9_blank_template()
    with pytest.raises(ValueError):
        inspect_shared(raw[:-1])
    packet = pb.wrap_sysex(raw)
    for bad in (packet[:-1], pb.wrap_sysex(raw, 2), packet[:9] + b"\x80" + packet[10:], packet[:-5] + bytes(5)):
        with pytest.raises(ValueError):
            patch_shared(bad, {"delay_time": 1})


def test_reject_unrelated_encoder_change(monkeypatch):
    packet = pb.wrap_sysex(pb._get_v9_blank_template())
    wrap = pb.wrap_sysex

    def broken_encoder(raw, index):
        if raw[0x672A] == 34:
            raw[0x672B] ^= 128
        return wrap(raw, index)

    monkeypatch.setattr(pb, "wrap_sysex", broken_encoder)
    with pytest.raises(ValueError, match="Unexpected change"):
        patch_shared(packet, {"delay_time": 34})
