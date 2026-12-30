"""MCP tool calls through real storage frames to a synthetic Mk1. No MIDI ports."""

import json
import struct
import zlib
from contextlib import contextmanager

from test_project_songs import FIRST, STRIDE, blank_project
from test_saved_project import JOB, chunk, entry
from test_transfer import MANIFEST, kit  # noqa: F401

from digitakt import pattern_builder as pb
from digitakt import project_payload as pp
from digitakt import project_write_wire, server
from digitakt import saved_project as sp
from digitakt.patterns import decode_pattern
from digitakt.project_encode import encode_saved
from digitakt.transfer import prepare
from digitakt.virtual_storage import VirtualDigitakt

BLOCK = 8192
WRITE_JOB = JOB + 1


class SongPeer(VirtualDigitakt):
    def __init__(self, source):
        super().__init__()
        self.projects = {39: source}
        self.reads = []
        self.allow_write = False

    @contextmanager
    def session(self, client):
        self.reset_sequence()
        reader = client(self)
        reader.identify()
        yield reader
        assert self._mode is None

    def respond(self, code, args):
        if self._mode == "read":
            assert code in (0x55, 0x56)
        elif self._mode == "write":
            assert code in (0x58, 0x59)
        else:
            assert code in (1, 2, 3, 0x17, 0x53, 0x54, 0x57)
        if code in (1, 2, 3, 0x17):
            return super().respond(code, args)
        if code == 0x53:
            assert args == b"/projects\0" + bytes(8) + b"\x01"
            entries = [entry("EXAMPLE", number) for number in self.projects]
            return b"\x01" + struct.pack(">III", 0, 129, len(entries)) + b"".join(entries)
        if code == 0x54:
            options = struct.pack(">IB", BLOCK, 1)
            paths = {f"/projects/{n}".encode() + b"\0" + options: n for n in self.projects}
            number = paths[args]
            self.reads.append(number)
            self._mode = "read"
            self.body = self.projects[number]
            self.seq = 0
            return struct.pack(">BI", 1, JOB) + options
        if code == 0x55:
            assert args == struct.pack(">II", JOB, self.seq)
            pos = self.seq * BLOCK
            assert pos < len(self.body)
            self.seq += 1
            return chunk(self.seq - 1, self.body[pos : pos + BLOCK], last=int(pos + BLOCK >= len(self.body)))
        if code == 0x56:
            assert args == struct.pack(">I", JOB)
            assert self.seq * BLOCK >= len(self.body)
            self._mode = None
            return struct.pack(">BII", 1, JOB, len(self.body))

        assert self.allow_write and 40 not in self.projects
        if code == 0x57:
            assert args[4:] == b"/projects/40\0"
            self.size = struct.unpack_from(">I", args)[0]
            self._mode = "write"
            self._buffer.clear()
            return struct.pack(">BI", 1, WRITE_JOB)
        if code == 0x58:
            job, index, crc, length = struct.unpack_from(">IIII", args)
            assert job == WRITE_JOB and index * BLOCK == len(self._buffer)
            assert len(args[16:]) == length == min(BLOCK, self.size - len(self._buffer))
            assert length > 0 and crc == zlib.crc32(args[16:], 0xFFFFFFFF)
            self._buffer.extend(args[16:])
            return struct.pack(">BIII", 1, job, index, len(self._buffer))
        assert code == 0x59 and args == struct.pack(">II", WRITE_JOB, self.size)
        assert len(self._buffer) == self.size
        self.projects[40] = bytes(self._buffer)
        self._mode = None
        return b"\x01" + args


def test_song_copy_roundtrip_with_duplicate_names(kit, monkeypatch):  # noqa: F811
    plan = prepare(MANIFEST)
    pattern, _, _ = decode_pattern(plan.packets["A01"])
    split = pb.PATTERN_SIZEOF[9]
    raw = bytearray(blank_project())
    raw[pp._PATTERN : pp._PATTERN + split] = pattern[:split]
    raw[pp._KIT : pp._KIT + pb.KIT_SIZEOF[9]] = pattern[split:]
    source = encode_saved(bytes(raw), 39)
    peer = SongPeer(source)
    monkeypatch.setattr(sp, "open_reader", lambda *, timeout=60: peer.session(sp.ProjectReader))
    monkeypatch.setattr(
        project_write_wire, "open_writer", lambda *, timeout=120: peer.session(project_write_wire.ProjectWriter)
    )
    args = {"project": "EXAMPLE", "manifest": MANIFEST, "track": 1, "request": True}
    preview = json.loads(server.preview_song_upload(**args, target_number=40))
    token = preview["confirmation_id"]
    assert len(token) == 32 and not preview["sent"]
    assert preview["source_number"] == 39 and preview["target_number"] == 40
    assert peer.reads and set(peer.reads) == {39}
    assert peer.projects == {39: source}

    peer.reads.clear()
    peer.allow_write = True
    uploaded = json.loads(server.upload_songs(confirmation_id=token, project_confirmed=True, send=True))
    peer.allow_write = False
    assert uploaded["sent"] and uploaded["source_unchanged"] and uploaded["copy_verified"]
    assert uploaded["comparisons"]["1"]["stored_fields_match"] and not uploaded["playback_verified"]
    assert peer.reads == [39, 40, 39]
    (backup,) = (kit.parent / "work/digitakt-backups").glob("*.payload")
    assert backup == kit.parent / uploaded["backup"] and backup.read_bytes() == source
    assert uploaded["backup_sha256"] == preview["source_sha256"]
    assert peer.projects.keys() == {39, 40} and peer.projects[39] == source
    copied = pp.decode_saved(peer.projects[40], 40)
    # A01 once, 120 BPM, T1 muted, 64 steps, END STOP. Nothing else may change.
    expected_song = raw[FIRST : FIRST + STRIDE]
    expected_song[20:31] = bytes.fromhex("00 00 00 0000 3840 0001 0040")
    expected_song[2891:2894] = b"\x00\x01\xfe"
    assert copied[:FIRST] == raw[:FIRST]
    assert copied[FIRST : FIRST + STRIDE] == expected_song
    assert copied[FIRST + STRIDE :] == raw[FIRST + STRIDE :]

    peer.reads.clear()
    report = json.loads(server.read_saved_songs(**args, project_number=40, song=1))
    assert peer.reads == [40] and report["project_number"] == 40
    assert report["comparison"]["stored_fields_match"]
    assert report["comparison"]["saved_rows"] == 1
    assert report["rows"][0]["muted_tracks"] == ["T1"] and report["end"] == "STOP"
    assert set(peer.counts) == {1, 2, 3, 0x17, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59}
    assert peer.counts[0x57] == peer.counts[0x59] == 1
    assert peer.counts[0x58] == (len(peer.projects[40]) + BLOCK - 1) // BLOCK
    assert not peer.slots and not peer.files and not peer.folders
    assert prepare(MANIFEST).manifest_sha256 == plan.manifest_sha256
