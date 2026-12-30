"""Synthetic, in-memory project uploads. Never open a MIDI port."""

import binascii
import struct
from unittest.mock import Mock

import pytest
from test_project_songs import calibration, flipped

from digitakt import project_encode, project_write_wire, storage_wire
from digitakt.virtual_storage import VirtualDigitakt

JOB = 0x81020304


@pytest.fixture(scope="module")
def payload():
    return project_encode.encode_saved(calibration(), 128)


class Peer(VirtualDigitakt):
    def __init__(self, payload):
        super().__init__()
        self.payload = payload
        self.received = bytearray()
        self.writer = project_write_wire.ProjectWriter(self)
        self.mutate = lambda code, reply: reply
        self.writer.identify()

    def respond(self, code, args):
        if code == 1:
            return super().respond(code, args)
        if code == 0x57:
            assert args == struct.pack(">I", len(self.payload)) + b"/projects/128\0"
            ack = struct.pack(">BI", 1, JOB)
        elif code == 0x58:
            job, index, crc, length = struct.unpack_from(">IIII", args)
            chunk = args[16:]
            assert job == JOB and index == self.counts[code] - 1
            assert 0 < length == len(chunk) == min(8192, len(self.payload) - len(self.received))
            assert crc == binascii.crc32(chunk, 0xFFFFFFFF)
            self.received.extend(chunk)
            ack = struct.pack(">BIII", 1, job, index, len(self.received))
        else:
            assert code == 0x59
            assert self.received == self.payload
            assert args == struct.pack(">II", JOB, len(self.received))
            ack = b"\x01" + args
        return self.mutate(code, ack)


def test_write_and_commit_once(payload):
    peer = Peer(payload)
    peer.writer.upload(128, payload)
    assert peer.received == payload
    assert len(payload) > 8192
    assert peer.counts == {1: 1, 0x57: 1, 0x58: (len(payload) + 8191) // 8192, 0x59: 1}
    with pytest.raises(ValueError, match="one project"):
        peer.writer.upload(128, payload)
    assert peer.counts[0x57] == 1


@pytest.mark.parametrize("number", [0, 1, 127, 129, True, "128", "/projects/128"])
def test_wrong_address_before_open(payload, number):
    peer = Peer(payload)
    with pytest.raises(ValueError):
        peer.writer.upload(number, payload)
    assert peer.counts == {1: 1}


def test_invalid_image_or_unguarded_writer_before_open(payload):
    peer = Peer(payload)
    for bad in (b"", bytearray(payload), flipped(payload, 12), flipped(payload, 41), payload[:-1]):
        with pytest.raises(ValueError):
            peer.writer.upload(128, bad)
    peer.writer.guard_traffic = False
    with pytest.raises(ValueError, match="guarded"):
        peer.writer.upload(128, payload)
    with pytest.raises(ValueError, match="Identify"):
        project_write_wire.ProjectWriter(peer).upload(128, payload)
    assert peer.counts == {1: 1}


@pytest.mark.parametrize(
    "operation,occurrence,fault",
    [
        (0x57, 1, 0),  # status
        (0x57, 1, "short"),
        (0x57, 1, "extra"),
        (0x58, 1, 0),
        (0x58, 1, 4),  # job
        (0x58, 1, 8),  # block index
        (0x58, 2, 12),  # cumulative bytes
        (0x58, 2, "short"),
        (0x58, 1, "extra"),
        (0x59, 1, 0),
        (0x59, 1, 4),
        (0x59, 1, 8),
        (0x59, 1, "short"),
        (0x59, 1, "extra"),
    ],
)
def test_bad_ack_stops_immediately_without_retry(payload, operation, occurrence, fault):
    peer = Peer(payload)

    def corrupt(code, reply):
        if code != operation or peer.counts[code] != occurrence:
            return reply
        if fault == "short":
            return reply[:-1]
        if fault == "extra":
            return reply + b"x"
        return flipped(reply, fault)

    peer.mutate = corrupt
    with pytest.raises(ValueError, match="commit unconfirmed" if operation == 0x59 else "acknowledgement"):
        peer.writer.upload(128, payload)
    with pytest.raises(ValueError, match="one project"):
        peer.writer.upload(128, payload)
    assert peer.counts[0x57] == 1 and peer.counts[operation] == occurrence
    assert peer.counts[0x59] == int(operation == 0x59)
    if operation == 0x57:
        assert peer.counts[0x58] == 0


@pytest.mark.parametrize("operation", [0x57, 0x58, 0x59])
def test_lost_reply_never_retries_or_commits_after_failed_block(payload, operation):
    peer = Peer(payload)

    def drop(code, reply):
        if code == operation:
            raise TimeoutError
        return reply

    peer.mutate = drop
    with pytest.raises(TimeoutError):
        peer.writer.upload(128, payload)
    assert peer.counts[operation] == 1 and peer.counts[0x59] == int(operation == 0x59)


def test_deadline_after_last_ack_still_forbids_commit(payload):
    peer = Peer(payload)

    def expire(code, reply):
        if code == 0x58 and len(peer.received) == len(payload):
            peer.writer._deadline = 0
        return reply

    peer.mutate = expire
    with pytest.raises(TimeoutError):
        peer.writer.upload(128, payload)
    assert peer.received == payload and peer.counts[0x59] == 0


def test_guarded_session_and_unchanged_read_allowlist(monkeypatch, payload):
    session = Mock()
    monkeypatch.setattr(storage_wire, "_session", session)
    assert project_write_wire.open_writer(timeout=47) is session.return_value
    session.assert_called_once_with(project_write_wire.ProjectWriter, 47)
    peer = Peer(payload)
    assert peer.writer.guard_traffic
    for operation in (0x57, 0x58, 0x59):
        with pytest.raises(ValueError, match="Unsupported"):
            peer.writer._ask(operation)
    assert peer.counts == {1: 1}
