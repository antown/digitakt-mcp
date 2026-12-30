"""MCP boundary and read-only comparison for the complete direct transfer."""

import json
from contextlib import nullcontext
from unittest.mock import Mock

from mcp.client import Client
from test_transfer import MANIFEST, kit  # noqa: F401

from digitakt import direct, pattern_upload, sample_readback, server
from digitakt.transfer import prepare
from digitakt.upload_codec import sample_data
from digitakt.virtual_storage import VirtualDigitakt


async def call(client, name, **options):
    r = await client.call_tool(name, options)
    assert not r.is_error, r
    return json.loads(r.content[0].text)


async def test_offline_flow_uses_identical_storage_and_bank(kit, monkeypatch):  # noqa: F811
    forbidden = Mock(side_effect=AssertionError("hardware access"))
    monkeypatch.setattr(pattern_upload, "_session", forbidden)
    async with Client(server.app) as client:
        preview = await call(client, "preview_pattern_upload", manifest=MANIFEST, patterns=["A01"])
        assert preview["pilot"] == "A01" and "confirmation_id" not in preview
        r = await call(
            client, "check_transfer", manifest=MANIFEST, act=1, shared_fx={"A01": {"delay_feedback": 22}}, simulate=True
        )
        assert not r["sent"] and not r["requested"]
        assert r["blocks"] == r["matching_samples"] == r["ram_assignments"] == r["file_writes"] == 2
        assert r["matching_patterns"] == r["verified_backups"] == r["resumed_after"] == 1
        assert r["samples_and_patterns_equal"] and not r["song_mode_verified"]
        assert r["song_edit"]["end"] == "STOP" and r["song_edit"]["rows"][0]["muted_trigs"] == [1]
        assert not (kit.parent / "work").exists()
        for opts in (
            {"simulate": True, "request": True},
            {"request": "true"},
            {"act": True},
            {"act": 2},
            {"shared_fx": {"A02": {"delay_mix": 1}}},
        ):
            assert (await client.call_tool("check_transfer", dict(manifest=MANIFEST, **opts))).is_error
        for name in ("upload_patterns", "change_sample"):
            for options in ({"send": True, "project_confirmed": True}, {"send": 1}, {"project_confirmed": "true"}):
                assert (await client.call_tool(name, dict(confirmation_id="x" * 32, **options))).is_error
    forbidden.assert_not_called()


def test_after_reload_reads_only_and_reports_differences(kit, monkeypatch):  # noqa: F811
    plan = prepare(MANIFEST)
    peer = VirtualDigitakt()
    bank = direct._MemoryBank(peer, plan.packets)
    for i in [1, 2]:
        path = f"/Sample{i}"
        peer.files[path] = sample_data(sample_readback.local_pcm(plan, i))
        peer.slots[i] = path
    monkeypatch.setattr(pattern_upload, "_session", lambda _: nullcontext(bank))
    result = direct.check(MANIFEST, request=True)
    assert not result["samples_and_patterns_equal"] and result["different_patterns"] == ["A01"]
    bank.bank = plan.packets.copy()
    assert direct.check(MANIFEST, request=True)["samples_and_patterns_equal"]
    peer.slots[2] = peer.slots[1]
    result = direct.check(MANIFEST, request=True)
    assert not result["samples_and_patterns_equal"] and result["different_samples"] == [2]
    peer.slots[4] = peer.slots.pop(2)
    result = direct.check(MANIFEST, request=True)
    assert result["missing_samples"] == [2] and result["unexpected_samples"] == [4]
    assert not any(peer.counts[c] for c in (0x11, 0x40, 0x19, 0x41, 0x42))


def test_batches_split_pilot_banks_and_gaps():
    assert direct._batches(["A01", "A02", "A03", "A15", "A16", "B01", "B02"]) == [
        ["A01"],
        ["A02", "A03"],
        ["A15", "A16"],
        ["B01", "B02"],
    ]
