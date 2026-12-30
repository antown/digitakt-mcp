"""Exercise the virtual +Drive only. No MIDI ports or host folders."""

import struct

import pytest

from digitakt.drive_listing import decode_directory, decode_path, encode_path
from digitakt.virtual_storage import VirtualDigitakt


def ls(peer, path):
    return decode_directory(peer.respond(0x10, encode_path(path)))


def mkdir(peer, path):
    assert peer.respond(0x11, encode_path(path)) == b"\x01"


def stage(peer, path):
    data = struct.pack(">BBHII", 0, 0, 0, 2, 48000).ljust(64, b"\0") + b"\x01\x02"
    response = peer.respond(0x40, struct.pack(">I", len(data)) + encode_path(path))
    ok, handle, length = struct.unpack(">BII", response)
    assert ok == 1 and length == len(data)
    assert peer.respond(0x42, struct.pack(">III", handle, length, 0) + data) == b"\x01"
    return struct.pack(">II", handle, length)


def test_nested_empty_folders_and_cp1252_sample_survive_reconnect():
    peer = VirtualDigitakt()
    mkdir(peer, "/My Kit")
    mkdir(peer, "/My Kit/Café")
    mkdir(peer, "/My Kit/Other")
    assert [row["name"] for row in ls(peer, "/")] == ["My Kit"]
    assert [row["name"] for row in ls(peer, "/My Kit")] == ["Café", "Other"]
    assert not peer.incoming and not ls(peer, "/My Kit/Café")
    path = "/My Kit/Café/001 Kick – 1"
    assert peer.respond(0x41, stage(peer, path)) == b"\x01"
    peer.reset_sequence()
    assert not ls(peer, "/My Kit/Other")
    (entry,) = ls(peer, "/My Kit/Café")
    assert entry["name"] == "001 Kick – 1" and entry["kind"] == "file"
    lookup = peer.respond(0x23, struct.pack(">II", entry["hash"], entry["size"]))
    assert decode_path(lookup[9:]) == path
    assert peer.respond(0x41, stage(peer, "/My Kit/Other/001 Kick – 1")) == b"\x01"
    assert len(peer.files) == 2


@pytest.mark.parametrize("operation", [mkdir, stage])
@pytest.mark.parametrize(
    "path", ["/", "/missing/name", "/Kit/Kick.wav/Bus", "/kit", "/Kit/perc", "/Kit/KICK", "/Kit/kick.WAV"]
)
def test_missing_parent_and_aliases_do_not_overwrite_files_or_folders(operation, path):
    peer = VirtualDigitakt()
    mkdir(peer, "/Kit")
    mkdir(peer, "/Kit/Perc")
    peer.files["/Kit/Kick.wav"] = b"existing"
    before = peer.files.copy(), peer.folders.copy()
    with pytest.raises(ValueError):
        operation(peer, path)
    assert (peer.files, peer.folders) == before


def test_commit_rechecks_parent_after_staging():
    peer = VirtualDigitakt()
    mkdir(peer, "/Kit")
    args = stage(peer, "/Kit/001 Kick")
    peer.folders.clear()
    with pytest.raises(ValueError, match="Missing"):
        peer.respond(0x41, args)
    assert not peer.files


def test_legacy_empty_directory_and_implicit_parents():
    peer = VirtualDigitakt()
    peer.incoming = True
    assert not ls(peer, "/incoming")
    peer.incoming = False
    assert not ls(peer, "/")
    peer.files["/Kit/Sub/001 Kick"] = b"existing"
    assert ls(peer, "/Kit")[0]["name"] == "Sub"
    with pytest.raises(ValueError):
        mkdir(peer, "/Kit")
    mkdir(peer, "/Kit/Sub/Other")
