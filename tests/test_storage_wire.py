"""Synthetic storage exchanges only. No MIDI backend or actual sleep."""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import mido
import pytest

from digitakt import storage_wire as wire

PING = bytes.fromhex("F0 00 20 3C 10 00 00 00 00 00 00 01 F7")
MK1_REPLY = bytes.fromhex("F0 00 20 3C 10 00 04 12 34 00 00 01 0C F7")
RAM_QUERY = bytes.fromhex("F0 00 20 3C 10 00 03 00 01 00 00 17 7F 7F 60 7F 7F F7")


def frame(payload):
    """Independent encoder for synthetic replies, with high bits in MSB-first order."""
    data = bytearray.fromhex("F0 00 20 3C 10 00")
    for pos in range(0, len(payload), 7):
        group = payload[pos : pos + 7]
        data.append(sum(64 >> i for i, b in enumerate(group) if b >= 128))
        data.extend(b % 128 for b in group)
    return bytes(data) + b"\xf7"


def reply(sequence, code, payload):
    return frame(b"\x12\x34" + sequence.to_bytes(2, "big") + bytes([code | 128]) + payload)


@pytest.fixture(autouse=True)
def ports(monkeypatch):
    source, target = MagicMock(), MagicMock()
    fake = SimpleNamespace(
        get_input_names=Mock(return_value=["Elektron Digitakt"]),
        get_output_names=Mock(return_value=["Elektron Digitakt"]),
        open_input=Mock(return_value=source),
        open_output=Mock(return_value=target),
        Message=mido.Message,
    )
    # Replace the entire module reference before open_reader can query an OS backend.
    monkeypatch.setattr(wire, "mido", fake)
    monkeypatch.setattr(wire.midi, "input_port", fake.open_input)
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
        return elapsed

    monkeypatch.setattr(wire, "time", SimpleNamespace(monotonic=lambda: advance(0.01), sleep=advance))
    fake.advance = advance
    fake.poll = source.__enter__.return_value.poll
    fake.send = target.__enter__.return_value.send
    yield fake
    assert not wire.midi.EXCHANGE.locked()
    for port in (source, target):
        assert port.__enter__.call_count == port.__exit__.call_count


def test_wire_vectors_and_sequence_carry():
    assert wire._query(0, 1, b"") == PING
    assert wire._query(1, 0x17, b"\xff" * 4) == RAM_QUERY
    assert wire._response(MK1_REPLY, 0, 1) == b"\x0c"
    requests = []

    def exchange(message):
        seq = len(requests)
        requests.append(message)
        code = 1 if seq == 0 else 2
        assert message == frame(seq.to_bytes(2, "big") + bytes([0, 0, code]))
        return reply(seq, code, b"\x0c" if seq == 0 else b"\x80\xff\x00")

    reader = wire.Reader(exchange)
    reader.identify()
    for _ in range(257):
        assert reader.version() == b"\x80\xff\x00"
    assert len(requests) == 258


def test_success_closes_ports_and_ignores_clock(ports):
    inventory = b"\x00\x00\x00\x7f" + bytes(range(256))
    ports.poll.side_effect = [
        None,
        mido.Message("clock"),
        mido.Message("sysex", data=[126, 0, 6, 2]),
        mido.Message.from_bytes(MK1_REPLY),
        mido.Message.from_bytes(reply(1, 0x17, inventory)),
    ]
    with wire.open_reader() as reader:
        assert reader.ram() == inventory
        assert wire.midi.EXCHANGE.locked()
        ports.open_input.return_value.__exit__.assert_not_called()
        ports.open_output.return_value.__exit__.assert_not_called()
    ports.open_input.assert_called_once_with("Elektron Digitakt")
    ports.open_output.assert_called_once_with("Elektron Digitakt", autoreset=False)
    assert [bytes(c.args[0].bytes()) for c in ports.send.call_args_list] == [PING, RAM_QUERY]


def test_directory_and_sample_lookup_are_big_endian():
    exchange = Mock(side_effect=[MK1_REPLY, reply(1, 0x10, b"dir"), reply(2, 0x23, b"path")])
    reader = wire.Reader(exchange)
    reader.identify()
    assert reader.directory(b"/caf\xe9\0") == b"dir"
    assert reader.sample_path(0x89ABCDEF, 0x00010203) == b"path"
    assert [c.args[0] for c in exchange.call_args_list] == [
        PING,
        frame(b"\x00\x01\x00\x00\x10/caf\xe9\0"),
        frame(bytes.fromhex("00 02 00 00 23 89 AB CD EF 00 01 02 03")),
    ]


def test_read_allowlist():
    allowed = {0x01, 0x02, 0x03, 0x05, 0x10, 0x17, 0x23, 0x30, 0x31, 0x32, 0x53, 0x54, 0x55, 0x56}
    for code in set(range(256)) - allowed:
        for args in (b"", b"/sample\0", bytes(4), bytes(8), bytes(12)):
            with pytest.raises(ValueError):
                wire._query(0, code, args)
    for code, args in [
        (1, b"\0"),
        (2, b"x"),
        (3, b"x"),
        (5, b"\x00"),
        (5, b"\x03"),
        (0x10, b"relative\0"),
        (0x10, b"/missing-null"),
        (0x10, b"/a\0b\0"),
        (0x10, b"/" + b"x" * 1023 + b"\0"),
        (0x17, b"\0" * 4),
        (0x23, b"\0" * 7),
        (0x23, b"\0" * 9),
        (0x30, b"/\0"),
        (0x30, b"/../file\0"),
        (0x31, b"\x00" * 5),
        (0x32, bytes(12)),
        (0x32, bytes.fromhex("00000000 00002001 00000000")),
        (0x53, b"/projects\0"),
        (0x53, b"/sounds\0" + bytes(8) + b"\x01"),
        (0x54, b"/projects/1\0"),
        (0x54, b"/projects/0\0" + bytes.fromhex("0000200001")),
        (0x54, b"/projects/01\0" + bytes.fromhex("0000200001")),
        (0x54, b"/projects/129\0" + bytes.fromhex("0000200001")),
        (0x54, b"/projects/128\0" + bytes.fromhex("0000200000")),
        (0x54, b"/projects/1/metadata\0" + bytes.fromhex("0000200001")),
        (0x55, bytes(4)),
        (0x55, bytes(4) + (520).to_bytes(4, "big")),
        (0x56, bytes(8)),
    ]:
        with pytest.raises(ValueError):
            wire._query(0, code, args)


def test_read_blocks_and_close_remain_read_only(ports):
    ports.poll.side_effect = [
        mido.Message.from_bytes(data)
        for data in (MK1_REPLY, reply(1, 0x30, b"open"), reply(2, 0x32, b"block"), reply(3, 0x31, b"closed"))
    ]
    with wire.open_reader() as reader:
        assert reader.open_sample(b"/Kick\0") == b"open"
        assert reader.read_block(0x89ABCDEF, 8192, 16384) == b"block"
        ports.advance(41)
        with pytest.raises(TimeoutError):
            reader.read_block(0x89ABCDEF, 8192, 24576)
        assert reader.close_sample(0x89ABCDEF) == b"closed"
    assert [bytes(c.args[0].bytes()) for c in ports.send.call_args_list] == [
        PING,
        frame(bytes.fromhex("0001 0000 30") + b"/Kick\0"),
        frame(bytes.fromhex("0002 0000 32 89abcdef 00002000 00004000")),
        frame(bytes.fromhex("0003 0000 31 89abcdef")),
    ]


def test_reads_require_current_identity():
    exchange = Mock(side_effect=[MK1_REPLY, reply(1, 1, b"\x2a")])
    reader = wire.Reader(exchange)
    with pytest.raises(ValueError):
        reader.ram()
    exchange.assert_not_called()
    reader.identify()
    with pytest.raises(ValueError):
        reader.identify()
    with pytest.raises(ValueError):
        reader.version()
    assert exchange.call_count == 2


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        MK1_REPLY[:-1],
        MK1_REPLY[:4] + b"\x0a" + MK1_REPLY[5:],
        frame(b"\x01\x02\x03\x04"),
        reply(1, 1, b"\x0c"),
        reply(0, 2, b"\x0c"),
        MK1_REPLY[:6] + b"\x05" + MK1_REPLY[7:],  # Nonzero padding bit.
        MK1_REPLY[:-2] + b"\x8c\xf7",  # High bit in a supposedly 7-bit value.
        MK1_REPLY[:-1] + b"\x00\x00\xf7",  # Dangling high-bit mask.
    ],
)
def test_reject_foreign_truncated_or_noncanonical_replies(bad):
    with pytest.raises(ValueError):
        wire._response(bad, 0, 1)


def test_oversize_stops_before_decoding(monkeypatch):
    monkeypatch.setattr(wire, "_LIMIT", len(MK1_REPLY) - 1)
    monkeypatch.setattr(wire, "seven_bit_decode", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError):
        wire._response(MK1_REPLY, 0, 1)


@pytest.mark.parametrize("model", [b"", b"\x2a", b"\x00"])
def test_wrong_or_missing_model_never_enters_reader(ports, model):
    ports.poll.return_value = mido.Message.from_bytes(reply(0, 1, model))
    with pytest.raises(ValueError), wire.open_reader():
        pytest.fail("Reader was not identified")
    assert ports.send.call_count == 1


@pytest.mark.parametrize("bad_port", ["get_input_names", "get_output_names"])
def test_duplicate_or_absent_port_stops_before_open(ports, bad_port):
    getattr(ports, bad_port).return_value = ["Elektron Digitakt"] * (2 if bad_port == "get_input_names" else 0)
    with pytest.raises(wire.midi.ToolError), wire.open_reader():
        pytest.fail("Ambiguous device")
    ports.open_input.assert_not_called()
    ports.open_output.assert_not_called()


def test_output_failure_releases_input(ports):
    ports.open_output.side_effect = OSError("output unavailable")
    with pytest.raises(OSError), wire.open_reader():
        pytest.fail("Output unavailable")
    ports.open_input.return_value.__exit__.assert_called_once()


@pytest.mark.parametrize("message", [None, mido.Message("clock")])
def test_ping_timeout_with_silence_or_clock(ports, message):
    ports.poll.return_value = message
    with pytest.raises(TimeoutError), wire.open_reader():
        pytest.fail("No identity response")
    assert ports.send.call_count == 1


def test_timeout_after_identification(ports):
    ports.poll.return_value = mido.Message.from_bytes(MK1_REPLY)
    with pytest.raises(TimeoutError), wire.open_reader() as reader:
        ports.poll.return_value = None
        reader.ram()
    assert ports.send.call_count == 2


def test_session_deadline_stops_before_next_send(ports):
    ports.poll.return_value = mido.Message.from_bytes(MK1_REPLY)
    with pytest.raises(TimeoutError), wire.open_reader() as reader:
        ports.advance(41)
        reader.ram()
    assert ports.send.call_count == 1


@pytest.mark.parametrize("kind", ["start", "continue", "note_on", "control_change", "sysex"])
@pytest.mark.parametrize("before", [False, True])
def test_guarded_storage_stops_on_activity(ports, kind, before):
    from digitakt.sample_upload import _Writer

    activity = mido.Message(kind)
    ports.poll.side_effect = [
        mido.Message("clock"),
        None,
        mido.Message.from_bytes(MK1_REPLY),
        mido.Message("clock"),
        *([activity] if before else [None, activity]),
    ]
    with pytest.raises(ValueError, match="Unexpected MIDI traffic"), wire._session(_Writer, 60) as writer:
        writer.ram()
    assert ports.send.call_count == (1 if before else 2)
