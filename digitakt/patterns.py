"""Read one Mk1 PatternKit v9 without opening any MIDI ports."""

import re
import struct

import mido

from . import midi_io
from . import pattern_builder as pb


def index_of(pattern: str) -> int:
    """Map an explicit bank/pattern address to its zero-based SysEx index."""
    if not isinstance(pattern, str) or not re.fullmatch(r"[A-H](?:0[1-9]|1[0-6])", pattern):
        raise ValueError("Expected A01 through H16")
    return (ord(pattern[0]) - ord("A")) * 16 + int(pattern[1:]) - 1


def summarize(packet: bytes) -> dict:
    """Stored trig positions (1–64) and SAMP numbers, regardless of mutes or conditions.

    Sample names and actual playback require the project's VIEW RAM and performance state.
    """
    return decode_pattern(packet)[1]


def decode_pattern(packet: bytes) -> tuple[bytearray, dict, dict[int, int]]:
    """Validate one frame and return raw bytes, summary and SAMP byte offsets with their values.

    The offset map includes explicit OFF values (zero) and excludes empty p-lock cells.
    """
    if not isinstance(packet, bytes) or len(packet) != 31613:
        raise ValueError("Expected one 31613-byte Mk1 PatternKit")
    raw = midi_io.decode(mido.Message.from_bytes(packet))
    if pb.wrap_sysex(raw, packet[9]) != packet:
        raise ValueError("Noncanonical SysEx encoding")
    version = 9
    kit = pb.PATTERN_SIZEOF[version]
    if any(struct.unpack_from(">I", raw, offset)[0] != version for offset in (0, kit)):
        raise ValueError("Only Mk1 PatternKit v9 is supported")
    sound = pb.KIT_TO_SOUND_VERSION[version]
    stride = pb.TRACK_SIZEOF[pb.PATTERN_TO_TRACK_VERSION[version]]
    sounds = kit + pb.KIT_TRACK_SOUNDS[version]
    locks = pb.PATTERN_PLOCKS_INDEX[version]
    name_at = locks + pb.NUM_PLOCKS * 130
    tracks = {}
    offsets = {}
    for t in range(pb.NUM_TRACKS):
        flags = struct.unpack_from(">64H", raw, 4 + t * stride)
        steps = [i for i, flag in enumerate(flags, 1) if flag & 1]
        if t >= pb.NUM_SOUNDS:
            tracks[f"MIDI {chr(65 + t - pb.NUM_SOUNDS)}"] = {"steps": steps}
            continue
        offset = sounds + t * pb.SOUND_SIZEOF[sound] + pb.SOUND_SAMPLE_SLOT[sound]
        sample = raw[offset]
        if sample >= pb.NUM_SAMPLES:
            raise ValueError(f"Invalid SAMP number on T{t + 1}")
        offsets[offset] = sample
        tracks[f"T{t + 1}"] = {"steps": steps, "sample": sample, "sample_locks": {}}

    seen = set()
    for pos in range(locks, name_at, 130):
        param, t = raw[pos : pos + 2]
        if param != pb.SOUND_SAMPLE_PARAM_ID[sound] or t >= pb.NUM_SOUNDS:
            continue
        if t in seen:
            raise ValueError(f"Duplicate SAMP lane on T{t + 1}")
        seen.add(t)
        for step in range(1, pb.NUM_STEPS + 1):
            sample, low = raw[pos + 2 * step : pos + 2 * step + 2]
            if sample == 255 and low in (0, 255):
                continue
            if sample >= pb.NUM_SAMPLES or low:
                raise ValueError(f"Invalid SAMP lock on T{t + 1} step {step}")
            offsets[pos + 2 * step] = sample
            tracks[f"T{t + 1}"]["sample_locks"][str(step)] = sample

    bank = chr(65 + packet[9] // 16)
    summary = {
        "bank": bank,
        "pattern": f"{bank}{packet[9] % 16 + 1:02}",
        "name": raw[name_at : name_at + 16].split(b"\0", 1)[0].decode("latin-1"),
        "tracks": tracks,
    }
    return raw, summary, offsets
