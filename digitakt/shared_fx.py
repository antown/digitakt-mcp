"""Reversible DELAY and REVERB edits for the manually selected Mk1 pattern."""

import mido

from . import midi
from .fx import plan_effects
from .patterns import index_of


def run(
    channel: int,
    pattern: str,
    values: dict[str, int],
    original: dict[str, int],
    *,
    restore: bool = False,
    target_confirmed: bool = False,
    send: bool = False,
) -> dict:
    """Send only changed NRPNs. The pattern address is a label, never a selection command."""
    index_of(pattern)
    if not all(type(flag) is bool for flag in (restore, target_confirmed, send)):
        raise ValueError("restore, target_confirmed and send must be booleans.")
    if send and not target_confirmed:
        raise ValueError("Confirm the selected pattern, FX CONTROL CH and GLOBAL FX/MIX off before sending.")
    if original is None:
        raise ValueError("Record the original value of every requested FX parameter.")

    # Validate both sets *before* filtering. For example, True == 1 is not a valid unchanged value.
    plan_effects(channel, values, original)
    changed = [key for key, value in values.items() if value != original[key]]
    if restore:
        changed.reverse()
    before, after = (values, original) if restore else (original, values)
    messages = []
    reverse = []
    if changed:
        plan = plan_effects(channel, {k: after[k] for k in changed}, {k: before[k] for k in changed})
        messages, reverse = plan["messages"], plan["restore_messages"]

    if send and messages:
        batch = [mido.Message.from_hex(encoded) for encoded in messages]
        try:
            midi.send_controls(batch)
        except Exception as exc:
            raise ValueError(
                f"Shared FX transmission failed for bank {pattern[0]}, pattern {pattern}, FX CONTROL CH {channel}. "
                f"Some values may have changed. No automatic retry or rollback. Check the device before "
                f"restoring these recorded original values: {original!r}. {exc}"
            ) from exc

    return {
        "sent": send and bool(messages),
        "bank": pattern[0],
        "pattern": pattern,
        "channel": channel,
        "restore": restore,
        "changed": changed,
        "messages": messages,
        "reverse_messages": reverse,
        "original": original.copy(),
        "values": values.copy(),
        "application_verified": False,
        "project_saved": False,
        "limitations": (
            "The caller confirms the active pattern, FX CONTROL CH and GLOBAL FX/MIX off. "
            "No pattern selection, project save or readback. Device application and persistence are unverified."
        ),
    }
