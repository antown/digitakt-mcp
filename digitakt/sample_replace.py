"""Repoint one occupied Mk1 VIEW RAM number. Never unload, overwrite, erase or save."""

import hashlib
import io
import os
import secrets
import struct
import time
import wave
from dataclasses import dataclass, replace
from pathlib import Path

from . import inventory, sample_batch, sample_map, storage_wire
from . import sample_upload as single
from .projects import local_file
from .ram_map import wav_stem
from .sample_map import DEVICE_SAMPLE_HEADER, RAM_BYTES
from .sample_readback import local_pcm, verify
from .transfer import prepare
from .upload_codec import load_args


@dataclass(frozen=True)
class Change:
    before: single.Source
    target: single.Source
    wav: str
    restore: bool

    @property
    def alternate(self):
        return self.before if self.restore else self.target


@dataclass(frozen=True)
class Pending:
    change: Change
    state: single.State
    token: str
    expires: float


_pending: Pending | None = None


def _read_wav(wav):
    if not isinstance(wav, str) or Path(wav).is_absolute() or ".." in Path(wav).parts:
        raise ValueError("Expected a relative WAV path under DIGITAKT_ROOT.")
    try:
        path = local_file(wav, ".wav")
        if path != Path(os.environ["DIGITAKT_ROOT"]).resolve() / wav:
            raise ValueError("Do not use symlinks for replacement WAVs.")
        data = sample_map._read(path, RAM_BYTES + 1024**2)
        with wave.open(io.BytesIO(data), "rb") as stream:
            frames = stream.getnframes()
        if not 0 < 2 * frames <= RAM_BYTES:
            raise ValueError("Invalid replacement length for Mk1.")
        return hashlib.sha256(data).hexdigest(), sample_map.pcm_payload(data, frames, path.name)
    except (OSError, EOFError, wave.Error, struct.error) as exc:
        raise ValueError("Cannot read replacement WAV.") from exc


def _local(manifest, number, wav, restore, destination):
    plan = prepare(manifest)
    original = local_pcm(plan, number)
    items = sample_batch._items(manifest, plan, destination)
    source = items[number - 1]
    digest, pcm = _read_wav(wav)
    if original == pcm:
        raise ValueError("The replacement is identical to the original audio.")
    if sum(s["frames"] * 2 for s in plan.samples) - len(original) + len(pcm) > RAM_BYTES:
        raise ValueError("The replacement would exceed Mk1 sample RAM.")
    name = f"{number:03} ALT {hashlib.sha256(pcm).hexdigest()[:16]}.wav"
    alternate = replace(source, name=name, wav_sha256=digest)
    load_args(alternate.path, number, alternate.destination)
    if source.path.casefold() == alternate.path.casefold():
        raise ValueError("The original and replacement paths must differ.")
    if restore:
        return plan, items, Change(alternate, source, wav, True), pcm, original
    return plan, items, Change(source, alternate, wav, False), original, pcm


def _entry(state, item):
    name = item.path.rsplit("/", 1)[1]
    return next((e for e in state.listing if wav_stem(e[0]).casefold() == name.casefold()), None)


def _matches(reader, entry, item, pcm, *, assigned):
    if (
        not entry
        or entry[0] != item.path.rsplit("/", 1)[1]
        or entry[1] != "file"
        or entry[3] != len(pcm) + DEVICE_SAMPLE_HEADER
        or entry[4]
    ):
        return False
    check = verify(reader, item.path, None, pcm)
    if not check["content_verified"] or check["device_hash"] != entry[2]:
        return False
    if assigned:
        linked = verify(reader, None, item.number, pcm)
        return linked["content_verified"] and linked["device_hash"] == entry[2]
    return True


def _inspect(reader, plan, items, change, before, target):
    state = single.capture(reader, change.target.destination)
    rows, _, _ = inventory._decode_ram(state.snapshot)
    blocked = list(state.blockers)
    if state.missing:
        blocked.append("missing_destination")
    if [row["number"] for row in rows] != [item.number for item in items]:
        blocked.append("unexpected_ram_numbers")
    variant = _entry(state, change.alternate)
    if change.restore and not variant:
        blocked.append("missing_replacement")
    if not change.restore and not variant and state.drive_free < len(target) + DEVICE_SAMPLE_HEADER:
        blocked.append("insufficient_drive_space")
    # Do not count on the old sample being released before 0x19 completes.
    if state.ram_free < len(target):
        blocked.append("insufficient_ram")
    if not blocked:
        for item, row in zip(items, rows, strict=True):
            entry = _entry(state, item)
            assigned = None if change.restore and item.number == change.target.number else row
            if (
                not entry
                or entry[0] != item.path.rsplit("/", 1)[1]
                or not sample_batch._check_existing(reader, item, plan, entry, assigned)
            ):
                blocked.append(f"original_mismatch:{item.number:03}")
                break
    if not blocked and variant:
        pcm = before if change.restore else target
        original = _entry(state, items[change.target.number - 1])
        if variant[2:4] == original[2:4] or not _matches(
            reader, variant, change.alternate, pcm, assigned=change.restore
        ):
            blocked.append("replacement_mismatch")
    if not blocked and single.capture(reader, change.target.destination) != state:
        raise ValueError("Storage changed during replacement checks.")
    return replace(state, blockers=tuple(blocked))


def _report(change):
    return {
        "sent": False,
        "restore": change.restore,
        "number": change.target.number,
        "destination": change.target.destination,
        "before_path": change.before.path,
        "path": change.target.path,
        "manifest_sha256": change.target.manifest_sha256,
        "project_verified": False,
        "project_saved": False,
    }


def _timeout(plan, before, target):
    return sample_batch._timeout(plan) + 1.2 * ((len(before) + len(target)) // storage_wire.BLOCK + 1)


def preview(manifest: str, number: int, wav: str, *, restore=False, request=False, destination=None):
    """Validate both local WAVs. Only a read-only hardware check can issue a token."""
    global _pending
    if type(restore) is not bool or type(request) is not bool:
        raise ValueError("Expected boolean replacement flags.")
    plan, items, change, before, target = _local(manifest, number, wav, restore, destination)
    report = {
        **_report(change),
        "requested": request,
        "before_frames": len(before) // 2,
        "frames": len(target) // 2,
        "wav_sha256": change.target.wav_sha256,
        "replacement_path": change.alternate.path,
        "affected_patterns": [addr for addr, p in plan.patterns.items() if number in p["samples"]],
    }
    if request:
        with single._gate:
            _pending = None
            with storage_wire.open_reader(timeout=_timeout(plan, before, target)) as reader:
                state = _inspect(reader, plan, items, change, before, target)
            report.update(
                firmware=state.version, blockers=list(state.blockers), reuse=bool(_entry(state, change.target))
            )
            if not state.blockers:
                token = secrets.token_urlsafe(24)
                _pending = Pending(change, state, token, time.monotonic() + single.TTL)
                report.update(confirmation_id=token, expires_in_seconds=single.TTL)
    return report


def _execute(writer, pending, before, target):
    change, state = pending.change, pending.state
    item = change.target
    number = item.number
    old, _, tracks = inventory._decode_ram(state.snapshot)
    entry = _entry(state, item)
    reuse = bool(entry)
    stage = "verify destination"
    try:
        if not reuse:
            if change.restore:
                raise ValueError("Cannot recreate a missing original.")
            stage = "stage alternate on +Drive"
            staged, _ = single.store_one(writer, item, target, state, drive_only=True)
            entry = (
                item.path.rsplit("/", 1)[1],
                "file",
                staged["file_check"]["device_hash"],
                len(target) + DEVICE_SAMPLE_HEADER,
                False,
            )
            current = single.capture(writer, item.destination)
            if current != replace(state, listing=tuple(sorted((*state.listing, entry))), drive_free=current.drive_free):
                raise ValueError("Unexpected device, storage or VIEW RAM change while staging.")
            state = current
        stage = "verify current assignment"
        source = _entry(state, change.before)
        if source[2:4] == entry[2:4] or not _matches(writer, source, change.before, before, assigned=True):
            raise ValueError("Previous audio changed or sample identifiers are ambiguous.")
        if single.capture(writer, item.destination) != state:
            raise ValueError("Device, RAM or storage changed before assignment.")
        if time.monotonic() >= pending.expires:
            raise ValueError("Replacement preview expired before assignment.")
        stage = "assign occupied number"
        writer.assign(item)
        stage = "verify replacement"
        current = single.capture(writer, item.destination)
        expected = replace(state, snapshot=current.snapshot, ram_free=current.ram_free)
        rows, _, after_tracks = inventory._decode_ram(current.snapshot)
        expected_rows = [dict(row, hash=entry[2], size=entry[3]) if row["number"] == number else row for row in old]
        if current != expected or rows != expected_rows or after_tracks != tracks:
            raise ValueError("Unexpected storage, VIEW RAM or track assignment change.")
        assigned = verify(writer, None, number, target)
        if (
            not assigned["content_verified"]
            or assigned["device_hash"] != entry[2]
            or single.capture(writer, item.destination) != current
        ):
            raise ValueError("Could not verify the new assignment.")
    except Exception as exc:
        raise ValueError(f"Stopped at {stage}. Changes may remain. Inspect before retrying. {exc}") from exc
    return {
        **_report(change),
        "sent": True,
        "assignment": assigned,
        "reused": reuse,
        "preserved_samples": len(old) - 1,
    }


def upload(confirmation_id: str, *, project_confirmed=False, send=False):
    """Consume one live preview. The user must verify project identity and stopped transport."""
    global _pending
    if type(project_confirmed) is not bool or type(send) is not bool:
        raise ValueError("Expected boolean replacement flags.")
    with single._gate:
        pending = _pending
        if not pending or pending.token != confirmation_id:
            raise ValueError("No matching live replacement preview.")
        if time.monotonic() >= pending.expires:
            _pending = None
            raise ValueError("Replacement preview expired.")
        change = pending.change
        if not send:
            return _report(change)
        if not project_confirmed:
            raise ValueError("Confirm the dedicated project and stopped sequencer before sending.")
        _pending = None
        item = change.target
        plan, items, current, before, target = _local(
            item.manifest, item.number, change.wav, change.restore, item.destination
        )
        if current != change:
            raise ValueError("Manifest or WAV changed after preview.")
        timeout = _timeout(plan, before, target)
        with single.writer_session(timeout) as writer:
            # The operator already confirmed within the TTL. A fresh full read may take longer.
            pending = replace(pending, expires=time.monotonic() + timeout)
            state = _inspect(writer, plan, items, change, before, target)
            if state.blockers or state != pending.state:
                raise ValueError("Device, assignments or storage changed after preview.")
            if time.monotonic() >= pending.expires:
                raise ValueError("Replacement preview expired.")
            return _execute(writer, pending, before, target)
