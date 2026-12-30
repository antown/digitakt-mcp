"""Folder selection across the actual MCP tools and a synthetic Mk1. No MIDI ports."""

import json

import pytest
from mcp.client import Client
from test_sample_replace import ALT, _wav
from test_sample_upload import device, writes  # noqa: F401
from test_transfer import MANIFEST, kit  # noqa: F401

from digitakt import sample_batch as batch
from digitakt import sample_replace as change
from digitakt import server
from digitakt.drive_listing import decode_path
from digitakt.upload_codec import sample_data

DEST = "/Set/Drums 1"
OTHER = "/Set/Drums 2"
FIRST = f"{DEST}/001 Test"
SECOND = f"{DEST}/002 Test"


@pytest.fixture
def peer(kit, device, monkeypatch):  # noqa: F811
    monkeypatch.delenv("DIGITAKT_SAMPLE_FOLDER", raising=False)
    monkeypatch.setattr(batch, "_pending", None)
    monkeypatch.setattr(change, "_pending", None)
    _wav(kit.parent / ALT)
    yield device
    # Include every directory lookup, mkdir, open for read/write, and RAM assignment.
    for op, args in device.calls:
        if op in (0x10, 0x11, 0x30, 0x40, 0x19):
            assert b"/incoming" not in args.lower()


def preview(destination=DEST, **options):
    return batch.preview(MANIFEST, destination=destination, request=True, **options)


def commit(report, *, drive_only=False):
    return batch.upload(report["confirmation_id"], project_confirmed=True, send=True, drive_only=drive_only)


@pytest.mark.parametrize(
    "tool,fields",
    [
        ("preview_sample_upload", {"number": 127, "diagnostic": True}),
        ("preview_sample_batch", {"manifest": MANIFEST}),
        ("preview_sample_change", {"manifest": MANIFEST, "number": 1, "wav": ALT}),
    ],
)
async def test_mcp_requires_user_choice_before_opening_a_port(peer, tool, fields):
    async with Client(server.app) as client:
        result = await client.call_tool(tool, {**fields, "request": True})
    assert not peer.calls
    message = result.content[0].text
    if result.is_error:
        assert any(word in message.lower() for word in ("destination", "folder", "папк"))
    else:
        report = json.loads(message)
        assert report["needs_destination"] and "confirmation_id" not in report


async def test_single_upload_keeps_the_reviewed_path_across_other_previews(peer, monkeypatch):
    async with Client(server.app) as client:

        async def call(tool, **fields):
            response = await client.call_tool(tool, fields)
            assert not response.is_error, response
            return json.loads(response.content[0].text)

        one = await call("preview_sample_upload", manifest=MANIFEST, number=1, destination=DEST, request=True)
        assert one["path"] == FIRST
        other = await call("preview_sample_batch", manifest=MANIFEST, destination=OTHER)
        assert other["sample_plan"][0]["path"] == f"{OTHER}/001 Test"
        assert not writes(peer)
        monkeypatch.setenv("DIGITAKT_SAMPLE_FOLDER", "Unapproved")
        result = await call(
            "upload_sample", confirmation_id=one["confirmation_id"], number=1, project_confirmed=True, send=True
        )
    assert result["sent"] and result["path"] == FIRST
    assert peer.slots == {1: FIRST} and set(peer.files) == {FIRST}
    assert [decode_path(args) for op, args in peer.calls if op == 0x11] == ["/Set", DEST]


def test_new_destination_invalidates_previous_live_batch_token(peer):
    previous = preview(OTHER)
    current = preview()
    with pytest.raises(ValueError):
        commit(previous)
    assert not writes(peer)
    assert commit(current)["complete"]
    assert peer.slots == {1: FIRST, 2: SECOND} and set(peer.files) == {FIRST, SECOND}


def test_resume_drive_only_and_assign_in_selected_folder_ignores_sibling_files(peer):
    assert commit(preview(OTHER, drive_only=True), drive_only=True)["complete"]
    siblings = dict(peer.files)
    assert set(siblings) == {f"{OTHER}/001 Test", f"{OTHER}/002 Test"}
    partial = preview(resume=True, drive_only=True, limit=1)
    assert partial["upload"] == [1] and not partial["skipped"]
    assert not commit(partial, drive_only=True)["complete"]
    resume = preview(resume=True, drive_only=True)
    assert resume["skipped"] == [1] and resume["upload"] == [2]
    assert commit(resume, drive_only=True)["complete"]
    assert not peer.slots
    assert peer.files == {**siblings, FIRST: siblings[f"{OTHER}/001 Test"], SECOND: siblings[f"{OTHER}/002 Test"]}
    assign = preview(resume=True)
    assert assign["assign_existing"] == [1, 2]
    assert commit(assign)["reused"] == [1, 2]
    assert peer.slots == {1: FIRST, 2: SECOND} and peer.counts[0x40] == 4


def test_changed_destination_contents_after_preview_stop_before_write(peer):
    report = preview()
    peer.files[FIRST] = sample_data(b"\x7f\x02" * 48)
    with pytest.raises(ValueError):
        commit(report)
    assert not writes(peer) and not peer.slots
    blocked = preview(resume=True)
    assert blocked["blockers"] and "confirmation_id" not in blocked


def test_replacement_and_restore_bound_to_original_directory(peer):
    assert commit(preview())["complete"]
    originals = dict(peer.files)
    respond = peer.respond

    def reassign(code, args):
        if code != 0x19:
            return respond(code, args)
        path = decode_path(args[1:-4])
        assert path in peer.files and args[-4:] == b"\xff\x00\x01\x01"
        peer.slots[1] = path
        return b"\x01" + bytes(4)

    peer.respond = reassign
    blocked = change.preview(MANIFEST, 1, ALT, request=True, destination=OTHER)
    assert blocked["blockers"] and "confirmation_id" not in blocked
    edit = change.preview(MANIFEST, 1, ALT, request=True, destination=DEST)
    assert edit["before_path"] == FIRST and edit["path"].startswith(f"{DEST}/001 ALT ")
    assert change.upload(edit["confirmation_id"], project_confirmed=True, send=True)["sent"]
    assert peer.slots == {1: edit["path"], 2: SECOND}
    restore = change.preview(MANIFEST, 1, ALT, restore=True, request=True, destination=DEST)
    assert restore["path"] == FIRST and restore["before_path"] == edit["path"]
    assert change.upload(restore["confirmation_id"], project_confirmed=True, send=True)["sent"]
    assert peer.slots == {1: FIRST, 2: SECOND}
    assert set(peer.files) == {FIRST, SECOND, edit["path"]}
    assert all(peer.files[k] == data for k, data in originals.items())
