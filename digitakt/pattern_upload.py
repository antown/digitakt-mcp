"""Guard Mk1 pattern transfers with verified PCM, local backups and per-address readback."""

import hashlib
import os
import re
import secrets
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

import mido
import rtmidi

from . import inventory, midi, midi_io, pattern_queue, sample_batch, sample_readback, sample_upload
from . import pattern_builder as pb
from .pattern_fx import patch_shared
from .pattern_progress import Progress
from .patterns import decode_pattern, index_of
from .projects import SIZE
from .sample_map import DEVICE_SAMPLE_HEADER
from .storage_wire import Reader
from .transfer import _read, prepare


class _Device(Reader):
    """Storage and PatternKit reads must share ports, the MIDI lock and traffic checks."""

    def __init__(self, src, dst, timeout):
        self.src, self.dst = src, dst
        super().__init__(self.exchange, time.monotonic() + timeout)

    def poll(self):
        message = self.src.poll()
        if message and message.type not in ("clock", "active_sensing", "stop", "sysex"):
            raise ValueError(f"Unexpected MIDI traffic: {message.type}.")
        return message

    def idle(self, seconds=1.0):
        end = time.monotonic() + seconds
        ticks = 0
        while time.monotonic() < end:
            message = self.poll()
            if message is None:
                time.sleep(0.001)
            elif message.type == "sysex":
                raise ValueError("Unexpected SysEx while idle.")
            elif message.type == "clock":
                ticks += 1
        if not 6 * seconds <= ticks <= 130 * seconds:
            raise ValueError("Missing or unexpected MIDI clock. Check CLOCK SEND.")

    def exchange(self, request):
        time.sleep(0.012)
        self.dst.send(mido.Message.from_bytes(request))
        end = time.monotonic() + 4
        while time.monotonic() < end:
            message = self.poll()
            if message is None:
                time.sleep(0.001)
            elif message.type == "sysex":
                return bytes(message.bytes())
        raise TimeoutError("No storage response from Digitakt Mk1.")

    def read(self, address):
        return midi_io.read_packet(index_of(address) + 1, self, self.dst)

    def write(self, address, packet):
        if packet[9] != index_of(address):
            raise ValueError("Wrong PatternKit address.")
        self.dst.send(mido.Message.from_bytes(packet))
        self.idle(4.6)


def _timeout(plan):
    # A single batch can cover several banks. Include the guarded per-pattern idle intervals.
    return sample_batch._timeout(plan) + 480 + 12 * max(0, len(plan.packets) - 16)


@contextmanager
def _session(plan):
    with midi.EXCHANGE:
        output = rtmidi.MidiOut()
        try:
            dst = midi.unique(output.get_ports())
        finally:
            output.delete()
        src = midi.unique(mido.get_input_names())
        with midi.input_port(src) as source, mido.open_output(dst, autoreset=False) as target:
            device = _Device(source, target, _timeout(plan))
            device.idle()
            device.identify()
            yield device


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _targets(plan, patterns, shared_fx):
    if type(patterns) is not list or not 1 <= len(patterns) <= 16:
        raise ValueError("Specify 1–16 adjacent patterns in a single bank.")
    indices = [index_of(address) for address in patterns]
    if indices != list(range(indices[0], indices[0] + len(indices))) or indices[0] // 16 != indices[-1] // 16:
        raise ValueError("Expected distinct ascending adjacent addresses in a single bank.")
    return _selected(plan, patterns, shared_fx)


def _batch_targets(plan, patterns, shared_fx):
    if type(patterns) is not list or not 1 <= len(patterns) <= 127:
        raise ValueError("Specify 1–127 pattern addresses after the verified pilot.")
    indices = [index_of(a) for a in patterns]
    if any(b <= a or (a // 16 == b // 16 and b != a + 1) for a, b in pairwise(indices)):
        raise ValueError("Use ascending, distinct addresses, adjacent within each bank.")
    if not plan.packets or indices[0] <= index_of(next(iter(plan.packets))):
        raise ValueError("Transfer and verify the pilot alone before a batch.")
    return _selected(plan, patterns, shared_fx)


def _selected(plan, patterns, shared_fx):
    if not plan.packets or set(patterns) - plan.packets.keys():
        raise ValueError("Unknown pattern in the transfer plan.")
    pilot = next(iter(plan.packets))
    packets = {a: plan.packets[a] for a in dict.fromkeys([pilot, *patterns])}
    edits = {}
    if shared_fx is not None:
        if not isinstance(shared_fx, dict) or not shared_fx or shared_fx.keys() - packets.keys():
            raise ValueError("Specify shared FX only for the selected patterns or pilot.")
        for address, values in shared_fx.items():
            packets[address], edits[address] = patch_shared(packets[address], values)
    return pilot, pattern_queue._validated(packets, "target"), edits


def _identity(reader):
    device = reader.device_id()
    if len(device) != 4 or device in (bytes(4), b"\xff" * 4) or inventory.firmware(reader) != "1.51A":
        raise ValueError("Expected a uniquely identified Digitakt Mk1 on OS 1.51A.")
    return device


def _assignments(snapshot):
    rows, _, _ = inventory._decode_ram(snapshot)
    return [(row["number"], row["hash"], row["size"]) for row in rows]


def is_empty_pattern(packet: bytes, address: str, template_a01_sha256: str | None = None) -> bool:
    """Compare a canonical packet to a blank Mk1 kit, without changing the original."""
    try:
        index = index_of(address)
        raw, _, _ = decode_pattern(packet)
    except ValueError:
        return False
    # Unused patterns can still reference kit zero.
    kit_index = raw[pb.PATTERN_KIT_INDEX[9]]
    if packet[9] != index or kit_index not in (0, index):
        return False
    blank = pb._get_v9_blank_template()
    title = raw[25092:25108].rstrip(b"\0")
    if template_a01_sha256 is not None:
        # A reviewed copy of a template must match both the entire packet and this
        # exact variation. The digest alone never authorizes other custom settings.
        if (
            address != "A01"
            or title
            or type(template_a01_sha256) is not str
            or template_a01_sha256 != _digest(packet)
        ):
            return False
        blank[26613], blank[26658], blank[26721] = 241, 1, 1
    elif title not in (b"", f"KIT {kit_index + 1}".encode(), f"KIT {index + 1}".encode()):
        return False
    raw[pb.PATTERN_KIT_INDEX[9]] = blank[pb.PATTERN_KIT_INDEX[9]]
    raw[25092:25108] = blank[25092:25108]
    # A second exact blank layout observed in Mk1 backups has both levels at 100.
    if raw[26462:26467:4] == b"\x64\x64":
        raw[26462:26467:4] = blank[26462:26467:4]
    return raw == blank


def _validate_template(pilot, patterns, template_a01_sha256):
    if template_a01_sha256 is None:
        return
    if pilot != "A01" or patterns != ["A01"]:
        raise ValueError("A template digest is only valid for pilot A01 alone.")
    if type(template_a01_sha256) is not str or not re.fullmatch(r"[a-f0-9]{64}", template_a01_sha256):
        raise ValueError("Expected 64 lowercase hexadecimal characters for template_a01_sha256.")


def _locations(reader, snapshot, plan):
    """Fingerprint every assigned path against its directory. No cross-session PCM cache."""
    directories = {}
    paths = []
    for sample in plan.samples:
        number = sample["number"]
        row = inventory.assignment(reader, snapshot, number)
        path = row["path"]
        parent, _, name = path.rpartition("/")
        if parent not in directories:
            directories[parent] = {entry["name"]: entry for entry in inventory.drive(reader, parent or "/")}
        entry = directories[parent].get(name)
        if (
            not entry
            or entry["kind"] != "file"
            or entry["protected"]
            or row["size"] != DEVICE_SAMPLE_HEADER + sample["frames"] * 2
            or (row["hash"], row["size"]) != (entry["hash"], entry["size"])
        ):
            raise ValueError(f"VIEW RAM {number:03}: unexpected +Drive file or metadata.")
        paths.append(path)
    return tuple(paths)


def _capture(reader, plan, targets, pilot, patterns, template_a01_sha256=None):
    state, _ = _scan(reader, plan, targets, pilot, patterns, template_a01_sha256, Progress())
    return state


def _scan(reader, plan, targets, pilot, patterns, template_a01_sha256, progress, *, batch=False, approved=None):
    # Preview and upload use separate sessions. A batch never relies on an earlier PCM check.
    progress.start("preview" if approved is None else "check", len(targets))
    _validate_template(pilot, patterns, template_a01_sha256)
    device = _identity(reader)
    snapshot = reader.ram()
    occupied = _assignments(snapshot)
    if [n for n, _, _ in occupied] != [s["number"] for s in plan.samples]:
        raise ValueError("VIEW RAM must contain exactly the planned sample numbers.")
    if approved is not None and (device, snapshot) != approved.state[:2]:
        raise ValueError("Device or VIEW RAM differs from the approved preview.")
    paths = _locations(reader, snapshot, plan) if batch else None
    if batch and approved is not None and paths != approved.paths:
        raise ValueError("+Drive paths changed after preview.")
    baseline = {}
    for address, target in targets.items():
        current = reader.read(address)
        if current != target or template_a01_sha256 is not None:
            if address == pilot and patterns != [pilot]:
                raise ValueError(f"Transfer and verify {pilot} alone first.")
            if not is_empty_pattern(current, address, template_a01_sha256):
                raise ValueError(f"{address}: destination is occupied or not a recognized empty pattern.")
        baseline[address] = current
        progress.advance(address)
    if approved is not None and baseline != approved.state[2]:
        raise ValueError("Patterns differ from the approved preview.")
    if not batch or approved is not None:
        progress.start("pcm", len(occupied))
        for number, sample_hash, _ in occupied:
            result = sample_readback.verify(reader, None, number, sample_readback.local_pcm(plan, number))
            if paths and result["path"] != paths[number - 1]:
                raise ValueError(f"VIEW RAM {number:03}: +Drive path changed during verification.")
            if not result["content_verified"] or result["device_hash"] != sample_hash:
                raise ValueError(f"VIEW RAM {number:03}: assigned audio differs from the planned PCM.")
            progress.advance(plan.samples[number - 1]["file"].removesuffix(".wav"))
    if reader.ram() != snapshot or _identity(reader) != device:
        raise ValueError("Device or VIEW RAM changed during preview.")
    if any(reader.read(a) != packet for a, packet in baseline.items()):
        raise ValueError("Pattern changed during preview.")
    return (device, snapshot, baseline), paths


def _backup(originals):
    data = b"".join(originals.values())
    name = f"{next(iter(originals))}-{next(reversed(originals))}-{secrets.token_hex(10)}.syx"
    return _save_backup(name, data)


def _save_backup(name: str, data: bytes):
    if not re.fullmatch(r"[a-zA-Z0-9-]+\.(syx|payload)", name):
        raise ValueError("Invalid backup file name.")
    root = Path(os.environ.get("DIGITAKT_ROOT", ""))
    if not root.is_absolute():
        raise ValueError("Set DIGITAKT_ROOT to an absolute directory.")
    # Traverse with directory descriptors. Never follow a symlink underneath the configured root.
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(root.resolve(strict=True), flags)
        stack.callback(os.close, parent)
        for part in ("work", "digitakt-backups"):
            try:
                os.mkdir(part, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
            parent = os.open(part, flags, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent), "rb") as stream:
            saved = stream.read(len(data) + 1)
        if saved != data:
            raise ValueError("Rollback file failed byte comparison.")
    return f"work/digitakt-backups/{name}", saved


@dataclass(frozen=True)
class _Preview:
    manifest: str
    digest: str
    pilot: str
    patterns: tuple[str, ...]
    targets: dict[str, bytes]
    state: tuple
    token: str
    expires: float
    template_a01_sha256: str | None = None


@dataclass(frozen=True, kw_only=True)
class _BatchPreview(_Preview):
    paths: tuple[str, ...]


_pending: _Preview | None = None


def preview(
    manifest: str, patterns: list[str], *, shared_fx=None, request=False, template_a01_sha256: str | None = None
) -> dict:
    """Retain the original strict preview, including its independent full PCM check."""
    return _preview(manifest, patterns, shared_fx, request, template_a01_sha256, batch=False)


def preview_batch(manifest: str, patterns: list[str], *, shared_fx=None, request=False) -> dict:
    """Preview post-pilot banks together. Compare every PCM in the write session before backup."""
    return _preview(manifest, patterns, shared_fx, request, None, batch=True)


def _preview(manifest, patterns, shared_fx, request, template_a01_sha256, *, batch):
    global _pending
    if type(request) is not bool:
        raise ValueError("Expected a boolean request flag.")
    if type(patterns) is list:
        patterns = patterns.copy()
    plan = prepare(manifest)
    select = _batch_targets if batch else _targets
    pilot, targets, edits = select(plan, patterns, shared_fx)
    _validate_template(pilot, patterns, template_a01_sha256)
    result = {
        "mode": "preflight" if request else "offline",
        "requested": request,
        "sent": False,
        "patterns": list(patterns),
        "pilot": pilot,
        "manifest_sha256": plan.manifest_sha256,
        "target_sha256": {a: _digest(p) for a, p in targets.items()},
        "shared_fx_edits": edits,
        "sample_count": len(plan.samples),
        "project_verified": False,
    }
    if batch:
        result.update(
            banks=list(dict.fromkeys(address[0] for address in patterns)),
            pcm_verification="once_before_writing",
            verified_samples=0,
        )
    if request:
        progress = Progress()
        with sample_upload._gate:
            _pending = None
            with _session(plan) as reader:
                state, paths = _scan(reader, plan, targets, pilot, patterns, template_a01_sha256, progress, batch=batch)
            baseline = state[2]
            pending = [a for a in patterns if baseline[a] != targets[a]]
            result.update(
                firmware="1.51A",
                verified_samples=0 if batch else len(plan.samples),
                checked_assignments=len(plan.samples),
                stages=progress.summary(),
                baseline_sha256={a: _digest(p) for a, p in baseline.items()},
                skipped=[a for a in patterns if a not in pending],
                pending=pending,
            )
            if pending:
                token = secrets.token_urlsafe(24)
                preview_type = _BatchPreview if batch else _Preview
                _pending = preview_type(
                    manifest,
                    plan.manifest_sha256,
                    pilot,
                    tuple(patterns),
                    targets,
                    state,
                    token,
                    time.monotonic() + sample_upload.TTL,
                    template_a01_sha256,
                    **({"paths": paths} if batch else {}),
                )
                result.update(confirmation_id=token, expires_in_seconds=sample_upload.TTL)
    return result


def _batch_guard(reader, plan, job):
    """Recheck bindings at bank boundaries inside this same exclusive session."""
    device, ram, _ = job.state
    if _identity(reader) != device or _assignments(reader.ram()) != _assignments(ram):
        raise ValueError("Device or VIEW RAM changed during the batch.")
    if _locations(reader, ram, plan) != job.paths or _assignments(reader.ram()) != _assignments(ram):
        raise ValueError("+Drive or VIEW RAM changed during the batch.")
    _check_manifest(plan, job)


def _check_manifest(plan, job):
    if _digest(_read(plan.audio_dir.parent / "Transfer.sha256", 2**20)) != job.digest:
        raise ValueError("Transfer manifest changed during the batch.")


def _execute(reader, plan, job, *, backup_fn=None):
    patterns = list(job.patterns)
    device, ram, baseline = job.state
    # Admission consumes the short confirmation window. A full PCM read can exceed it.
    deadline = time.monotonic() + _timeout(plan)
    progress = Progress()
    batch = isinstance(job, _BatchPreview)
    _scan(reader, plan, job.targets, job.pilot, patterns, job.template_a01_sha256, progress, batch=batch, approved=job)
    if batch:
        _batch_guard(reader, plan, job)
    if time.monotonic() >= deadline:
        raise ValueError("Pattern recheck exceeded its time limit.")
    originals = {a: baseline[a] for a in patterns if baseline[a] != job.targets[a]}
    path, saved = (backup_fn or _backup)(originals)
    if type(saved) is not bytes or saved != b"".join(originals.values()):
        raise ValueError("Rollback image failed byte comparison.")
    copies = {a: saved[i * SIZE : (i + 1) * SIZE] for i, a in enumerate(originals)}
    targets = {a: job.targets[a] for a in originals}
    confirmed = []
    attempted = set()
    progress.start("write", len(originals))

    def write(address, packet):
        reader.idle()
        if batch and (not confirmed or confirmed[-1][0] != address[0]):
            _batch_guard(reader, plan, job)
        current = reader.ram()
        if (
            _identity(reader) != device
            or _assignments(current) != _assignments(ram)
            or (not attempted and current != ram)
        ):
            raise ValueError("Device or VIEW RAM assignments changed.")
        if address != job.pilot and reader.read(job.pilot) != job.targets[job.pilot]:
            raise ValueError("Pilot pattern changed.")
        if reader.read(address) != originals[address]:
            raise ValueError("Destination changed.")
        if batch:
            _check_manifest(plan, job)
        attempted.add(address)
        return reader.write(address, packet)

    def read(address):
        packet = reader.read(address)
        if packet == targets[address]:
            if address not in attempted:
                raise ValueError("Destination changed after backup.")
            confirmed.append(address)
            progress.advance(address)
        return packet

    try:
        # _capture also accepts empty kit-zero references, unlike the generic baseline validator.
        pattern_queue._run(targets, originals, read, write, lambda a, _: copies[a])
        if _identity(reader) != device or _assignments(reader.ram()) != _assignments(ram):
            raise ValueError("Device or VIEW RAM assignments changed.")
        progress.start("final", len(job.targets))
        for address, packet in job.targets.items():
            if reader.read(address) != packet:
                raise ValueError(f"Final bank comparison failed at {address}.")
            if batch and address == next(reversed(job.targets)):
                _batch_guard(reader, plan, job)
            progress.advance(address)
    except Exception as exc:
        raise ValueError(f"Stopped. No automatic retry. Read back {confirmed}. Backup: {path}. {exc}") from exc
    return {
        "sent": True,
        "confirmed": confirmed,
        "verified_samples": len(plan.samples),
        "stages": progress.summary(),
        "skipped": [a for a in patterns if a not in originals],
        "backup": path,
        "backup_sha256": _digest(saved),
        "project_saved": False,
    }


def upload(confirmation_id: str, *, project_confirmed=False, send=False) -> dict:
    """Confirm the intended project, stopped sequencer and selected destinations before sending."""
    global _pending
    if type(send) is not bool or type(project_confirmed) is not bool:
        raise ValueError("Expected boolean project_confirmed and send.")
    with sample_upload._gate:
        job = _pending
        if not job or not isinstance(confirmation_id, str) or confirmation_id != job.token:
            raise ValueError("No matching live pattern preview in this process.")
        if time.monotonic() >= job.expires:
            _pending = None
            raise ValueError("Pattern preview expired.")
        if not send:
            return {"sent": False, "patterns": list(job.patterns), "project_saved": False}
        if not project_confirmed:
            raise ValueError("Confirm the intended project and stopped sequencer before sending.")
        _pending = None
        plan = prepare(job.manifest)
        if plan.manifest_sha256 != job.digest:
            raise ValueError("Transfer manifest changed after preview.")
        with _session(plan) as reader:
            return _execute(reader, plan, job)
