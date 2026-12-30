"""Batch state transitions on the synthetic Mk1 wire peer. No MCP or device access."""

import struct

import pytest
from test_sample_upload import device, writes  # noqa: F401
from test_transfer import MANIFEST, kit  # noqa: F401

from digitakt import sample_batch as batch
from digitakt.upload_codec import sample_data

FIRST = "/incoming/001 Test"
SECOND = "/incoming/002 Test"


@pytest.fixture
def peer(kit, device, monkeypatch):  # noqa: F811
    monkeypatch.setattr(batch, "_pending", None)
    return device


def preview(**options):
    return batch.preview(MANIFEST, request=True, destination="/incoming", **options)


def send(report, *, drive_only=False):
    return batch.upload(report["confirmation_id"], drive_only=drive_only, project_confirmed=True, send=True)


def capacity(peer, storage_id, free):
    respond = peer.respond

    def limited(code, args):
        if code == 0x05 and args == bytes([storage_id]):
            return struct.pack(">BQQ", 1, free, 1_000_000)
        return respond(code, args)

    peer.respond = limited


def test_drive_only_with_foreign_ram_then_assign_without_reupload(peer):
    peer.files["/Kit/Old"] = sample_data(b"\x23\x45" * 48)
    peer.slots[1] = "/Kit/Old"
    original_ram = peer._ram()
    normal = peer.respond
    capacity(peer, 2, 0)
    one = send(preview(drive_only=True, limit=1), drive_only=True)
    assert one["confirmed"] == [1] and one["complete"] is False
    assert peer.files[FIRST][64:] == b"\x00\x01" * 48 and SECOND not in peer.files
    assert peer._ram() == original_ram
    assert peer.counts[0x32] and not peer.counts[0x19]

    blocked = preview(drive_only=True)
    assert blocked["blockers"] and "confirmation_id" not in blocked
    remaining = preview(drive_only=True, resume=True)
    assert remaining["skipped"] == [1] and remaining["upload"] == [2]
    two = send(remaining, drive_only=True)
    assert two["confirmed"] == [2] and two["complete"] is True
    assert peer.files[SECOND][64:] == b"\x00\x02" * 48
    assert peer._ram() == original_ram
    assert peer.counts[0x40] == 2 and not peer.counts[0x19]

    # Simulate opening a fresh project with the same +Drive.
    peer.respond = normal
    peer.slots.clear()
    saved_files = dict(peer.files)
    assign = preview(resume=True)
    assert assign["assign_existing"] == [1, 2] and not assign["upload"]
    result = send(assign)
    assert result["complete"] and result["reused"] == [1, 2]
    assert peer.slots == {1: FIRST, 2: SECOND} and peer.files == saved_files
    assert peer.counts[0x40] == peer.counts[0x19] == 2


def test_interrupted_assignment_leaves_verified_file_for_explicit_resume(peer):
    normal = peer.respond
    peer.respond = lambda op, args: b"\0" if op == 0x19 else normal(op, args)
    first = preview()
    with pytest.raises(ValueError):
        send(first)
    assert not peer.slots and set(peer.files) == {FIRST}
    assert writes(peer).count(0x19) == 1
    peer.respond = normal
    resume = preview(resume=True)
    assert resume["assign_existing"] == [1] and resume["upload"] == [2]
    result = send(resume)
    assert result["complete"] and result["reused"] == [1]
    assert peer.slots == {1: FIRST, 2: SECOND}
    assert peer.counts[0x40] == 2


def test_drive_only_rejects_bad_readback_and_will_not_reuse_corruption(peer):
    normal = peer.respond

    def corrupt(op, args):
        reply = normal(op, args)
        if op == 0x41:
            peer.files[FIRST] = peer.files[FIRST][:-2] + b"\x00\xff"
        return reply

    peer.respond = corrupt
    with pytest.raises(ValueError):
        send(preview(drive_only=True), drive_only=True)
    assert peer.counts[0x32] and not peer.counts[0x19] and SECOND not in peer.files
    failed = writes(peer)
    for drive_only in (True, False):
        blocked = preview(drive_only=drive_only, resume=True)
        assert blocked["blockers"] and "confirmation_id" not in blocked
    assert writes(peer) == failed


@pytest.mark.parametrize("change", ["mode", "ram", "directory"])
def test_drive_only_token_is_bound_to_mode_and_snapshot(peer, change):
    report = preview(drive_only=True)
    if change == "ram":
        peer.files["/Kit/Existing"] = sample_data(bytes(96))
        peer.slots[87] = "/Kit/Existing"
    elif change == "directory":
        peer.incoming = True
    with pytest.raises(ValueError):
        send(report, drive_only=change != "mode")
    assert not writes(peer)


@pytest.mark.parametrize("drive_only,storage_id,free", [(True, 1, 319), (False, 1, 319), (False, 2, 191)])
def test_capacity_covers_entire_remaining_queue_even_with_limit_one(peer, drive_only, storage_id, free):
    # Two files require 2 × (64 + 96) bytes on +Drive and 2 × 96 bytes in RAM.
    capacity(peer, storage_id, free)
    report = preview(drive_only=drive_only, limit=1)
    assert report["blockers"] and "confirmation_id" not in report
    assert not writes(peer)
