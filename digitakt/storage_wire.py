"""Shared Mk1 storage framing and a strictly read-only inventory interface."""

import re
import struct
import time
from contextlib import contextmanager

import mido

from . import midi
from .drive_listing import decode_path
from .pattern_builder import seven_bit_decode, seven_bit_encode

# The storage service has its own envelope and device IDs.
HEADER = bytes.fromhex("F0 00 20 3C 10 00")
MK1 = 12
RAM = b"\xff" * 4
_LIMIT = 2**21
_READS = {0x01: b"", 0x02: b"", 0x03: b"", 0x17: RAM}
BLOCK = 8192


def _query(sequence: int, code: int, args: bytes) -> bytes:
    if code == 0x05:
        valid = args in (b"\x01", b"\x02")
    elif code in (0x10, 0x30):
        valid = decode_path(args) != "/" or code == 0x10
    elif code == 0x31:
        valid = len(args) == 4
    elif code == 0x32:
        valid = len(args) == 12 and 0 < struct.unpack_from(">I", args, 4)[0] <= BLOCK
    elif code == 0x23:
        valid = len(args) == 8
    elif code == 0x53:
        valid = args == b"/projects\0" + struct.pack(">IIB", 0, 0, 1)
    elif code == 0x54:
        valid = (
            re.fullmatch(rb"/projects/(?:[1-9]|[1-9][0-9]|1[01][0-9]|12[0-8])\x00", args[:-5])
            and args[-5:] == struct.pack(">IB", BLOCK, 1)
        )
    elif code == 0x55:
        valid = len(args) == 8 and int.from_bytes(args[4:], "big") < 520
    elif code == 0x56:
        valid = len(args) == 4
    else:
        valid = _READS.get(code) == args and code in _READS
    if not valid:
        raise ValueError("Unsupported Mk1 storage read.")
    return _frame(sequence, code, args)


def _frame(sequence: int, code: int, args: bytes) -> bytes:
    raw = struct.pack(">HHB", sequence, 0, code) + args
    return HEADER + seven_bit_encode(raw) + b"\xf7"


def _response(frame: bytes, sequence: int, code: int) -> bytes:
    if len(frame) > _LIMIT or not frame.startswith(HEADER) or not frame.endswith(b"\xf7"):
        raise ValueError("Unexpected Mk1 storage response frame.")
    packed = frame[len(HEADER) : -1]
    raw = seven_bit_decode(packed)
    if len(raw) < 5 or seven_bit_encode(raw) != packed:
        raise ValueError("Truncated or noncanonical storage frame.")
    reply_to, operation = struct.unpack_from(">HB", raw, 2)
    if reply_to != sequence or operation != (code | 0x80):
        raise ValueError("Storage response sequence or operation mismatch.")
    return raw[5:]


class Reader:
    """One serialized exchange. Check Mk1 identity before permitting any storage query."""

    def __init__(self, exchange, deadline=None):
        self._exchange = exchange
        self._deadline = deadline
        self._seq = 0
        self._identified = False

    def _ask(self, code, args=b""):
        return self._transact(code, args, _query)

    def _transact(self, code, args, encoder):
        if code != 1 and not self._identified:
            raise ValueError("Identify the Digitakt Mk1 first.")
        if code not in (0x31, 0x56) and self._deadline is not None and time.monotonic() >= self._deadline:
            raise TimeoutError("Mk1 exchange time limit reached.")
        seq = self._seq
        self._seq += 1
        return _response(self._exchange(encoder(seq, code, args)), seq, code)

    def identify(self):
        self._identified = False
        reply = self._ask(1)
        if not reply or reply[0] != MK1:
            raise ValueError("Expected Elektron Digitakt Mk1 (storage ID 12).")
        self._identified = True

    def version(self) -> bytes:
        return self._ask(2)

    def device_id(self) -> bytes:
        return self._ask(3)

    def ram(self) -> bytes:
        return self._ask(0x17, RAM)

    def storage(self, *, ram=False) -> bytes:
        return self._ask(0x05, b"\x02" if ram else b"\x01")

    def directory(self, path: bytes) -> bytes:
        return self._ask(0x10, path)

    def sample_path(self, sample_hash: int, size: int) -> bytes:
        return self._ask(0x23, struct.pack(">II", sample_hash, size))

    def open_sample(self, path: bytes) -> bytes:
        return self._ask(0x30, path)

    def read_block(self, handle: int, length: int, offset: int) -> bytes:
        return self._ask(0x32, struct.pack(">III", handle, length, offset))

    def close_sample(self, handle: int) -> bytes:
        return self._ask(0x31, struct.pack(">I", handle))


def open_reader(*, timeout=40):
    """Never send clock, transport, CC, project data, file contents or mutations."""
    return _session(Reader, timeout)


@contextmanager
def _session(client, timeout):
    with midi.EXCHANGE:
        src = midi.unique(mido.get_input_names())
        dst = midi.unique(mido.get_output_names())
        with midi.input_port(src) as source, mido.open_output(dst, autoreset=False) as target:
            guarded = getattr(client, "guard_traffic", False)
            allowed = ("clock", "active_sensing", "stop")

            def exchange(request):
                time.sleep(0.012)
                if guarded:
                    # Check messages received between requests, including during RAM stabilization.
                    for _ in range(2048):
                        pending = source.poll()
                        if pending is None:
                            break
                        if pending.type not in allowed:
                            raise ValueError(f"Unexpected MIDI traffic before storage request: {pending.type}.")
                    else:
                        raise ValueError("MIDI input queue did not drain.")
                target.send(mido.Message.from_bytes(request))
                until = time.monotonic() + 4
                while time.monotonic() < until:
                    msg = source.poll()
                    if msg is None:
                        time.sleep(0.001)
                    elif msg.type == "sysex" and tuple(msg.data[:5]) == tuple(HEADER[1:]):
                        return bytes(msg.bytes())
                    elif guarded and msg.type not in allowed:
                        raise ValueError(f"Unexpected MIDI traffic during storage request: {msg.type}.")
                raise TimeoutError("No matching storage response from Digitakt Mk1.")

            # Keep one bounded close-reader exchange available even at the deadline.
            reader = client(exchange, time.monotonic() + timeout)
            reader.identify()
            yield reader
