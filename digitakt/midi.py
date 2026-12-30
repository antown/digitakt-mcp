"""Mk1 USB MIDI. Never send clock, transport, or arbitrary SysEx."""

import time
from contextlib import contextmanager
from threading import Lock

import mido
import rtmidi
from mcp.server.mcpserver.exceptions import ToolError

from .midi_io import portname as PORT

# One map for both clients. Old spellings and machine-dependent source controls are aliases.
NAMES = {
    7: ("volume", "amp_volume"),
    10: ("pan", "amp_pan"),
    16: ("tune", "pitch"),
    17: ("play_mode",),
    18: ("bit_reduction",),
    19: ("sample_select", "sample_slot"),
    20: ("source_e", "sample_start"),
    21: ("source_f", "sample_length"),
    22: ("source_g", "sample_loop"),
    23: ("sample_level",),
    70: ("filter_attack",),
    71: ("filter_decay",),
    72: ("sustain", "filter_sustain"),
    73: ("release", "filter_release"),
    74: ("frequency", "filter_frequency", "filter_cutoff"),
    75: ("resonance", "filter_resonance"),
    76: ("filter_type",),
    77: ("env_depth", "filter_env_depth", "filter_envelope_depth"),
    78: ("amp_attack",),
    79: ("hold", "amp_hold"),
    80: ("amp_decay",),
    81: ("overdrive", "amp_overdrive"),
    82: ("delay_send",),
    83: ("reverb_send",),
    84: ("base",),
    85: ("width",),
    86: ("env_delay",),
    87: ("sample_rate_reduction",),
    88: ("srr_routing",),
    94: ("mute", "track_mute"),
    95: ("track_level",),
}
CC = {name: n for n, names in NAMES.items() for name in names}
EXCHANGE = Lock()


def unique(names: list[str]) -> str:
    if names.count(PORT) != 1:
        raise ToolError(f"Expected one {PORT} port. Found {names.count(PORT)}.")
    return PORT


class _Input:
    """Consume RtMidi's native queue without installing a Python callback."""

    def __init__(self, port):
        self.port = port
        self._clock_count = 0
        self._frame = None

    def poll(self):
        if self._clock_count:
            self._clock_count -= 1
            return mido.Message("clock")
        if self._frame is not None:
            frame, self._frame = self._frame, None
            return frame
        item = self.port.get_message()
        if item is None:
            return None
        data = item[0]
        # MIDI timing clock can interleave with a SysEx packet. Report every
        # clock before the completed frame. Keep the payload and all other
        # status bytes subject to mido and the usual wire checks.
        if data and data[0] == 0xF0 and data[-1] == 0xF7 and 0xF8 in data:
            packet = mido.Message.from_bytes([b for b in data if b != 0xF8])
            self._frame = packet
            self._clock_count = data.count(0xF8) - 1
            return mido.Message("clock")
        try:
            return mido.Message.from_bytes(data)
        except ValueError as exc:
            status = sorted({b for b in data[1:-1] if b >= 128})
            raise ValueError(f"Invalid received MIDI, size {len(data)}, interior statuses {status}: {exc}") from exc

    def iter_pending(self):
        while (msg := self.poll()) is not None:
            yield msg


@contextmanager
def input_port(name: str):
    # On macOS, closing the port with Clock arriving can deadlock if the CoreMIDI
    # thread needs the Python GIL for a callback while close_port holds it.
    port = rtmidi.MidiIn(queue_size_limit=2048)
    try:
        names = port.get_ports()
        if unique(names) != name:
            raise ToolError("Unexpected input port.")
        port.ignore_types(False, False, True)
        port.open_port(names.index(name))
        try:
            yield _Input(port)
        finally:
            port.close_port()
    finally:
        port.delete()


def messages(channel: int, values: dict[str, int]) -> list[mido.Message]:
    """Validate the entire request before opening a port."""
    if not values or type(channel) is not int or not 1 <= channel <= 16:
        raise ToolError("Specify a MIDI channel 1–16 and at least one control.")
    seen = set()
    result = []
    for name, value in values.items():
        cc = CC.get(name)
        if cc is None or type(value) is not int or not 0 <= value <= 127:
            raise ToolError(f"Invalid parameter or value: {name}. Check list_controls.")
        if cc in seen:
            raise ToolError(f"CC {cc} specified twice.")
        seen.add(cc)
        result.append(mido.Message("control_change", channel=channel - 1, control=cc, value=value))
    return result


def send_controls(batch: list[mido.Message]) -> None:
    with EXCHANGE:
        port = unique(mido.get_output_names())
        with mido.open_output(port, autoreset=False) as dst:
            for msg in batch:
                dst.send(msg)
                time.sleep(0.01)


def request_identity() -> str | None:
    with EXCHANGE:
        incoming = unique(mido.get_input_names())
        outgoing = unique(mido.get_output_names())
        with input_port(incoming) as src, mido.open_output(outgoing, autoreset=False) as dst:
            dst.send(mido.Message("sysex", data=[126, 127, 6, 1]))
            end = time.monotonic() + 2
            while time.monotonic() < end:
                msg = src.poll()
                if msg is None:
                    time.sleep(0.002)
                elif (
                    msg.type == "sysex"
                    and len(msg.data) >= 12
                    and msg.data[0] == 126
                    and tuple(msg.data[2:4]) == (6, 2)
                ):
                    return msg.hex()
    return None
