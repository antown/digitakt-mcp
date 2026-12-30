"""The offline packet path and confirmed NRPN path must stay independent."""

import json
from unittest.mock import Mock

from mcp.client import Client
from test_transfer import MANIFEST, SYX, kit  # noqa: F401

from digitakt import midi, server
from digitakt.pattern_fx import patch_shared


async def call(client, tool, **args):
    result = await client.call_tool(tool, args)
    assert not result.is_error, result
    return json.loads(result.content[0].text)


async def test_packet_edits_are_used_for_readback_and_do_not_change_files(kit):  # noqa: F811
    original = (kit / SYX).read_bytes()
    options = {"delay_feedback": 22, "reverb_decay": 48, "delay_pingpong": 1}
    packet, edit = patch_shared(original, options)
    (kit.parent / "export.syx").write_bytes(packet)
    async with Client(server.app) as client:
        before = await call(client, "inspect_pattern_fx", path="set/" + SYX, pattern="A01")
        assert before["shared_fx"]["values"] == edit["before"] and len(before["tracks"]) == 8
        report = await call(
            client,
            "prepare_transfer",
            manifest=MANIFEST,
            shared_fx={"A01": options},
            simulate=True,
            readback="export.syx",
        )
        assert report["shared_fx_edits"] == {"A01": edit}
        assert report["export_comparison"]["all_packets_equal"]
        assert report["pattern_simulation"]["confirmed"] == 1
        assert not report["sent"] and not report["shared_fx_verified"]
        assert (kit / SYX).read_bytes() == original
        default = await call(client, "prepare_transfer", manifest=MANIFEST, readback="export.syx")
        assert default["export_comparison"]["different"] == ["A01"]
        for invalid in (
            {},
            {"A02": options},
            {"A01": {}},
            {"A01": {"delay_pingpong": 127}},
            {"A01": {"reverb_mix": True}},
            {"A01": {"pan": 10}},
        ):
            assert (await client.call_tool("prepare_transfer", {"manifest": MANIFEST, "shared_fx": invalid})).is_error


async def test_live_fx_requires_manual_confirmation_and_strict_flags(monkeypatch):
    sender = Mock()
    monkeypatch.setattr(midi, "send_controls", sender)
    args = {"channel": 9, "pattern": "A01", "values": {"reverb_mix": 40}, "original": {"reverb_mix": 80}}
    async with Client(server.app) as client:
        preview = await call(client, "apply_fx", **args)
        assert not preview["sent"]
        for options in (
            {"send": True},
            {"target_confirmed": 1, "send": True},
            {"target_confirmed": True, "send": "true"},
            {"restore": "false"},
        ):
            assert (await client.call_tool("apply_fx", {**args, **options})).is_error
        sender.assert_not_called()
        result = await call(client, "apply_fx", **args, target_confirmed=True, send=True, restore=True)
        assert result["sent"] and not result["application_verified"]
        assert [m.hex() for m in sender.call_args.args[0]] == preview["reverse_messages"]
