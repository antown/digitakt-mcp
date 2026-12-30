"""Synthetic USB storage peer. No MIDI ports or user project files."""

import struct

import pytest

from digitakt import saved_project as saved
from digitakt import storage_wire as wire
from digitakt.virtual_storage import VirtualDigitakt

JOB = 0x81020304
NAME = "café"
BODY = (bytes(range(256)) * 87)[:22042]
PREFIX = b"\x01" + bytes(12)


def entry(label="CAFÉ", index=39, *, valid=1, sub=0, size=4194304, permissions=0xFF):
    return label.encode("cp1252") + b"\0" + struct.pack(">BBIIHBB", sub, 2, index, size, permissions, valid, 1)


def chunk(seq, data, *, handle=JOB, last=1):
    return struct.pack(">BIIIBII", 1, handle, seq, 1000 if last else 0, last, 0, len(data)) + data


class Peer(VirtualDigitakt):
    def __init__(self):
        super().__init__()
        self.listing = PREFIX + entry("OTHER", 1) + entry() + entry("", 128, valid=0)
        self.overrides = {}
        self.reader = saved.ProjectReader(self)
        self.reader.identify()

    def respond(self, code, args):
        if (code, self.counts[code]) in self.overrides:
            return self.overrides[code, self.counts[code]]
        if code == 0x53:
            assert args == b"/projects\0" + bytes(8) + b"\x01"
            return self.listing
        if code == 0x54:
            assert args == b"/projects/39\0" + struct.pack(">IB", 8192, 1)
            return struct.pack(">BIIB", 1, JOB, 8192, 1)
        if code == 0x55:
            handle, seq = struct.unpack(">II", args)
            assert handle == JOB and seq == self.counts[code] - 1
            if not seq:
                return b"\x01" + b"\xff" * 17 + bytes(4)
            return chunk(seq, BODY[(seq - 1) * 8192 : seq * 8192], last=int(seq == 3))
        if code == 0x56:
            assert args == struct.pack(">I", JOB)
            return struct.pack(">BII", 1, JOB, len(BODY))
        assert code in (1, 2, 3, 0x17)
        return super().respond(code, args)


def test_read_compressed_project_without_exposing_other_names(capsys):
    peer = Peer()
    peer.overrides[0x53, 2] = PREFIX + entry() + entry("CHANGED", 1)
    assert saved.read_saved(peer.reader, NAME) == BODY
    assert peer.counts == {1: 1, 2: 2, 3: 2, 0x17: 2, 0x53: 2, 0x54: 1, 0x55: 4, 0x56: 1}
    assert capsys.readouterr() == ("", "")


def test_first_chunk_can_carry_data_and_short_chunk_is_not_eof():
    peer = Peer()
    peer.overrides[0x55, 1] = chunk(0, b"x", last=0)
    peer.overrides[0x56, 1] = struct.pack(">BII", 1, JOB, len(BODY) + 1)
    assert saved.read_saved(peer.reader, NAME) == b"x" + BODY


def test_resolve_only_matches_the_full_name():
    peer = Peer()
    peer.listing = PREFIX + entry("CAFÉ 2") + entry("Café", 128)
    assert saved.resolve(peer.reader, "CaFÉ") == 128
    assert peer.counts[0x54] == 0


@pytest.mark.parametrize("name", [None, 39, "", "..", "/projects/39", "x\0", "💡", "A" * 33])
def test_bad_names_never_reach_device(name):
    peer = Peer()
    with pytest.raises(ValueError):
        saved.read_saved(peer.reader, name)
    assert peer.counts == {1: 1}


@pytest.mark.parametrize(
    "records",
    [
        b"",
        entry("CAFÉ2"),
        entry(valid=0),
        entry(sub=1),
        entry(size=0),
        entry(index=0),
        entry(index=129),
        entry() + entry("OTHER"),
        entry() + entry(NAME, 2),
        entry()[:-1],
        entry() + b"trailing",
        b"\x81" + entry(),
    ],
)
def test_invalid_or_ambiguous_directory_fails_before_open(records):
    peer = Peer()
    peer.listing = PREFIX + records
    with pytest.raises(ValueError) as error:
        saved.read_saved(peer.reader, NAME)
    assert peer.counts[0x54] == 0 and "OTHER" not in str(error.value)


@pytest.mark.parametrize(
    "code,count,reply",
    [
        (0x54, 1, struct.pack(">BIIB", 1, JOB, 8192, 0)),
        (0x55, 1, b"\x00"),
        (0x55, 2, chunk(1, b"")),
        (0x55, 2, chunk(2, b"x")),
        (0x55, 2, chunk(1, b"x", handle=7)),
        (0x55, 2, chunk(1, b"x", last=2)),
        (0x55, 2, chunk(1, b"x")[:-1]),
        (0x55, 2, chunk(1, bytes(8193))),
        (0x56, 1, struct.pack(">BII", 1, JOB, len(BODY) - 1)),
        (0x56, 1, struct.pack(">BII", 1, JOB + 1, len(BODY))),
        (0x56, 1, struct.pack(">BII", 1, JOB, len(BODY)) + b"x"),
    ],
)
def test_bad_transfer_always_closes_exact_job_once(code, count, reply):
    peer = Peer()
    peer.overrides[code, count] = reply
    with pytest.raises(ValueError):
        saved.read_saved(peer.reader, NAME)
    assert peer.counts[0x56] == 1


@pytest.mark.parametrize(
    "code,reply",
    [
        (2, b"0088\x001.51\0"),
        (3, b"abcd"),
        (0x17, bytes(1485)),
        (0x53, PREFIX + entry(permissions=1)),
        (0x53, PREFIX + entry(index=40)),
    ],
)
def test_recheck_device_ram_and_target_entry(code, reply):
    peer = Peer()
    peer.overrides[code, 2] = reply
    with pytest.raises(ValueError):
        saved.read_saved(peer.reader, NAME)
    assert peer.counts[0x56] == 1


def test_no_unguarded_session_or_unverified_device():
    peer = Peer()
    with pytest.raises(ValueError, match="guarded"):
        saved.read_saved(wire.Reader(peer), NAME)
    peer.overrides[3, 1] = bytes(4)
    with pytest.raises(ValueError, match="uniquely"):
        saved.read_saved(peer.reader, NAME)
    assert peer.counts[0x53] == 0


def test_timeout_still_closes_reader(monkeypatch):
    peer = Peer()
    initial = peer.respond

    def expire(code, args):
        if code == 0x54:
            peer.reader._deadline = 0
        return initial(code, args)

    monkeypatch.setattr(peer, "respond", expire)
    with pytest.raises(TimeoutError):
        saved.read_saved(peer.reader, NAME)
    assert peer.counts[0x55] == 0 and peer.counts[0x56] == 1
