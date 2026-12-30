import json
from unittest.mock import MagicMock

import mido
import pytest
from mcp.client import Client

from digitakt import nrpn, server
from digitakt.midi import ToolError


def cc(number, value, channel=1):
    return mido.Message("control_change", control=number, value=value, channel=channel - 1)


def test_all_parameters_round_trip():
    assert len(nrpn.PARAMETERS) == len(nrpn.BY_ADDRESS) == 63
    assert len(json.loads(server.list_nrpn("track"))) == 47
    assert len(json.loads(server.list_nrpn("fx"))) == 16
    for p in nrpn.PARAMETERS:
        for ch in [1, 16]:
            decoder = nrpn.Decoder()
            for value in (0, 64, 127):
                fine = 127 if p.fine_cc else 0
                packet = nrpn.encode(p.name, p.scope, ch, value, fine)
                assert [m.control for m in packet] == [99, 98, 6, 38]
                assert all(m.channel == ch - 1 and m.type == "control_change" for m in packet)
                first, second, coarse, full = map(decoder.feed, packet)
                assert first is second is None
                assert coarse["fine"] is None and coarse["raw14"] is None
                assert full["name"] == p.name and full["raw14"] == 128 * value + fine


@pytest.mark.parametrize(
    "name,scope,address",
    [
        ("frequency", "track", (1, 20)),
        ("pan", "track", (1, 30)),
        ("lfo1_depth", "track", (1, 39)),
        ("lfo2_depth", "track", (1, 47)),
        ("delay_time", "fx", (2, 0)),
        ("reverb_mix", "fx", (2, 15)),
    ],
)
def test_wire_address(name, scope, address):
    msgs = nrpn.encode(name, scope, 1, 100)
    assert [m.value for m in msgs] == [*address, 100, 0]


def test_cc_overlaps():
    assert nrpn.CC_HINTS[85] == ("width", "delay_time")
    assert nrpn.CC_HINTS[102] == ("lfo1_speed", "external_mixer")
    assert nrpn.CC_HINTS[119] == ("lfo2_depth", "compressor")


def test_interleaving_and_reset():
    d = nrpn.Decoder()
    a = nrpn.encode("pan", "track", 1, 65)
    b = nrpn.encode("delay_time", "fx", 2, 4)
    for i in range(3):
        d.feed(a[i])
        d.feed(b[i])
        d.feed(mido.Message("clock"))
    assert d.feed(b[3])["value"] == 4
    assert d.feed(a[3])["value"] == 65
    d.feed(cc(98, 20))
    assert d.feed(cc(38, 1)) is None
    assert d.feed(cc(6, 5))["name"] == "frequency"
    d.feed(cc(101, 0))
    assert d.feed(cc(6, 4)) is None
    assert d.feed(cc(6, 22, 2))["name"] == "delay_time"
    d.feed(mido.Message("reset"))
    assert d.feed(cc(6, 3, 2)) is None


def test_unknown_and_null_selection():
    d = nrpn.Decoder()
    assert d.feed(cc(6, 127)) is None
    d.feed(cc(99, 9))
    d.feed(cc(98, 105))
    assert d.feed(cc(6, 2))["name"] is None
    d.feed(cc(99, 127))
    d.feed(cc(98, 127))
    assert d.feed(cc(6, 1)) is None


def test_incomplete_select():
    d = nrpn.Decoder()
    d.feed(cc(99, 1))
    d.feed(cc(98, 20, 2))
    assert d.feed(cc(6, 5)) is None
    assert d.feed(cc(6, 5, 2)) is None
    with pytest.raises(ToolError):
        nrpn.encode("pan", "fx", 1, 5)


async def test_mcp_no_output_until_explicit(monkeypatch):
    output = MagicMock()
    monkeypatch.setattr(mido, "open_output", output)
    monkeypatch.setattr(mido, "get_output_names", lambda: [server.PORT])
    args = {"name": "lfo2_depth", "channel": 4, "scope": "track", "value": 64, "fine": 1}
    async with Client(server.app) as client:
        for bad in [
            {"name": "pan"},
            {"name": "unknown"},
            {"value": 128},
            {"channel": 0},
            {"scope": "fx"},
            {"send": "true"},
        ]:
            result = await client.call_tool("control_nrpn", {**args, "send": True, **bad})
            assert result.is_error
        preview = await client.call_tool("control_nrpn", args)
        expected = ["B3 63 01", "B3 62 2F", "B3 06 40", "B3 26 01"]
        assert json.loads(preview.content[0].text) == {"sent": False, "messages": expected}
        output.assert_not_called()
        sent = await client.call_tool("control_nrpn", {**args, "send": True})
        assert json.loads(sent.content[0].text)["sent"]
        assert [x.args[0].hex() for x in output.return_value.__enter__.return_value.send.call_args_list] == expected


async def test_observe_return_to_origin(monkeypatch):
    incoming = MagicMock()
    events = iter([cc(10, x, 10) for x in (64, 88, 60, 64)] + nrpn.encode("lfo1_depth", "track", 5, 64, 3))
    incoming.return_value.__enter__.return_value.poll.side_effect = lambda: next(events, None)
    monkeypatch.setattr(server.midi, "input_port", incoming)
    monkeypatch.setattr(mido, "get_input_names", lambda: [server.PORT])
    report = json.loads(await server.observe(1))
    pan = report["observed_cc"][0]
    assert [pan[k] for k in ("channel", "first", "value", "min", "max", "count")] == [10, 64, 64, 60, 88, 4]
    assert report["observed_nrpn"] == [
        {"channel": 5, "msb": 1, "lsb": 39, "name": "lfo1_depth", "value": 64, "fine": 3, "raw14": 8195}
    ]
