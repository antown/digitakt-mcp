"""Failure paths for the saved-project copy operation. All USB sessions are virtual."""

import json
import struct
from dataclasses import replace
from unittest.mock import Mock

import pytest
from mcp.client import Client
from test_project_songs import FIRST, STRIDE, blank_project, calibration, flipped
from test_saved_project import entry
from test_song_wire_roundtrip import SongPeer
from test_transfer import MANIFEST, kit, refresh  # noqa: F401

from digitakt import project_payload, project_songs, project_write_wire, server, song_upload
from digitakt import saved_project as sp
from digitakt.project_encode import encode_saved
from digitakt.transfer import prepare

ARGS = {"project": "Example", "diagnostic": True, "request": True}
WRITE = {"project_confirmed": True, "send": True}


@pytest.fixture
def peer(tmp_path, monkeypatch):
    monkeypatch.setenv("DIGITAKT_ROOT", str(tmp_path.resolve()))
    monkeypatch.setattr(song_upload, "_pending", None)
    device = SongPeer(encode_saved(blank_project(), 39))
    monkeypatch.setattr(sp, "open_reader", lambda **kwargs: device.session(sp.ProjectReader))
    monkeypatch.setattr(
        project_write_wire, "open_writer", lambda **kwargs: device.session(project_write_wire.ProjectWriter)
    )
    return device


def token():
    return song_upload.preview(**ARGS, target_number=40)["confirmation_id"]


async def test_mcp_offline_and_strict_boundary(kit):  # noqa: F811
    async with Client(server.app) as client:
        preview = "preview_song_upload"
        options = {"project": "Example", "manifest": MANIFEST}
        for extra in ({}, {"track": 1}, {"act": 1}):
            reply = await client.call_tool(preview, options | extra)
            assert not reply.is_error
            result = json.loads(reply.content[0].text)
            assert not result["requested"] and not result["sent"] and "confirmation_id" not in result
            assert result["songs"][0]["patterns"] == ["A01"]
        for extra in [
            {"project": "/bad"},
            {"request": 1},
            {"target_number": False},
            {"target_number": 129},
            {"project_number": 0},
            {"track": True},
            {"track": 2},
            {"act": 1, "track": 1},
            {"act": 2},
            {"diagnostic": True},
            {"diagnostic": "true"},
            {"manifest": None},
            {"target_number": 2, "project_number": 2},
        ]:
            assert (await client.call_tool(preview, options | extra)).is_error
        for extra in [{}, {"send": "1"}, {"project_confirmed": 1}, WRITE]:
            assert (await client.call_tool("upload_songs", {"confirmation_id": "x" * 32} | extra)).is_error
        assert (await client.call_tool("read_saved_songs", {"project": "Example", "track": 1})).is_error


def test_free_numbers_only_and_no_other_names(peer):
    report = song_upload.preview(**ARGS)
    assert set(report["available_numbers"]) == set(range(1, 129)) - {39}
    assert "confirmation_id" not in report and not peer.reads
    for target in [39, 0, False, 129]:
        with pytest.raises(ValueError):
            song_upload.preview(**ARGS, target_number=target)
    assert not peer.reads
    peer.projects[40] = encode_saved(blank_project(), 40)
    with pytest.raises(ValueError, match="Ambiguous"):
        song_upload.preview(**ARGS)
    with pytest.raises(ValueError, match="occupied"):
        song_upload.preview(**ARGS, project_number=39, target_number=40)
    with pytest.raises(ValueError, match="not found"):
        song_upload.preview(**ARGS, project_number=41)
    assert peer.counts[0x57] == 0


@pytest.mark.parametrize("header", [(0, 128, 2), (1, 48, 1), (1, 128, 1), (39, 128, 1), (0, 0, 1)])
def test_bad_unpaged_count_or_bounds(header):
    reader = Mock()
    reader._ask.return_value = b"\1" + struct.pack(">III", *header) + entry()
    with pytest.raises(ValueError, match="Incomplete"):
        sp._catalog(reader, complete=True)


def test_empty_record_needs_clear_metadata_and_permissions():
    reader = Mock()
    record = entry("", 40, valid=0, size=0, permissions=0x7E)[:-1] + b"\0"
    for item, free in [
        (record, True),
        (record[:-4] + bytes.fromhex("00120000"), False),
        (record[:-1] + b"\1", False),
        (b"OLD" + record, False),
    ]:
        reader._ask.return_value = b"\1" + struct.pack(">III", 0, 129, 1) + item
        assert song_upload._free(sp._catalog(reader, complete=True), 40) == free


def test_explicit_approval_token_expiration_and_replacement(peer):
    previous = token()
    current = token()
    with pytest.raises(ValueError, match="matching"):
        song_upload.upload(previous, **WRITE)
    assert not song_upload.upload(current)["sent"]
    with pytest.raises(ValueError, match="Confirm"):
        song_upload.upload(current, send=True)
    with pytest.raises(ValueError, match="boolean"):
        song_upload.upload(current, project_confirmed=True, send=1)
    song_upload._pending = replace(song_upload._pending, expires=0)
    with pytest.raises(ValueError, match="expired"):
        song_upload.upload(current, **WRITE)
    assert peer.counts[0x57] == 0


@pytest.mark.parametrize("change", ["target", "source", "directory", "failure", "last_moment"])
def test_changed_state_before_open_cannot_write_or_replay(peer, monkeypatch, change):
    confirmation = token()
    if change == "target":
        peer.projects[40] = encode_saved(blank_project(), 40)
    elif change == "source":
        peer.projects[39] = encode_saved(flipped(blank_project(), 100), 39)
    elif change == "directory":
        peer.projects[52] = encode_saved(blank_project(), 52)
    elif change == "failure":
        monkeypatch.setattr(song_upload.pattern_upload, "_save_backup", Mock(side_effect=OSError("cannot write")))
    else:

        def intercept(name, data):
            peer.projects[40] = encode_saved(blank_project(), 40)
            return name, data

        monkeypatch.setattr(song_upload.pattern_upload, "_save_backup", intercept)
    with pytest.raises((ValueError, OSError)):
        song_upload.upload(confirmation, **WRITE)
    with pytest.raises(ValueError, match="matching"):
        song_upload.upload(confirmation, **WRITE)
    assert peer.counts[0x57] == 0


@pytest.mark.parametrize("damage", ["target", "source", "directory", "lost_ack"])
def test_fails_closed_after_possible_commit_and_does_not_repeat(peer, monkeypatch, damage):
    confirmation = token()
    send = peer.respond

    def fault(code, args):
        value = send(code, args)
        if code == 0x59:
            if damage == "lost_ack":
                raise TimeoutError("no response")
            if damage == "directory":
                peer.projects[52] = encode_saved(blank_project(), 52)
            else:
                number = 39 if damage == "source" else 40
                raw = project_payload.decode_saved(peer.projects[number], number)
                peer.projects[number] = encode_saved(flipped(raw, 100), number)
        return value

    monkeypatch.setattr(peer, "respond", fault)
    peer.allow_write = True
    with pytest.raises(ValueError, match="Do not retry"):
        song_upload.upload(confirmation, **WRITE)
    with pytest.raises(ValueError, match="matching"):
        song_upload.upload(confirmation, **WRITE)
    assert peer.counts[0x57] == peer.counts[0x59] == 1


def test_no_material_no_patterns_no_project_write(peer, kit):  # noqa: F811
    with pytest.raises(ValueError, match="saved pattern or kit"):
        song_upload.preview("Example", MANIFEST, target_number=40, request=True)
    peer.projects[39] = encode_saved(calibration(), 39)
    with pytest.raises(ValueError, match="empty SONG MODE"):
        token()
    assert peer.counts[0x57] == 0


def test_diagnostic_and_extension_keep_unknown_bytes():
    _, guides = song_upload._guides(None, None, None, True)
    source = flipped(calibration(), FIRST - 100)
    second = project_songs.with_songs(source, {16: guides[1]})
    assert second[: FIRST + 15 * STRIDE] == source[: FIRST + 15 * STRIDE]
    assert second[-4:] == source[-4:]
    assert project_songs.describe_songs(second, 16)["rows"][1]["muted_tracks"] == ["MIDI H"]
    first = project_songs.with_songs(blank_project(), {1: {**guides[1], "rows": guides[1]["rows"][:1]}})
    full = project_songs.with_songs(first, guides)
    assert project_songs.describe_songs(full, 1)["end"] == "STOP"
    expected = bytearray(calibration())
    expected[FIRST + 22] = 0
    expected[FIRST + 27 : FIRST + 29] = bytes.fromhex("0001")
    expected[FIRST + 56 : FIRST + 58] = bytes.fromhex("8000")
    assert full == expected
    for offset in (4, 20, 22, 2893, 3000):
        with pytest.raises(ValueError, match="occupied"):
            project_songs.with_songs(flipped(first, FIRST + offset), guides)
    assert project_songs.with_songs(full, guides) == full


def test_repeated_pattern_row_mutes_are_independent_and_csv_is_bound(kit):  # noqa: F811
    table = kit / "Digitakt/Act 1.csv"
    table.write_text(table.read_text() + "2,1,2,A,A01,1,64,120,T4/H,4 16\n")
    refresh(kit)
    plan = prepare(MANIFEST)
    table.write_text(table.read_text().replace("T4/H,4 16", "T3,3"))
    guide = song_upload.track_guide(plan, 1)
    data = project_songs.with_songs(blank_project(), {1: guide})
    saved = project_songs.describe_songs(data, 1)
    assert [r["muted_trigs"] for r in saved["rows"]] == [[1], [4, 16]]
    assert [r["pattern"] for r in saved["rows"]] == ["A01", "A01"]
    with pytest.raises(ValueError, match="mismatched"):
        prepare(MANIFEST)


@pytest.mark.parametrize("bad", [{"bpm": 120.001}, {"repeat": 2}, {"muted_trigs": [0]}, {"length": 1}])
def test_bad_values_are_blocked(bad):
    _, guides = song_upload._guides(None, None, None, True)
    guides[1]["rows"][0].update(bad)
    with pytest.raises(ValueError, match="Unrepresentable"):
        project_songs.render_song(guides[1])


def test_named_copy_requires_confirmed_header_preserves_other_bytes_and_cannot_replay(peer, monkeypatch):
    for bad in ["EXAMPLE", "bad", "A" * 16, "../A", "A ", ""]:
        with pytest.raises(ValueError, match="distinct"):
            song_upload.preview(**ARGS, target_number=40, copy_name=bad)
    assert not peer.reads
    with pytest.raises(ValueError, match="name field"):
        song_upload.preview(**ARGS, target_number=40, copy_name="TEST 1")
    raw = bytearray(blank_project())
    raw[8:24] = b"EXAMPLE\0SIC\0".ljust(16, b"\0")
    peer.projects[39] = encode_saved(bytes(raw), 39)
    live = song_upload.preview(**ARGS, target_number=40, copy_name="TEST 1")
    assert not live["same_name"]
    send = peer.respond

    def catalog_names(code, args):
        value = send(code, args)
        if code == 0x53:
            return value.replace(entry("EXAMPLE", 40), entry("TEST 1", 40))
        return value

    monkeypatch.setattr(peer, "respond", catalog_names)
    peer.allow_write = True
    result = song_upload.upload(live["confirmation_id"], **WRITE)
    assert result["sent"] and result["source_unchanged"] and result["copy_verified"]
    assert result["target_project"] == "TEST 1" and result["comparisons"][1]["stored_fields_match"]
    copied = project_payload.decode_saved(peer.projects[40], 40)
    assert copied[8:24] == b"TEST 1".ljust(16, b"\0")
    assert copied[24:FIRST] == raw[24:FIRST]
    assert copied[FIRST + STRIDE :] == raw[FIRST + STRIDE :]
    with pytest.raises(ValueError, match="matching"):
        song_upload.upload(live["confirmation_id"], **WRITE)
    with pytest.raises(ValueError, match="already in use"):
        song_upload.preview(**ARGS, target_number=41, copy_name="TEST 1")


def test_only_planned_fx_allowed_and_no_changes_to_original(kit):  # noqa: F811
    original = prepare(MANIFEST)
    fx = {"A01": {"delay_feedback": 22}}
    plan, guides = song_upload._guides(MANIFEST, 1, None, False, fx)
    assert plan.packets != original.packets
    with pytest.raises(ValueError, match="saved FX"):
        song_upload.preview("Example", MANIFEST, track=1, shared_fx={"A02": fx["A01"]})
    from digitakt import pattern_builder as pb
    from digitakt.patterns import decode_pattern

    raw = bytearray(blank_project())
    pattern = decode_pattern(plan.packets["A01"])[0]
    ps, ks = pb.PATTERN_SIZEOF[9], pb.KIT_SIZEOF[9]
    p, k = project_payload._PATTERN, project_payload._KIT
    raw[p : p + ps], raw[k : k + ks] = pattern[:ps], pattern[ps:]
    with pytest.raises(ValueError, match="differs"):
        song_upload._build(bytes(raw), original, guides, 40)
    copy = project_payload.decode_saved(song_upload._build(bytes(raw), plan, guides, 40), 40)
    assert copy[:FIRST] == raw[:FIRST]
    with pytest.raises(ValueError, match="already match"):
        song_upload._build(copy, plan, guides, 41)


def test_saved_two_banks_one_song_without_mutes():
    """Synthetic 0089 image. Check all row bytes and the A16 to B01 boundary independently."""
    raw = bytearray(blank_project())
    raw[8:24] = b"EXAMPLE".ljust(16, b"\0")
    rows = [
        {"row": i + 1, "pattern": f"{bank}{i % 16 + 1:02}", "repeat": 1, "length": 64, "bpm": 88, "muted_trigs": []}
        for i, bank in enumerate("A" * 16 + "B" * 16)
    ]
    guide = {"act": None, "rows": rows, "end": "STOP"}
    encoded = song_upload._build(bytes(raw), None, {1: guide}, 40, source_label="EXAMPLE", copy_name="LIVE")
    saved = project_payload.decode_saved(encoded, 40)
    expected = raw.copy()
    expected[8:24] = b"LIVE".ljust(16, b"\0")
    for number in range(32):
        pos = FIRST + 20 + 29 * number
        expected[pos : pos + 11] = bytes([number]) + bytes.fromhex("00 00 0000 2940 0000 0040")
    expected[FIRST + 2891 : FIRST + 2894] = bytes.fromhex("0020fe")
    assert saved == expected
    actual = project_songs.describe_songs(saved, 1)
    assert actual["row_counts"] == [32] + [0] * 15
    assert [r["pattern"] for r in actual["rows"][15:17]] == ["A16", "B01"]
    assert project_songs.compare_guide(actual, guide)["stored_fields_match"]
    actual["rows"][0]["track_mask"] = "ffff"
    # Simulate the old reader returning no muted tracks despite a raw FFFF.
    report = project_songs.compare_guide(actual, guide)
    assert not report["stored_fields_match"]
    assert report["different_rows"][0]["fields"]["track_mask"] == {"expected": "0000", "saved": "ffff"}


@pytest.mark.parametrize("fresh", [True, False])
def test_dense_catalog_only_offers_verified_next_number(peer, monkeypatch, fresh):
    original = peer.respond
    prefix = b"\x01" + struct.pack(">III", 0, 40, 39)
    listing = prefix + b"".join(entry("EXAMPLE", n) for n in range(1, 40))

    def respond(code, args):
        if code == 0x53:
            return listing
        return original(code, args)

    monkeypatch.setattr(peer, "respond", respond)
    # A missing entry alone is insufficient even when LIST ends at the next number.
    peer.projects[40] = encode_saved(blank_project(), 40)
    with pytest.raises(ValueError, match="vacant"):
        song_upload.preview(**ARGS, project_number=39)
    with pytest.raises(ValueError, match="occupied"):
        song_upload.preview(**ARGS, project_number=39, target_number=41)
    header = bytearray(peer.projects[40])
    header[17:21] = b"\xff" * 4
    peer.projects[40] = bytes(header)
    with pytest.raises(ValueError, match="cleared"):
        song_upload.preview(**ARGS, project_number=39, target_number=40)
    # A deleted project can retain song bytes past the cleared header.
    import zlib

    from digitakt.project_encode import _compress_block

    data = bytes(len(blank_project())) if fresh else bytes(48) + calibration()[48:]
    size = 32768
    stream = bytearray()
    for pos in range(0, len(data), size):
        block = _compress_block(data[pos : pos + size])
        stream.extend(struct.pack(">I", len(block)) + block)
    stream.extend(bytes(4))
    trailer = struct.pack(">III", zlib.crc32(stream, 0xFFFFFFFF), len(stream), 0xAAA1DAAA)
    erased = bytes(header[:31] + stream + trailer)
    peer.projects[40] = flipped(erased, -12)
    with pytest.raises(ValueError, match="CRC"):
        song_upload.preview(**ARGS, project_number=39, target_number=40)
    peer.projects[40] = erased
    assert song_upload.preview(**ARGS, project_number=39)["available_numbers"] == [40]
    pending = song_upload.preview(**ARGS, project_number=39, target_number=40)["confirmation_id"]
    peer.projects[40] = encode_saved(blank_project(), 40)
    with pytest.raises(ValueError, match="vacant"):
        song_upload.upload(pending, **WRITE)
    assert peer.counts[0x57] == 0


def test_local_mute_repair_binds_original_and_limits_changes(monkeypatch):
    writer = project_write_wire.ProjectWriter(Mock())
    stub = Mock()
    monkeypatch.setattr(writer, "_send", stub)
    old = bytearray(calibration())
    old[8:24] = b"EXAMPLE".ljust(16, b"\0")
    backup = encode_saved(bytes(old), 40)
    fixed = old.copy()
    fixed[FIRST + 27 : FIRST + 29] = bytes(2)
    fixed[FIRST + 56 : FIRST + 58] = bytes(2)
    new = encode_saved(bytes(fixed), 40)
    args = (40, "EXAMPLE", backup)
    options = {"inactive_project_confirmed": True}
    with pytest.raises(ValueError, match="inactive"):
        writer.repair_row_mutes(*args, new)
    with pytest.raises(ValueError, match="name"):
        writer.repair_row_mutes(40, "OTHER", backup, new, **options)
    with pytest.raises(ValueError, match="No row"):
        writer.repair_row_mutes(*args, backup, **options)
    for pos in (100, FIRST - STRIDE + 27, FIRST + 26, FIRST + 29, FIRST + 85, FIRST + STRIDE + 27):
        with pytest.raises(ValueError, match="Only SONG 1"):
            writer.repair_row_mutes(*args, encode_saved(flipped(bytes(fixed), pos), 40), **options)
    read = Mock(return_value=new)
    monkeypatch.setattr(sp, "read_saved", read)
    with pytest.raises(ValueError, match="changed"):
        writer.repair_row_mutes(*args, new, **options)
    stub.assert_not_called()
    read.return_value = backup
    writer.repair_row_mutes(*args, new, **options)
    read.assert_called_with(writer, "EXAMPLE", number=40)
    stub.assert_called_once_with(40, new)
