import struct

import mido
import pytest

from digitakt import nrpn
from digitakt.fx import inspect_sends, plan_effects
from digitakt.pattern_builder import wrap_sysex
from digitakt.patterns import decode_pattern


def synth_pattern():
    raw = bytearray(27648)
    for pos in (0, 25088):
        struct.pack_into(">I", raw, pos, 9)
    # T1 steps 1 and 2, T8 step 64. Track values at indices 41 and 42.
    raw[5] = raw[7] = raw[4 + 7 * 911 + 127] = 1
    raw[25124 + 108 : 25124 + 116 : 2] = bytes([12, 45, 99, 64])
    raw[25124 + 7 * 160 + 110] = 78
    for row, (param, track, steps) in enumerate(
        [
            (41, 0, {1: 0, 3: 127}),
            (42, 0, {1: 11, 2: 17}),
            (42, 7, {64: 127}),
            (40, 0, {1: 89}),
            (41, 8, {1: 37}),
        ]
    ):
        pos = 14580 + row * 130
        raw[pos : pos + 130] = bytes([param, track]) + b"\xff\xff" * 64
        for step, value in steps.items():
            raw[pos + 2 * step : pos + 2 * step + 2] = bytes([value, 0])
    return decode_pattern(wrap_sysex(raw))


def test_sends_values_trigs_and_locks():
    raw, summary, _ = synth_pattern()
    before = bytes(raw)
    report = inspect_sends(raw, summary)
    tracks = report["tracks"]
    assert len(tracks) == 8 and "mutes" in report["limitations"]
    assert tracks["T1"]["delay"] == {"value": 45, "locks": {"1": 0, "3": 127}, "min": 0, "max": 45}
    assert tracks["T1"]["reverb"] == {"value": 99, "locks": {"1": 11, "2": 17}, "min": 11, "max": 17}
    assert tracks["T8"]["delay"] == {"value": 78, "locks": {}, "min": 78, "max": 78}
    assert tracks["T8"]["reverb"] == {"value": 0, "locks": {"64": 127}, "min": 127, "max": 127}
    assert tracks["T2"]["delay"] == {"value": 0, "locks": {}, "min": None, "max": None}
    assert bytes(raw) == before
    assert inspect_sends(before, summary) == report


@pytest.mark.parametrize("offset,value", [(3, 8), (25091, 8), (25234, 128), (14582, 133), (14583, 1), (14710, 41)])
def test_bad_send_data(offset, value):
    raw, summary, _ = synth_pattern()
    raw[offset] = value
    with pytest.raises(ValueError):
        inspect_sends(raw, summary)


def test_effect_plan_round_trip_without_opening_ports(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Planning must not open MIDI ports")

    monkeypatch.setattr(mido, "open_output", forbidden)
    monkeypatch.setattr(mido, "open_input", forbidden)
    values = {p.name: i % 128 for i, p in enumerate(nrpn.PARAMETERS) if p.scope == "fx"}
    plan = plan_effects(16, values)
    assert plan["sent"] is False and plan["channel"] == 16
    assert len(plan["messages"]) == 64
    assert list(plan["parameters"]) == list(values)
    decoder = nrpn.Decoder()
    for index, (name, value) in enumerate(values.items()):
        item = plan["parameters"][name]
        assert item["value"] == value and item["nrpn"] == [2, index]
        assert item["messages"] == plan["messages"][4 * index : 4 * index + 4]
        for msg in item["messages"]:
            decoded = decoder.feed(mido.Message.from_hex(msg))
        assert (decoded["channel"], decoded["name"], decoded["value"], decoded["fine"]) == (16, name, value, 0)
    assert plan_effects(1, {"delay_time": 0})["messages"] == ["B0 63 02", "B0 62 00", "B0 06 00", "B0 26 00"]


@pytest.mark.parametrize(
    "channel,values",
    [
        (1, {}),
        (1, {"pan": 6}),
        (1, {"delay_feedback": 0, "reverb_send": 6}),
        (1, {"unknown": 10}),
        (0, {"delay_time": 6}),
        (17, {"delay_time": 6}),
        (True, {"delay_time": 6}),
        (1, {"delay_time": True}),
        (1, {"delay_time": 128}),
    ],
)
def test_reject_invalid_effect_plan(channel, values):
    with pytest.raises(ValueError):
        plan_effects(channel, values)


def test_preview_restore_order_and_completeness():
    new = {"delay_time": 21, "reverb_decay": 9}
    old = {"delay_time": 0, "reverb_decay": 17}
    assert "restore_messages" not in plan_effects(9, new)
    restore = plan_effects(9, new, old)["restore_messages"]
    assert restore == plan_effects(9, {"reverb_decay": 17, "delay_time": 0})["messages"]
    for bad in [{}, {"delay_time": 0}, {**old, "reverb_decay": 128}, {**old, "reverb_mix": 40}]:
        with pytest.raises(ValueError):
            plan_effects(9, new, bad)
