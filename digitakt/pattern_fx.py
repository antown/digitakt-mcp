"""Stored shared effects in an original Digitakt v9 PatternKit. No MIDI or file access."""

from . import nrpn
from . import pattern_builder as pb
from .patterns import decode_pattern, index_of

# Layout reference: https://github.com/karlinextra/digitakt-to-syntakt/blob/main/docs/FORMAT.md#L251-L284
# Field types and rounding: https://github.com/sasha-ilatovskii/greipr/blob/81d4d70a59342a20526c4bb1f9c4990285db693f/lib/device_dt1.lua#L192-L210
# https://github.com/sasha-ilatovskii/greipr/blob/81d4d70a59342a20526c4bb1f9c4990285db693f/lib/sysex.lua#L442-L466
# In the kit, reverb volume precedes PRE/POST COMP, unlike the order of the NRPN addresses.
_START = 0x672A
_ORDER = (
    *(f"delay_{name}" for name in nrpn.DELAY),
    *(f"reverb_{name}" for name in nrpn.REVERB[:-2]),
    "reverb_mix",
    "reverb_pre_post_comp",
)
_POSITIONS = {name: _START + 2 * i for i, name in enumerate(_ORDER)}
_SWITCHES = {"delay_pingpong", "reverb_pre_post_comp"}
_LIMITATIONS = (
    "Mk1 PatternKit v9 controls are rounded to the nearest integer, halves up. "
    "Switches use bit 0 of the first byte. Other bits and all low bytes are preserved. "
    "GLOBAL FX/MIX may override these settings. No transfer, playback or device verification."
)


def _validate(name: str, value: int) -> None:
    if not isinstance(name, str) or name not in _POSITIONS:
        raise ValueError(f"Unknown shared FX field {name!r}.")
    maximum = 1 if name in _SWITCHES else 127
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"{name} must be a stored integer from 0 to {maximum}.")


def inspect_shared(raw: bytes | bytearray) -> dict:
    """Read two bit flags and fourteen unsigned fixed-point values from an unpacked pattern."""
    kit = pb.PATTERN_SIZEOF[9]
    if (
        not isinstance(raw, (bytes, bytearray))
        or len(raw) != kit + pb.KIT_SIZEOF[9]
        or any(int.from_bytes(raw[pos : pos + 4], "big") != 9 for pos in (0, kit))
        or raw[pb.PATTERN_KIT_INDEX[9]] > 127
    ):
        raise ValueError("Expected an unpacked Mk1 PatternKit v9 with a valid kit index.")
    values = {}
    for name, pos in _POSITIONS.items():
        high, low = raw[pos], raw[pos + 1]
        if name in _SWITCHES:
            values[name] = high & 1
        else:
            _validate(name, high)
            # Equivalent to floor(u16be / 256 + 0.5), capped at the display maximum.
            values[name] = min(127, high + (low >> 7))
    return {
        "values": values,
        "low_bytes": {name: raw[pos + 1] for name, pos in _POSITIONS.items()},
        "limitations": _LIMITATIONS,
    }


def patch_shared(packet: bytes, values: dict[str, int]) -> tuple[bytes, dict]:
    """Patch one canonical frame in memory. Applying the returned before map restores it exactly."""
    if not isinstance(values, dict) or not values:
        raise ValueError("Specify at least one stored shared FX value.")
    for name, value in values.items():
        _validate(name, value)
    raw, summary, _ = decode_pattern(packet)
    index = index_of(summary["pattern"])
    if packet[9] != index or raw[pb.PATTERN_KIT_INDEX[9]] != index:
        raise ValueError("Pattern address and stored kit index differ.")
    before = inspect_shared(raw)["values"]
    changed = [name for name, value in values.items() if value != before[name]]

    # Changes never touch bit 7, so even the packing masks must stay identical.
    # Build the expected wire image independently of the encoder.
    expected = bytearray(packet)
    for name in changed:
        pos = _POSITIONS[name]
        group, within = divmod(pos, 7)
        wire = 10 + group * 8 + 1 + within
        if name in _SWITCHES:
            raw[pos] = (raw[pos] & 0xFE) | values[name]
            expected[wire] ^= 1
        else:
            # Fractional bytes >= 128 add one to the displayed value. Preserve them.
            # A clipped source cannot be reconstructed from its displayed integer.
            carry = raw[pos + 1] >> 7
            if raw[pos] + carry > 127 or values[name] < carry:
                raise ValueError(f"{name}: cannot make a reversible edit while retaining this fractional byte.")
            raw[pos] = values[name] - carry
            expected[wire] += values[name] - before[name]
    checksum = sum(expected[10:-5]) & 0x3FFF
    expected[-5:-3] = bytes((checksum >> 7, checksum & 0x7F))
    result = pb.wrap_sysex(raw, index)
    after = inspect_shared(raw)["values"]
    if result != expected or after != before | values:
        raise ValueError("Unexpected change outside the selected FX values and checksum.")
    return result, {
        "bank": summary["bank"],
        "pattern": summary["pattern"],
        "changed": changed,
        "before": before,
        "after": after,
        "limitations": _LIMITATIONS,
    }
