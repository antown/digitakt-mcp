"""Digitakt Mk1 single-pattern SysEx helpers. No I/O at import time."""

import time
from collections import Counter

import mido

portname = "Elektron Digitakt"
src = dst = None


def decode(msg):
    b = bytes(msg.bytes())
    if (
        len(b) != 31613
        or b[:9] != bytes.fromhex("f000203c0a00500101")
        or b[-1] != 247
        or max(b[1:-1]) >= 128
        or sum(b[10:-5]) & 16383 != 128 * b[-5] + b[-4]
        or (len(b) - 10) & 16383 != 128 * b[-3] + b[-2]
    ):
        raise ValueError("Invalid Digitakt Mk1 pattern")
    raw = bytearray(
        v | (((b[n] >> (6 - j)) & 1) << 7)
        for n in range(10, len(b) - 5, 8)
        for j, v in enumerate(b[n + 1 : min(n + 8, len(b) - 5)])
    )
    if len(raw) != 27648:
        raise ValueError("Unexpected pattern size")
    return raw


def read(slot):
    """Read one 1-based slot on an explicitly opened device, without retries."""
    return read_packet(slot, src, dst)


def read_packet(slot, source, destination):
    """Use caller-owned ports so the MCP never changes script-level connections."""
    if not 1 <= slot <= 128:
        raise ValueError("Invalid slot")
    destination.send(mido.Message("sysex", data=[0, 32, 60, 10, 0, 96, 1, 1, slot - 1, 0, 0, 0, 5]))
    until = time.monotonic() + 4
    while time.monotonic() < until:
        msg = source.poll()
        if msg is None:
            time.sleep(0.001)
        elif msg.type == "sysex":
            if msg.data[:9] != (0, 32, 60, 10, 0, 80, 1, 1, slot - 1):
                raise ValueError("Unexpected response")
            decode(msg)
            return bytes(msg.bytes())
    raise TimeoutError("No pattern reply")


def observe(source, seconds):
    end = time.monotonic() + seconds
    counts, notes = Counter(), []
    while time.monotonic() < end:
        msg = source.poll()
        if msg is None:
            time.sleep(0.001)
            continue
        counts[msg.type] += 1
        if msg.type == "note_on" and msg.velocity:
            notes.append((msg.channel + 1, msg.note, msg.velocity))
    print(counts, "notes", notes[:28], flush=True)
