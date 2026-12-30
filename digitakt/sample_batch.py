"""Verified, ordered WAV uploads. Resume derives from the instrument, not a local success log."""

import secrets
import time
from dataclasses import dataclass

from . import inventory, storage_wire
from . import sample_upload as single
from .drive_target import destination_path
from .ram_map import wav_stem
from .sample_map import DEVICE_SAMPLE_HEADER
from .sample_readback import local_pcm, verify
from .storage_wire import BLOCK
from .transfer import prepare
from .upload_codec import load_args
from .virtual_storage import VirtualDigitakt


@dataclass(frozen=True)
class Queue:
    state: single.State
    skip: tuple[int, ...]
    reuse: tuple[int, ...]
    todo: tuple[int, ...]
    blockers: tuple[str, ...]
    drive_only: bool


@dataclass(frozen=True)
class Preview:
    manifest: str
    digest: str
    queue: Queue
    resume: bool
    limit: int
    expires: float
    token: str


_pending: Preview | None = None


def _items(manifest, plan, destination=None):
    destination = destination_path(destination)
    result = []
    for row in plan.samples:
        item = single.Source(manifest, row["number"], row["file"], row["sha256"], plan.manifest_sha256, destination)
        load_args(item.path, item.number, destination)
        result.append(item)
    return result


def _check_existing(reader, item, plan, entry, assigned):
    """Prove the audio, including a possible second file returned by a device lookup."""
    pcm = local_pcm(plan, item.number)
    if entry[1] != "file" or entry[4] or entry[3] != len(pcm) + DEVICE_SAMPLE_HEADER:
        return False
    if assigned and (assigned["hash"], assigned["size"]) != entry[2:4]:
        return False
    actual = verify(reader, item.path, None, pcm)
    if not actual["content_verified"] or actual["device_hash"] != entry[2]:
        return False
    if assigned:
        linked = verify(reader, None, item.number, pcm)
        if not linked["content_verified"] or linked["device_hash"] != entry[2]:
            return False
    return True


def _plan(reader, plan, items, resume, limit, drive_only=False):
    state = single.capture(reader, items[0].destination)
    blocked = list(state.blockers)
    rows, _, _ = inventory._decode_ram(state.snapshot)
    # In drive-only mode even occupied RAM must stay exactly as observed.
    occupied = {} if drive_only else {r["number"]: r for r in rows}
    if occupied and not resume:
        blocked.append("view_ram_not_empty")
    if len(occupied) > len(items) or list(occupied) != list(range(1, len(occupied) + 1)):
        blocked.append("unexpected_ram_numbers")
    files = {wav_stem(row[0]).casefold(): row for row in state.listing}
    ram_bytes = drive_bytes = 0
    skip, reuse, todo = [], [], []
    if not blocked:
        for item, sample in zip(items, plan.samples, strict=True):
            n = item.number
            size = sample["frames"] * 2
            filename = item.path.rsplit("/", 1)[1]
            entry = files.get(filename.casefold())
            if entry is not None:
                if not resume or entry[0] != filename:
                    blocked.append(f"file_exists:{n:03}")
                    continue
                if not _check_existing(reader, item, plan, entry, occupied.get(n)):
                    blocked.append(f"content_mismatch:{n:03}")
                    continue
                if drive_only or n in occupied:
                    skip.append(n)
                    continue
                reuse.append(n)
            elif n in occupied:
                blocked.append(f"missing_destination_file:{n:03}")
                continue
            else:
                drive_bytes += size + DEVICE_SAMPLE_HEADER
            ram_bytes += size
            todo.append(n)
    if drive_bytes > state.drive_free:
        blocked.append("insufficient_drive_space")
    if not drive_only and ram_bytes > state.ram_free:
        blocked.append("insufficient_ram")
    if not blocked and single.capture(reader, items[0].destination) != state:
        raise ValueError("Storage changed while preparing the queue.")
    return Queue(
        state, tuple(skip), tuple(reuse), tuple(todo[:limit]) if not blocked else (), tuple(blocked), drive_only
    )


def _report(queue):
    return {
        "drive_only": queue.drive_only,
        "firmware": queue.state.version,
        "project_verified": False,
        "blockers": list(queue.blockers),
        "skipped": list(queue.skip),
        "assign_existing": [n for n in queue.todo if n in queue.reuse],
        "upload": [n for n in queue.todo if n not in queue.reuse],
        "destination": queue.state.destination,
        "create_folders": list(queue.state.missing) if queue.todo else [],
        "complete": not queue.blockers and not queue.todo,
    }


def _execute(writer, plan, items, queue):
    state = queue.state
    if queue.blockers or not queue.todo:
        raise ValueError("No eligible batch.")
    confirmed = []
    for n in queue.todo:
        item = items[n - 1]
        try:
            pcm = local_pcm(plan, n)
            reuse = n in queue.reuse
            if (not queue.drive_only and len(pcm) > state.ram_free) or (
                not reuse and len(pcm) + DEVICE_SAMPLE_HEADER > state.drive_free
            ):
                raise ValueError("Insufficient space for the next sample.")
            result, after = single.store_one(writer, item, pcm, state, reuse=reuse, drive_only=queue.drive_only)
            current = single.capture(writer, item.destination)
            entry = (
                item.path.rsplit("/", 1)[1],
                "file",
                result["file_check" if queue.drive_only else "assignment"]["device_hash"],
                len(pcm) + DEVICE_SAMPLE_HEADER,
                False,
            )
            expected = state.listing if reuse else tuple(sorted((*state.listing, entry)))
            if (
                current.blockers
                or current.snapshot != after
                or current.device != state.device
                or current.version != state.version
                or current.missing
                or current.listing != expected
            ):
                raise ValueError(f"Unexpected change to the device, RAM or {item.destination}.")
            state = current
            confirmed.append(n)
        except Exception as exc:
            raise ValueError(
                f"Stopped at {n:03} ({item.name}), confirmed count {len(queue.skip) + len(confirmed):03}. "
                f"No automatic retry. Inspect RAM and {item.destination} before a resume preview. {exc}"
            ) from exc
    return {
        "drive_only": queue.drive_only,
        "destination": queue.state.destination,
        "created_folders": list(queue.state.missing),
        "confirmed": confirmed,
        "skipped": list(queue.skip),
        "reused": [n for n in confirmed if n in queue.reuse],
        "complete": len(queue.skip) + len(confirmed) == len(items),
        "remaining": len(items) - len(queue.skip) - len(confirmed),
        "project_saved": False,
    }


class _DryWriter(single._Writer):
    def _settle(self):
        pass  # The in-memory peer updates RAM synchronously.


def _timeout(plan):
    return 120 + 5 * len(plan.samples) + 0.6 * sum(s["frames"] * 2 // BLOCK + 1 for s in plan.samples)


def preview(
    manifest: str, *, request=False, simulate=False, resume=False, limit=127, drive_only=False, destination=None
):
    global _pending
    if not all(type(flag) is bool for flag in (request, simulate, resume, drive_only)):
        raise ValueError("Expected boolean batch flags.")
    if request and simulate:
        raise ValueError("Choose simulation or hardware preflight.")
    if type(limit) is not int or not 1 <= limit <= 127:
        raise ValueError("Expected 1–127 batch steps.")
    if resume and not request:
        raise ValueError("A resume preview needs a fresh read of the actual device.")
    plan = prepare(manifest)
    items = _items(manifest, plan, destination)
    result = {
        "drive_only": drive_only,
        "requested": request,
        "sent": False,
        "sample_count": len(items),
        "destination": items[0].destination,
        "manifest_sha256": plan.manifest_sha256,
        "sample_plan": [{"number": item.number, "path": item.path} for item in items],
        "pcm_bytes": sum(s["frames"] * 2 for s in plan.samples),
        "limit": limit,
    }
    if simulate:
        device = VirtualDigitakt()
        writer = _DryWriter(device)
        writer.identify()
        queue = _plan(writer, plan, items, False, limit, drive_only)
        outcome = _execute(writer, plan, items, queue)
        result.update(
            outcome,
            mode="simulation",
            device_verified=False,
            blocks=device.counts[0x42],
            file_writes=device.counts[0x40],
            ram_assignments=device.counts[0x19],
        )
    elif request:
        with single._gate:
            _pending = None
            with storage_wire.open_reader(timeout=_timeout(plan)) as reader:
                queue = _plan(reader, plan, items, resume, limit, drive_only)
            result.update(_report(queue), mode="preflight", resume=resume)
            if queue.todo and not queue.blockers:
                token = secrets.token_urlsafe(24)
                _pending = Preview(
                    manifest, plan.manifest_sha256, queue, resume, limit, time.monotonic() + single.TTL, token
                )
                result.update(confirmation_id=token, expires_in_seconds=single.TTL)
    else:
        result.update(mode="offline")
    return result


def upload(confirmation_id: str, *, project_confirmed=False, send=False, drive_only=False):
    global _pending
    with single._gate:
        pending = _pending
        if not pending or pending.token != confirmation_id:
            raise ValueError("No matching live batch preview in this process.")
        if time.monotonic() >= pending.expires:
            _pending = None
            raise ValueError("Batch preview expired.")
        if send is not True:
            return {**_report(pending.queue), "sent": False}
        if drive_only is not pending.queue.drive_only:
            raise ValueError("drive_only must match the reviewed destination.")
        if project_confirmed is not True:
            raise ValueError("Confirm the destination and stopped sequencer before sending.")
        _pending = None
        plan = prepare(pending.manifest)
        if plan.manifest_sha256 != pending.digest:
            raise ValueError("Manifest changed after preview.")
        items = _items(pending.manifest, plan, pending.queue.state.destination)
        with single.writer_session(_timeout(plan)) as writer:
            deadline = time.monotonic() + _timeout(plan)
            queue = _plan(writer, plan, items, pending.resume, pending.limit, drive_only)
            if queue != pending.queue:
                raise ValueError("Storage or assignments changed since preview. No writes sent.")
            if time.monotonic() >= deadline:
                raise ValueError("Batch recheck exceeded its time limit before the first write.")
            outcome = _execute(writer, plan, items, queue)
        return {**outcome, "sent": True, "manifest_sha256": pending.digest, "mode": "device"}
