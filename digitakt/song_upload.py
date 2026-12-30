"""Add SONG MODE to a new saved Mk1 project. Never address a working buffer or replace a project."""

import hashlib
import re
import secrets
import time
from copy import deepcopy
from dataclasses import dataclass

from . import (
    direct,
    inventory,
    pattern_upload,
    project_encode,
    project_payload,
    project_songs,
    project_write_wire,
    sample_upload,
    saved_project,
)
from . import pattern_builder as pb
from .pattern_fx import patch_shared
from .patterns import decode_pattern, index_of
from .transfer import prepare


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def track_guide(plan, track):
    """TRACK NO may span Act boundaries. Do not lose repeats or carry over neighboring tracks."""
    if type(track) is not int or track < 1:
        raise ValueError("Expected a positive TRACK NO.")
    rows = []
    for act in range(1, len(plan.songs) + 1):
        for row in direct._guide(plan, act)["rows"]:
            if plan.patterns[row["pattern"]]["song"] == track:
                rows.append({**row, "row": len(rows) + 1})
    if not 1 <= len(rows) <= 99:
        raise ValueError("Expected an indexed track with 1–99 rows. Select Acts for a longer track.")
    return {"act": None, "track": track, "rows": rows, "end": "STOP"}


def _guides(manifest, track, act, diagnostic, shared_fx=None):
    if type(diagnostic) is not bool:
        raise ValueError("Expected a boolean diagnostic flag.")
    if diagnostic:
        if manifest is not None or act is not None or track is not None or shared_fx is not None:
            raise ValueError("The two-row diagnostic cannot be combined with a set.")
        rows = [
            {"row": 1, "pattern": "A01", "repeat": 1, "length": 64, "bpm": 88, "muted_trigs": [1]},
            {"row": 2, "pattern": "A02", "repeat": 1, "length": 32, "bpm": 112, "muted_trigs": [16]},
        ]
        return None, {1: {"act": None, "rows": rows, "end": "STOP"}}
    if not manifest or (track is not None and act is not None):
        raise ValueError("Supply a manifest. Select either TRACK NO, one Act or the entire set.")
    plan = prepare(manifest)
    if track is not None:
        guides = {1: track_guide(plan, track)}
    else:
        numbers = range(1, len(plan.songs) + 1) if act is None else [act]
        guides = {n: direct._guide(plan, n) for n in numbers}
    if shared_fx is not None:
        if not isinstance(shared_fx, dict) or not shared_fx or shared_fx.keys() - set(_addresses(guides)):
            raise ValueError("Specify saved FX only for patterns referenced by the selected songs.")
        for address, values in shared_fx.items():
            plan.packets[address], _ = patch_shared(plan.packets[address], values)
    return plan, guides


def _addresses(guides):
    return list(dict.fromkeys(r["pattern"] for guide in guides.values() for r in guide["rows"]))


def _build(raw, plan, guides, target, *, source_label=None, copy_name=None):
    if plan is None:
        project_songs._empty(raw)
    else:
        # Only the selected rows need to exist in the saved project. A +Drive project
        # can lag behind a successful PatternKit transfer until the user saves it.
        for address in _addresses(guides):
            index = index_of(address)
            ps, ks = pb.PATTERN_SIZEOF[9], pb.KIT_SIZEOF[9]
            p = project_payload._PATTERN + index * ps
            k = project_payload._KIT + index * ks
            expected, _, _ = decode_pattern(plan.packets[address])
            if raw[p : p + ps] != expected[:ps] or raw[k : k + ks] != expected[ps:]:
                raise ValueError(f"{address}: saved pattern or kit differs from the set. Check the source and SAVE.")
    copy = project_songs.with_songs(raw, guides)
    if copy == raw:
        raise ValueError("The selected songs already match. No copy needed.")
    if copy_name is not None:
        # Verify the bounded Mk1 name field against LIST before editing even one byte.
        # Old text after the first NUL can survive a rename on OS 1.51A.
        if raw[8:24].split(b"\0", 1)[0] != source_label.encode("cp1252"):
            raise ValueError("Saved project name field does not match the catalog.")
        copy = copy[:8] + copy_name.encode("ascii").ljust(16, b"\0") + copy[24:]
    return project_encode.encode_saved(copy, target)


def _number(value):
    if value is not None and (type(value) is not int or not 1 <= value <= 128):
        raise ValueError("Expected project number 1–128.")


def _vacant_image(reader, number):
    """A deleted project can still return old rows. Require both invalidation markers and CRC."""
    data = saved_project._download(reader, number)
    header = bytearray(project_payload._HEADER)
    header[9:13] = b"0089"
    header[17:21] = b"\xff" * 4
    header[24] = number - 1
    if not data.startswith(header):
        raise ValueError("Missing vacant Mk1 project header. Overwrite is disabled.")
    raw = project_payload.decode_blocks_checked(data)
    # A never-populated address returned a completely zero-filled expanded image.
    # A cleared address can retain the previous data beyond the cleared prefix.
    if any(raw[:48]) or (raw[-4:] != bytes.fromhex("bacef00c") and any(raw)):
        raise ValueError("Missing cleared project marker. Overwrite is disabled.")
    return _digest(data)


def _state(reader, *, target=None):
    device = saved_project._identity(reader)
    ram = reader.ram()
    inventory._decode_ram(ram)
    entries = saved_project._catalog(reader, complete=True)
    proof = None
    if isinstance(entries, saved_project.DensePrefix) and target == len(entries) + 1:
        proof = _vacant_image(reader, target)
        again = saved_project._catalog(reader, complete=True)
        if not isinstance(again, saved_project.DensePrefix) or again != entries:
            raise ValueError("Project catalog changed while checking vacancy.")
    return device, _digest(ram), entries, proof


def _free(entries, number):
    if isinstance(entries, saved_project.DensePrefix):
        return number == len(entries) + 1
    entry = entries.get(number)
    # Some listings omit unused numbers. An explicit placeholder must be entirely empty.
    return entry is None or (
        not entry.valid and entry.label == "" and not entry.size and entry.record[-4:] == b"\x00\x7e\x00\x00"
    )


def _capture(reader, project, source, target, plan, guides, copy_name):
    state = _state(reader, target=target)
    entries = state[2]
    number, _ = saved_project._select(entries, saved_project._key(project), source)
    if copy_name and any(item.label.casefold() == copy_name.casefold() for item in entries.values()):
        raise ValueError("Copy name already in use.")
    if target is None:
        if isinstance(entries, saved_project.DensePrefix):
            candidate = len(entries) + 1
            checked = _state(reader, target=candidate)
            if checked[:3] != state[:3] or not checked[3]:
                raise ValueError("Unconfirmed vacancy at the end of the project list.")
            return number, [candidate]
        return number, [n for n in range(1, 129) if _free(entries, n)]
    if target == number or not _free(entries, target):
        raise ValueError("Destination project number is occupied or uncertain. Overwrite is disabled.")
    original = saved_project._download(reader, number)
    raw = project_payload.decode_saved(original, number)
    encoded = _build(raw, plan, guides, target, source_label=entries[number].label, copy_name=copy_name)
    if _state(reader, target=target) != state:
        raise ValueError("Device, VIEW RAM or project directory changed during preflight.")
    return number, (state, original, encoded)


def _verify(reader, state, source, target, original, encoded, guides, copy_name):
    current = _state(reader)

    def others(entries):
        return {n: item for n, item in entries.items() if n != target}

    entry = current[2].get(target)
    if (
        current[:2] != state[:2]
        or others(current[2]) != others(state[2])
        or not entry
        or not entry.valid
        or entry.label != (copy_name or state[2][source].label)
    ):
        raise ValueError("Device, VIEW RAM, new entry or other project metadata failed verification.")
    saved = project_payload.decode_saved(saved_project._download(reader, target), target)
    # Device may choose a different, equivalent compression.
    if saved != project_payload.decode_saved(encoded, target):
        raise ValueError("Saved copy differs from the intended project image.")
    comparisons = {}
    for number, guide in guides.items():
        check = project_songs.compare_guide(project_songs.describe_songs(saved, number), guide)
        if not check["stored_fields_match"]:
            raise ValueError(f"SONG {number} failed readback.")
        comparisons[number] = check
    before = project_payload.decode_saved(original, source)
    if (
        project_payload.decode_saved(saved_project._download(reader, source), source) != before
        or _state(reader) != current
    ):
        raise ValueError("Source project or device state changed during readback.")
    return {
        "target_project": entry.label,
        "source_unchanged": True,
        "copy_verified": True,
        "comparisons": comparisons,
        "playback_verified": False,
    }


@dataclass(frozen=True)
class _Preview:
    project: str
    source: int
    target: int
    manifest: str | None
    track: int | None
    act: int | None
    diagnostic: bool
    copy_name: str | None
    shared_fx: dict | None
    manifest_digest: str | None
    state: tuple
    original_digest: str
    encoded_digest: str
    token: str
    expires: float


_pending: _Preview | None = None
_TTL = 300


def preview(
    project,
    manifest=None,
    *,
    target_number=None,
    project_number=None,
    track=None,
    act=None,
    diagnostic=False,
    copy_name=None,
    shared_fx=None,
    request=False,
):
    """No USB by default. A read without a target only offers possible destination numbers."""
    global _pending
    saved_project._key(project)
    if copy_name is not None and (
        not isinstance(copy_name, str)
        or not re.fullmatch(r"[A-Z0-9][A-Z0-9 _-]{0,14}", copy_name)
        or copy_name != copy_name.strip()
        or copy_name.casefold() == project.casefold()
    ):
        raise ValueError("Choose a distinct copy name of 1–15 uppercase ASCII letters, digits, spaces, _ or -.")
    _number(project_number)
    _number(target_number)
    if project_number is not None and project_number == target_number:
        raise ValueError("Choose a different, free destination project number.")
    if type(request) is not bool:
        raise ValueError("Expected a boolean request flag.")
    plan, guides = _guides(manifest, track, act, diagnostic, shared_fx)
    digest = plan.manifest_sha256 if plan else None
    details = []
    for number, guide in guides.items():
        rows = guide["rows"]
        details.append(
            {
                "song": number,
                "rows": len(rows),
                "end": guide["end"],
                "patterns": _addresses({number: guide}),
                "rows_with_mutes": sum(bool(r["muted_trigs"]) for r in rows),
                "record_sha256": _digest(project_songs.render_song(guide)),
            }
        )
    report = {
        "requested": request,
        "sent": False,
        "mode": "saved_project_copy",
        "experimental": True,
        "source_project": project,
        "source_number": project_number,
        "target_number": target_number,
        "copy_name": copy_name,
        "expected_shared_fx": shared_fx,
        "track": track,
        "act": act,
        "diagnostic": diagnostic,
        "manifest_sha256": digest,
        "songs": details,
        "includes_unsaved_edits": False,
        "playback_verified": False,
    }
    if not request:
        return report
    with sample_upload._gate:
        _pending = None
        with saved_project.open_reader(timeout=180) as reader:
            source, result = _capture(reader, project, project_number, target_number, plan, guides, copy_name)
        report["source_number"] = source
        if target_number is None:
            return {**report, "available_numbers": result, "needs_target_number": True}
        state, original, encoded = result
        token = secrets.token_hex(16)
        _pending = _Preview(
            project,
            source,
            target_number,
            manifest,
            track,
            act,
            diagnostic,
            copy_name,
            deepcopy(shared_fx),
            digest,
            state,
            _digest(original),
            _digest(encoded),
            token,
            time.monotonic() + _TTL,
        )
        return {
            **report,
            "confirmation_id": token,
            "expires_in_seconds": _TTL,
            "source_sha256": _digest(original),
            "payload_sha256": _digest(encoded),
            "payload_bytes": len(encoded),
            "warning": "Confirm the free number, saved source, exclusive USB access and stopped sequencer.",
            "same_name": copy_name is None,
        }


def upload(confirmation_id, *, project_confirmed=False, send=False):
    global _pending
    if type(send) is not bool or type(project_confirmed) is not bool:
        raise ValueError("Expected boolean project_confirmed and send.")
    with sample_upload._gate:
        job = _pending
        if not job or not isinstance(confirmation_id, str) or job.token != confirmation_id:
            raise ValueError("No matching live song preview in this process.")
        if time.monotonic() >= job.expires:
            _pending = None
            raise ValueError("Song preview expired.")
        report = {"source_number": job.source, "target_number": job.target, "sent": False}
        if not send:
            return report
        if not project_confirmed:
            raise ValueError("Confirm saved source, free destination, exclusive access and stopped sequencer.")
        _pending = None
        plan, guides = _guides(job.manifest, job.track, job.act, job.diagnostic, job.shared_fx)
        if (plan.manifest_sha256 if plan else None) != job.manifest_digest:
            raise ValueError("Manifest changed after song preview.")
        with project_write_wire.open_writer(timeout=480) as reader:
            _, (state, original, encoded) = _capture(
                reader, job.project, job.source, job.target, plan, guides, job.copy_name
            )
            if state != job.state or _digest(original) != job.original_digest or _digest(encoded) != job.encoded_digest:
                raise ValueError("Device, project, directory or song data changed after preview.")
            name = f"project-{job.source}-{secrets.token_hex(10)}.payload"
            path, _ = pattern_upload._save_backup(name, original)
            if _state(reader, target=job.target) != state or time.monotonic() >= job.expires:
                raise ValueError("State changed or preview expired before write.")
            try:
                reader.upload(job.target, encoded)
                result = _verify(reader, state, job.source, job.target, original, encoded, guides, job.copy_name)
            except Exception as exc:
                raise ValueError(
                    f"Project {job.target} may be incomplete or already written. Do not retry. "
                    f"Inspect the device and read back first. Source backup {path}. {exc}"
                ) from exc
    return {**report, **result, "sent": True, "backup": path, "backup_sha256": job.original_digest}
