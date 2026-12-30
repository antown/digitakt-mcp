"""Stored per-track AMP sends and offline plans for the two shared Mk1 effects."""

from . import nrpn
from . import pattern_builder as pb
from .midi import ToolError

# PatternKit v9 / Sound v2 stores AMP DEL, REV, PAN, VOL at indices 41–44.
# These are parameter indices, distinct from MIDI CC and NRPN addresses.
_SENDS = {41: "delay", 42: "reverb"}
_FX = {p.name: p for p in nrpn.PARAMETERS if p.scope == "fx"}


def inspect_sends(raw: bytes | bytearray, summary: dict) -> dict:
    """Inspect an already decoded v9 pattern and its matching decode_pattern summary."""
    kit = pb.PATTERN_SIZEOF[9]
    if len(raw) != kit + pb.KIT_SIZEOF[9] or any(int.from_bytes(raw[i : i + 4], "big") != 9 for i in (0, kit)):
        raise ValueError("Expected decoded Mk1 PatternKit v9.")
    sound_size = pb.SOUND_SIZEOF[pb.KIT_TO_SOUND_VERSION[9]]
    tracks = {}
    for track in range(pb.NUM_SOUNDS):
        label = f"T{track + 1}"
        tracks[label] = {}
        start = kit + pb.KIT_TRACK_SOUNDS[9] + track * sound_size + 28
        for param, name in _SENDS.items():
            index = start + 2 * param
            value, fine = raw[index : index + 2]
            if value > 127 or fine:
                raise ValueError(f"{label}: unsupported {name} send value.")
            tracks[label][name] = {"value": value, "locks": {}}

    start = pb.PATTERN_PLOCKS_INDEX[9]
    seen = set()
    for pos in range(start, start + pb.NUM_PLOCKS * 130, 130):
        param, track = raw[pos : pos + 2]
        if param not in _SENDS or track >= pb.NUM_SOUNDS:
            continue
        label, name = f"T{track + 1}", _SENDS[param]
        if (param, track) in seen:
            raise ValueError(f"{label}: duplicate {name} send lane.")
        seen.add((param, track))
        for step in range(1, pb.NUM_STEPS + 1):
            index = pos + 2 * step
            value, fine = raw[index : index + 2]
            if value == 255 and fine in (0, 255):
                continue
            if value > 127 or fine:
                raise ValueError(f"{label}: unsupported {name} send lock at step {step}.")
            tracks[label][name]["locks"][str(step)] = value

    for label, sends in tracks.items():
        steps = summary["tracks"][label]["steps"]
        for send in sends.values():
            values = [send["locks"].get(str(step), send["value"]) for step in steps]
            send.update(min=min(values, default=None), max=max(values, default=None))
    return {
        "tracks": tracks,
        "limitations": (
            "Stored AMP send bytes only. Min/max use stored note trigs, ignoring mutes, conditions, sound locks, "
            "modulation and playback length. Null means no note trigs. Shared FX settings and audio are not measured."
        ),
    }


def plan_effects(channel: int, values: dict[str, int], original: dict[str, int] | None = None) -> dict:
    """Preview only explicitly supplied shared effect values in raw 7-bit units."""
    if not isinstance(values, dict) or not values:
        raise ValueError("Provide at least one shared FX parameter.")
    parameters = {}
    messages = []
    for name, value in values.items():
        if name not in _FX:
            raise ValueError(f"Unknown shared FX parameter {name!r}. Check list_nrpn(scope='fx').")
        try:
            batch = [m.hex() for m in nrpn.encode(name, "fx", channel, value)]
        except ToolError as exc:
            raise ValueError(str(exc)) from exc
        p = _FX[name]
        parameters[name] = {"value": value, "nrpn": [p.msb, p.lsb], "messages": batch}
        messages.extend(batch)
    result = {"sent": False, "channel": channel, "parameters": parameters, "messages": messages}
    if original is not None:
        if not isinstance(original, dict) or original.keys() != values.keys():
            raise ValueError("Provide the original value for exactly each planned FX parameter.")
        reverse = {key: original[key] for key in reversed(values)}
        result["restore_messages"] = plan_effects(channel, reverse)["messages"]
    return result
