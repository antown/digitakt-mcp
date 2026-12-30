"""Synthetic, already-unpacked replies. No transports, MIDI devices or real samples."""

import struct
from unittest.mock import Mock, call

import pytest

from digitakt.inventory import drive, read_ram

HASH = 0xF1234567
SIZE = 0x1234


def snapshot(entries=None, tracks=None):
    entries = entries or {}
    tracks = tracks or {}
    packed = bytearray(struct.pack(">I", 127))
    for number in range(1, 128):
        digest, size, used = entries.get(number, (0, 0, 0))
        packed.extend(struct.pack(">IIHB", digest, size, number, used))
    packed.extend(struct.pack(">I", 8))
    for track in range(1, 9):
        packed.extend(struct.pack(">IIH", *tracks.get(track, (0, 0, 0))))
    return bytes(packed)


def location(path, digest=HASH, size=SIZE):
    return b"\x01" + struct.pack(">II", size, digest) + path.encode("cp1252") + b"\0"


def reader_for(payload):
    reader = Mock(spec_set=["ram", "sample_path", "directory"])
    reader.ram.return_value = payload
    reader.sample_path.side_effect = AssertionError("Unexpected path lookup")
    reader.directory.side_effect = AssertionError("Unexpected directory query")
    return reader


def test_empty_ram_with_assigned_but_unloaded_tracks():
    reader = reader_for(snapshot(tracks={n: (0, 0, n) for n in range(1, 9)}))
    result = read_ram(reader)
    assert result["capacity"] == 127
    assert result["free_numbers"] == list(range(1, 128))
    assert result["occupied"] == result["unresolved"] == result["view_ram"] == []
    assert result["tracks"] == {f"T{i}": {"number": i, "loaded": False} for i in range(1, 9)}
    assert reader.ram.call_count == 2
    reader.sample_path.assert_not_called()


def test_mixed_ram_preserves_unused_audio_and_track_references():
    reader = reader_for(
        snapshot(
            entries={1: (HASH, SIZE, 0), 127: (42, 600, 1)},
            tracks={8: (42, 600, 127)},
        )
    )
    reader.sample_path.side_effect = [location("/A/Café"), location("/B/Clap", 42, 600)]
    result = read_ram(reader)
    assert result["free_numbers"] == list(range(2, 127))
    assert result["occupied"] == [
        {"number": 1, "hash": HASH, "size": SIZE, "used": False, "path": "/A/Café"},
        {"number": 127, "hash": 42, "size": 600, "used": True, "path": "/B/Clap"},
    ]
    assert result["view_ram"] == [{"number": 1, "file": "Café"}, {"number": 127, "file": "Clap"}]
    assert result["content_verified"] is False
    assert result["unresolved"] == []
    assert result["tracks"]["T8"] == {"number": 127, "loaded": True}
    assert reader.method_calls == [call.ram(), call.sample_path(HASH, SIZE), call.sample_path(42, 600), call.ram()]


def test_failed_lookup_is_occupied_and_blocks_partial_name_map():
    reader = reader_for(snapshot(entries={2: (HASH, SIZE, 0), 19: (42, 600, 0)}))
    reader.sample_path.side_effect = [location("/A/Kick"), b"\0"]
    result = read_ram(reader)
    assert result["view_ram"] is None
    assert result["unresolved"] == [19]
    assert result["occupied"][1]["number"] == 19
    assert result["occupied"][1]["path"] is None
    assert set(result["free_numbers"]) == set(range(1, 128)) - {2, 19}


@pytest.mark.parametrize(
    "offset,bad",
    [
        (0, struct.pack(">I", 126)),
        (0, struct.pack(">I", 128)),
        (12, b"\x00\x00"),
        (12, b"\x00\x02"),
        (23, b"\x00\x01"),
        (14, b"\x02"),
        (14, b"\x01"),
        (4, struct.pack(">I", HASH)),
        (1398, b"\x00\x80"),
        (1398, b"\x00\x7e"),
        (1401, struct.pack(">I", 7)),
        (1401, struct.pack(">I", 9)),
    ],
)
def test_corrupt_layout_is_rejected(offset, bad):
    raw = bytearray(snapshot())
    raw[offset : offset + len(bad)] = bad
    with pytest.raises(ValueError):
        read_ram(reader_for(bytes(raw)))


@pytest.mark.parametrize("cut", [0, 1, 4, 12, 14, 1400, 1401, 1404, 1405, 1484])
def test_truncated_snapshot(cut):
    with pytest.raises(ValueError):
        read_ram(reader_for(snapshot()[:cut]))


def test_swapped_entries_are_not_a_canonical_snapshot():
    raw = snapshot()
    with pytest.raises(ValueError):
        read_ram(reader_for(raw[:4] + raw[15:26] + raw[4:15] + raw[26:]))


@pytest.mark.parametrize("track", [(HASH, SIZE + 2, 1), (HASH + 1, SIZE, 1), (HASH, SIZE, 2), (HASH, SIZE, 0)])
def test_loaded_track_requires_the_same_hash_size_and_number(track):
    reader = reader_for(snapshot({1: (HASH, SIZE, 1)}, {1: track}))
    reader.sample_path.side_effect = [location("/Drums/Kick")]
    with pytest.raises(ValueError):
        read_ram(reader)


def test_changed_during_lookup():
    reader = reader_for(None)
    reader.ram.side_effect = [snapshot({1: (HASH, SIZE, used)}) for used in (0, 1)]
    reader.sample_path.side_effect = [location("/Drums/Kick")]
    with pytest.raises(ValueError):
        read_ram(reader)
    assert reader.ram.call_count == 2


def test_repeated_sample_is_resolved_once_per_snapshot():
    reader = reader_for(snapshot({1: (HASH, SIZE, 0), 2: (HASH, SIZE, 1)}))
    reader.sample_path.side_effect = [location("/A/Kick"), location("/B/Kick")]
    for path in ("/A/Kick", "/B/Kick"):
        assert [row["path"] for row in read_ram(reader)["occupied"]] == [path, path]
    assert reader.sample_path.call_count == 2


@pytest.mark.parametrize(
    "answer",
    [
        b"",
        b"\x01",
        b"\x02" + location("/A/Kit")[1:],
        location("/"),
        location("/A/Kit")[:-1],
        location("/A/Kit") + b"\x00",
        location("/A/Kit", digest=HASH + 1),
        location("/A/Kit", size=SIZE + 1),
        location("../A/Kit"),
    ],
)
def test_malformed_or_wrong_path_reply(answer):
    reader = reader_for(snapshot({7: (HASH, SIZE, 1)}))
    reader.sample_path.side_effect = [answer]
    with pytest.raises(ValueError):
        read_ram(reader)


def entry(name, *, directory=False):
    metadata = (0, 0, 0, b"D") if directory else (HASH, SIZE, 0, b"F")
    return struct.pack(">IIBc", *metadata) + name.encode("cp1252") + b"\0"


def test_drive_root_names_are_optional():
    reader = reader_for(None)
    reader.directory.side_effect = [entry("Samples", directory=True) + entry("Kick")]
    assert drive(reader, "/") == [
        {"name": "Samples", "kind": "directory", "hash": 0, "size": 0, "protected": False},
        {"name": "Kick", "kind": "file", "hash": HASH, "size": SIZE, "protected": False},
    ]
    reader.directory.assert_called_once_with(b"/\0")


def test_drive_exact_parent_and_resolve_files_only():
    reader = reader_for(None)
    contents = {
        b"/\0": entry("Samples", directory=True),
        b"/Samples\0": entry("Étage", directory=True),
        b"/Samples/\xc9tage\0": entry("More", directory=True) + entry("Kick"),
    }
    reader.directory.side_effect = contents.__getitem__
    reader.sample_path.side_effect = [location("/Samples/Étage/Kick")]
    rows = drive(reader, "/Samples/Étage", resolve_names=True)
    assert call(b"/Samples\0") in reader.directory.call_args_list
    assert rows[1]["resolved_path"] == "/Samples/Étage/Kick"
    reader.sample_path.assert_called_once_with(HASH, SIZE)


@pytest.mark.parametrize("parent", [b"", entry("Kit"), entry("Kits", directory=True), entry("kit", directory=True)])
def test_missing_or_inexact_directory_cannot_look_empty(parent):
    reader = reader_for(None)
    reader.directory.side_effect = [parent, b""]
    with pytest.raises(ValueError):
        drive(reader, "/Kit")


def test_reject_oversized_resolution_before_lookups():
    reader = reader_for(None)
    reader.directory.side_effect = [b"".join(entry(f"Sample {i}") for i in range(128))]
    with pytest.raises(ValueError):
        drive(reader, "/", resolve_names=True)
    reader.sample_path.assert_not_called()


def test_empty_subdirectory_must_exist():
    reader = reader_for(None)
    reader.directory.side_effect = [entry("Kit", directory=True), b""]
    assert drive(reader, "/Kit") == []
    assert reader.directory.call_args_list == [call(b"/\0"), call(b"/Kit\0")]


def test_malformed_path_stops_before_root_listing():
    reader = reader_for(None)
    for invalid in ("../Kit", "/Kit/../A", "/Kit" * 33):
        with pytest.raises(ValueError):
            drive(reader, invalid)
    reader.directory.assert_not_called()
