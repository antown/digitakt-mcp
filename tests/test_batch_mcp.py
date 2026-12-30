"""Batch upload contract through MCP, using the in-memory Mk1 peer only."""

import json
from unittest.mock import Mock

import pytest
import rtmidi
from mcp.client import Client
from test_sample_upload import device, writes  # noqa: F401
from test_transfer import MANIFEST, digest, kit  # noqa: F401

from digitakt import sample_batch, server

PREVIEW = "preview_sample_batch"
UPLOAD = "upload_sample_batch"
APPROVED = {"project_confirmed": True, "send": True}


@pytest.fixture
def batch(kit, device, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sample_batch, "_pending", None)
    return device, digest(kit / "Transfer.sha256")


async def call(client, tool, **args):
    result = await client.call_tool(tool, args)
    assert not result.is_error, result
    return json.loads(result.content[0].text)


async def test_default_and_simulation_do_not_contact_peer(batch, monkeypatch):
    peer, digest_hex = batch
    async with Client(server.app) as client:
        forbidden = Mock(side_effect=AssertionError("MIDI backend initialized during offline preview"))
        monkeypatch.setattr(rtmidi, "MidiIn", forbidden)
        monkeypatch.setattr(rtmidi, "MidiOut", forbidden)
        for options in ({}, {"simulate": True}):
            report = await call(client, PREVIEW, destination="/incoming", manifest=MANIFEST, **options)
            assert report["sent"] is False and report["requested"] is False
            assert report["sample_count"] == 2 and report["manifest_sha256"] == digest_hex
            assert "confirmation_id" not in report
            if options.get("simulate"):
                assert report["complete"] is True and report["device_verified"] is False
                assert report["confirmed"] == [1, 2]
                assert report["file_writes"] == report["ram_assignments"] == 2
        assert not peer.calls
        forbidden.assert_not_called()


async def test_invalid_requests_never_touch_peer(batch):
    peer, _ = batch
    async with Client(server.app) as client:
        for options in (
            {"request": True, "simulate": True},
            {"request": "true"},
            {"simulate": 1},
            {"resume": "false"},
            {"limit": False},
            {"limit": "1"},
            {"limit": 0},
            {"limit": 128},
        ):
            assert (
                await client.call_tool(PREVIEW, {"manifest": MANIFEST, "destination": "/incoming", **options})
            ).is_error, options
        assert (await client.call_tool(UPLOAD, {"confirmation_id": "X" * 32, **APPROVED})).is_error
        assert not peer.calls


async def test_hardware_preview_gating_and_single_use(batch):
    peer, digest_hex = batch
    async with Client(server.app) as client:
        old = await call(client, PREVIEW, destination="/incoming", manifest=MANIFEST, request=True)
        report = await call(client, PREVIEW, destination="/incoming", manifest=MANIFEST, request=True)
        assert report["requested"] is True and report["sent"] is False
        assert report["sample_count"] == 2 and report["manifest_sha256"] == digest_hex
        assert peer.calls and not writes(peer)
        token = report["confirmation_id"]
        assert token and token != old["confirmation_id"]
        for args in (
            {"confirmation_id": old["confirmation_id"], **APPROVED},
            {"confirmation_id": token, "send": True},
            {"confirmation_id": token, "project_confirmed": "true", "send": True},
            {"confirmation_id": token, "project_confirmed": True, "send": 1},
        ):
            assert (await client.call_tool(UPLOAD, args)).is_error
        for opts in ({}, {"project_confirmed": True}):
            assert (await call(client, UPLOAD, confirmation_id=token, **opts))["sent"] is False
        assert not writes(peer)

        args = {"confirmation_id": token, **APPROVED}
        result = await call(client, UPLOAD, **args)
        assert result["sent"] is True and result["complete"] is True
        assert result["project_saved"] is False and result["manifest_sha256"] == digest_hex
        assert result["confirmed"] == [1, 2] and result["skipped"] == []
        assert peer.slots == {1: "/incoming/001 Test", 2: "/incoming/002 Test"}
        for number, path in peer.slots.items():
            assert peer.files[path][64:] == bytes([0, number]) * 48
        assert writes(peer).count(0x19) == 2
        before = list(peer.calls)
        assert (await client.call_tool(UPLOAD, args)).is_error
        assert peer.calls == before


async def test_limit_then_explicit_resume_only_writes_remaining_sample(batch):
    peer, _ = batch
    async with Client(server.app) as client:
        first = await call(client, PREVIEW, destination="/incoming", manifest=MANIFEST, request=True, limit=1)
        one = await call(client, UPLOAD, confirmation_id=first["confirmation_id"], **APPROVED)
        assert one["sent"] is True and one["complete"] is False
        assert one["confirmed"] == [1] and one["skipped"] == []
        assert peer.slots == {1: "/incoming/001 Test"}
        saved = peer.files[peer.slots[1]]
        previous_writes = writes(peer)

        blocked = await call(client, PREVIEW, destination="/incoming", manifest=MANIFEST, request=True)
        assert blocked["blockers"] and "confirmation_id" not in blocked
        resume = await call(client, PREVIEW, destination="/incoming", manifest=MANIFEST, request=True, resume=True)
        assert writes(peer) == previous_writes
        two = await call(client, UPLOAD, confirmation_id=resume["confirmation_id"], **APPROVED)
        assert two["sent"] is True and two["complete"] is True
        assert two["confirmed"] == [2] and two["skipped"] == [1]
        assert peer.slots == {1: "/incoming/001 Test", 2: "/incoming/002 Test"}
        assert peer.files[peer.slots[1]] == saved
        assert writes(peer).count(0x40) == writes(peer).count(0x19) == 2
        done = await call(client, PREVIEW, destination="/incoming", manifest=MANIFEST, request=True, resume=True)
        assert done["complete"] is True and done["skipped"] == [1, 2]
        assert "confirmation_id" not in done
