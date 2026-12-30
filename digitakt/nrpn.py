"""Mk1 MIDI appendix B. Track and FX messages can share CC numbers, but not NRPN addresses."""

from dataclasses import dataclass

import mido
from mcp.server.mcpserver.exceptions import ToolError

from .midi import CC, NAMES


@dataclass(frozen=True)
class Parameter:
    name: str
    cc: int
    msb: int
    lsb: int
    fine_cc: int | None = None

    @property
    def scope(self) -> str:
        return "track" if self.msb == 1 else "fx"


# Elektron Digitakt manual, OS 1.50 pp. 88–90. First alias is the canonical name.
TRACK_LSB = {
    **{16 + i: i for i in range(8)},
    **{70 + i: 16 + i for i in range(8)},
    **{78 + i: 24 + i for i in range(6)},
    10: 30,
    7: 31,
    86: 50,
    84: 51,
    85: 52,
    87: 53,
    88: 54,
    95: 100,
    94: 101,
}
LFO = ("speed", "multiplier", "fade", "destination", "waveform", "start_phase", "trig_mode", "depth")
DELAY = ("time", "pingpong", "stereo_width", "feedback", "hpf", "lpf", "reverb_send", "mix")
REVERB = ("predelay", "decay", "shelving_freq", "shelving_gain", "hpf", "lpf", "pre_post_comp", "mix")
PARAMETERS = [
    *(Parameter(NAMES[cc][0], cc, 1, lsb) for cc, lsb in TRACK_LSB.items()),
    *(
        Parameter(f"lfo{n + 1}_{name}", 102 + 10 * n + i, 1, 32 + 8 * n + i, 61 + 2 * n if i == 7 else None)
        for n in range(2)
        for i, name in enumerate(LFO)
    ),
    *(Parameter(f"delay_{name}", 85 + i, 2, i) for i, name in enumerate(DELAY)),
    *(Parameter(f"reverb_{name}", 24 + i, 2, 8 + i) for i, name in enumerate(REVERB)),
]
BY_ADDRESS = {(p.msb, p.lsb): p for p in PARAMETERS}
BY_NAME = {p.name: p for p in PARAMETERS}
BY_NAME.update({alias: BY_ADDRESS[1, TRACK_LSB[cc]] for alias, cc in CC.items()})

# Receive-only hints outside the send allowlist. Keep conflicting interpretations visible.
CC_HINTS = dict(NAMES)
for param in PARAMETERS:
    if param.cc not in TRACK_LSB or param.scope == "fx":
        CC_HINTS[param.cc] = (*CC_HINTS.get(param.cc, ()), param.name)
    if param.fine_cc is not None:
        CC_HINTS[param.fine_cc] = (param.name + "_lsb",)
for numbers, group in (((84, *range(102, 110)), "external_mixer"), (range(111, 120), "compressor")):
    for cc in numbers:
        CC_HINTS[cc] = (*CC_HINTS.get(cc, ()), group)


def encode(name: str, scope: str, channel: int, value: int, fine: int = 0) -> list[mido.Message]:
    p = BY_NAME.get(name)
    if not p or p.scope != scope:
        raise ToolError("Check parameter name and track/FX scope with list_nrpn.")
    if type(channel) is not int or not 1 <= channel <= 16:
        raise ToolError("Expected a channel from 1 to 16.")
    if not all(type(v) is int and 0 <= v <= 127 for v in (value, fine)):
        raise ToolError("Raw MIDI data bytes must be integers from 0 to 127.")
    if fine and p.fine_cc is None:
        raise ToolError("Nonzero fine values are supported only for LFO depth.")
    return [
        mido.Message("control_change", channel=channel - 1, control=cc, value=v)
        for cc, v in ((99, p.msb), (98, p.lsb), (6, value), (38, fine))
    ]


@dataclass
class Selection:
    msb: int | None = None
    lsb: int | None = None
    coarse: int | None = None


class Decoder:
    """Track NRPN selection independently on each channel for one open connection."""

    def __init__(self):
        self.channels: dict[int, Selection] = {}

    def feed(self, msg: mido.Message) -> dict | None:
        if msg.type == "reset":
            self.channels.clear()
        if msg.type != "control_change":
            return None
        channel, cc, v = msg.channel + 1, msg.control, msg.value
        if cc in (100, 101, 121):  # RPN or Reset All Controllers cancels NRPN selection
            self.channels.pop(channel, None)
            return None
        state = self.channels.setdefault(channel, Selection())
        if cc == 99:
            state.msb = v
            state.coarse = None
        elif cc == 98:
            state.lsb = v
            state.coarse = None
        if state.msb is None or state.lsb is None:
            return None
        address = (state.msb, state.lsb)
        if address == (127, 127):
            self.channels.pop(channel, None)
            return None
        if cc == 6:
            state.coarse = v
        elif cc != 38 or state.coarse is None:
            return None
        p = BY_ADDRESS.get(address)
        return {
            "channel": channel,
            "msb": state.msb,
            "lsb": state.lsb,
            "name": p.name if p else None,
            "value": state.coarse,
            "fine": v if cc == 38 else None,
            "raw14": state.coarse * 128 + v if cc == 38 else None,
        }
