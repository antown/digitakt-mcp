"""A user response chooses the folder, never authorizes a write. No MIDI ports."""

import json

import pytest
from mcp import types
from mcp.client import Client
from test_sample_upload import device  # noqa: F401
from test_transfer import MANIFEST, kit  # noqa: F401

from digitakt import drive_target, server


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("action", ["accept", "cancel", "decline"])
async def test_mcp_form_before_preview(mode, action, device, monkeypatch):  # noqa: F811
    prompts = []
    monkeypatch.setattr(drive_target, "TARGET", "/Unrelated")

    async def choose(context, params):
        assert not device.calls
        prompts.append(params.message)
        assert "destination" in params.requested_schema["properties"]
        fields = {"destination": "/Live/Kit A"} if action == "accept" else None
        return types.ElicitResult(action=action, content=fields)

    async with Client(server.app, elicitation_callback=choose, mode=mode) as client:
        args = {"number": 127, "diagnostic": True, "request": True}
        result = await client.call_tool("preview_sample_upload", args)
        assert prompts == [drive_target.QUESTION]
        if action == "accept":
            assert not result.is_error, result
            report = json.loads(result.content[0].text)
            assert report["path"] == "/Live/Kit A/127 MCP TEST"
            assert report["create_folders"] == ["/Live", "/Live/Kit A"]
            assert report["confirmation_id"] and not report["sent"]
            assert not device.folders and not device.files and not device.slots
        else:
            assert result.is_error and not device.calls
        result = await client.call_tool("preview_sample_upload", {**args, "destination": "Kit"})
        assert not result.is_error and json.loads(result.content[0].text)["destination"] == "/Kit"
        assert prompts == [drive_target.QUESTION]


async def test_missing_folder_prompts_despite_legacy_environment(device, monkeypatch):  # noqa: F811
    monkeypatch.setattr(drive_target, "TARGET", "/AlreadyConfigured")
    async with Client(server.app) as client:
        result = await client.call_tool("preview_sample_upload", {"number": 127, "diagnostic": True, "request": True})
        assert not device.calls
        assert not result.is_error
        body = json.loads(result.content[0].text)
        assert body["question"] == drive_target.QUESTION
        assert body["needs_destination"] and "confirmation_id" not in body


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/",
        "/./x",
        "./",
        "/hi//there",
        "/hi/..",
        "/a/",
        " /A",
        "/A/B ",
        "/folder/file.wav",
        "/Factory/Sub",
        "/projects",
        "/a\\b",
        "/Музыка",
        "/x\0y",
    ],
)
async def test_invalid_folders_rejected_without_usb(path, device):  # noqa: F811
    async with Client(server.app) as client:
        result = await client.call_tool(
            "preview_sample_upload", {"number": 127, "diagnostic": True, "request": True, "destination": path}
        )
        assert result.is_error and not device.calls


async def test_nested_inventory_after_preflight(kit, device):  # noqa: F811
    async with Client(server.app) as client:
        args = {"manifest": MANIFEST, "request": True, "destination": "/Café/My Kit"}
        result = await client.call_tool("preview_sample_batch", args)
        assert not result.is_error
        token = json.loads(result.content[0].text)["confirmation_id"]
        done = await client.call_tool(
            "upload_sample_batch", {"confirmation_id": token, "project_confirmed": True, "send": True}
        )
        assert not done.is_error
        check = await client.call_tool("read_view_ram", args)
        comparison = json.loads(check.content[0].text)["comparison"]
        assert comparison["destination"] == args["destination"]
        assert comparison["destination_conflicts"] == [1, 2]
        assert comparison["mapping_by_hash_size"] == {"1": 1, "2": 2}
        assert not comparison["mapping_disagreement"]
        for path in ("/Café/my kit", "/Café/My Kit/001 Test/sub"):
            result = await client.call_tool("preview_sample_batch", {**args, "destination": path, "drive_only": True})
            assert not result.is_error
            body = json.loads(result.content[0].text)
            assert "destination_unavailable" in body["blockers"] and "confirmation_id" not in body
