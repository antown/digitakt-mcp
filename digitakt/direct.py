"""Rehearse the direct USB route, or compare the saved state without mutating it."""

import time

from . import pattern_builder as pb
from . import pattern_upload as patterns
from . import sample_batch as batch
from . import sample_readback, sample_upload
from .drive_target import TARGET, destination_path
from .pattern_fx import patch_shared
from .patterns import index_of
from .transfer import prepare
from .virtual_storage import VirtualDigitakt


class _MemoryBank(batch._DryWriter):
    def __init__(self, peer, addresses):
        super().__init__(peer)
        self.identify()
        self.bank = {}
        for address in addresses:
            raw = pb._get_v9_blank_template()
            raw[pb.PATTERN_KIT_INDEX[9]] = index_of(address)
            self.bank[address] = pb.wrap_sysex(raw, index_of(address))

    def idle(self):
        pass

    def read(self, address):
        return self.bank[address]

    def write(self, address, packet):
        self.bank[address] = packet


def _batches(packets):
    """First the pilot alone, then contiguous runs within a single bank."""
    groups = []
    for address in packets:
        if len(groups) < 2 or groups[-1][-1][0] != address[0] or index_of(groups[-1][-1]) + 1 != index_of(address):
            groups.append([])
        groups[-1].append(address)
    return groups


def _compare(reader, plan):
    device = patterns._identity(reader)
    snapshot = reader.ram()
    occupied = patterns._assignments(snapshot)
    planned = {sample["number"] for sample in plan.samples}
    actual = {item[0] for item in occupied}
    bad = []
    for n, digest, _ in occupied:
        if n in planned:
            check = sample_readback.verify(reader, None, n, sample_readback.local_pcm(plan, n))
            if not check["content_verified"] or digest != check["device_hash"]:
                bad.append(n)
    different = [address for address, packet in plan.packets.items() if reader.read(address) != packet]
    if reader.ram() != snapshot or patterns._identity(reader) != device:
        raise ValueError("Device or VIEW RAM changed during comparison.")
    return {
        "matching_samples": len(actual & planned) - len(bad),
        "different_samples": bad,
        "missing_samples": sorted(planned - actual),
        "unexpected_samples": sorted(actual - planned),
        "matching_patterns": len(plan.packets) - len(different),
        "different_patterns": different,
        "samples_and_patterns_equal": not bad and not different and actual == planned,
    }


def _simulate(manifest, plan, groups, destination):
    peer = VirtualDigitakt()
    reader = _MemoryBank(peer, plan.packets)
    items = batch._items(manifest, plan, destination)
    # Force a restart after one committed file. Derive progress afresh from the peer.
    first = batch._plan(reader, plan, items, False, 1)
    batch._execute(reader, plan, items, first)
    resume = batch._plan(reader, plan, items, True, 127)
    if resume.blockers or resume.skip != (1,):
        raise ValueError("Unexpected virtual sample checkpoint.")
    if resume.todo:
        batch._execute(reader, plan, items, resume)
    original = reader.bank.copy()
    backed_up = {}

    def backup(packets):
        if packets.keys() & backed_up.keys():
            raise ValueError("Unexpected second backup of an address.")
        backed_up.update(packets)
        return "memory", b"".join(packets.values())

    for addresses in groups:
        pilot, targets, _ = patterns._targets(plan, addresses, None)
        state = patterns._capture(reader, plan, targets, pilot, addresses)
        if all(state[2][a] == targets[a] for a in addresses):
            continue
        job = patterns._Preview(
            manifest,
            plan.manifest_sha256,
            pilot,
            tuple(addresses),
            targets,
            state,
            "simulation",
            time.monotonic() + 3600,
        )
        patterns._execute(reader, plan, job, backup_fn=backup)
    compared = _compare(reader, plan)
    if not compared["samples_and_patterns_equal"] or (reader.bank | backed_up) != original:
        raise ValueError("Virtual final comparison or backup check failed.")
    return {
        **compared,
        "blocks": peer.counts[0x42],
        "file_writes": peer.counts[0x40],
        "ram_assignments": peer.counts[0x19],
        "resumed_after": 1,
        "verified_backups": len(backed_up),
    }


def _guide(plan, act):
    if type(act) is not int or not 1 <= act <= len(plan.songs):
        raise ValueError("Expected an Act number in this set.")
    table = plan.songs[act - 1]
    result = []
    for row in table["details"]:
        result.append(
            {
                "row": row["row"],
                "bank": row["pattern"][0],
                "pattern": row["pattern"],
                "length": row["steps"],
                "bpm": row["bpm"],
                "repeat": 1,
                "muted_trigs": row["muted_trigs"],
                **({"if_copied_from": row["if_copied_from"]} if "if_copied_from" in row else {}),
            }
        )
    if [r["pattern"] for r in result] != table["patterns"]:
        raise ValueError("Act changed while preparing the manual guide.")
    return {
        "act": act,
        "file": table["file"],
        "rows": result,
        "end": "STOP",
        "row_tempo": True,
        "note": "Final muted TRIGs, not toggles. Compare each row on the instrument. No SONG EDIT writes.",
    }


def check(manifest, *, request=False, simulate=False, shared_fx=None, act=None, destination=None):
    if type(simulate) is not bool or type(request) is not bool or (request and simulate):
        raise ValueError("Choose only simulation or a read-only device check.")
    if destination is not None:
        destination = destination_path(destination)
    plan = prepare(manifest)
    if shared_fx is not None:
        if not shared_fx or shared_fx.keys() - plan.packets.keys():
            raise ValueError("Expected FX edits for patterns in this transfer.")
        for address, values in shared_fx.items():
            plan.packets[address], _ = patch_shared(plan.packets[address], values)
    groups = _batches(plan.packets)
    report = {
        "mode": "device_read" if request else "simulation" if simulate else "offline",
        "sent": False,
        "requested": request,
        "manifest_sha256": plan.manifest_sha256,
        "sample_count": len(plan.samples),
        "pattern_count": len(plan.packets),
        "pattern_batches": groups,
        "act_rows": [song["rows"] for song in plan.songs],
        "song_mode": "saved_project_copy",
        "song_preview_tool": "preview_song_upload",
        "song_mode_verified": False,
        "playback_verified": False,
        "project_identity_verified": False,
        "project_saved": False,
    }
    if act is not None:
        report["song_edit"] = _guide(plan, act)
    if simulate:
        report["simulation_destination"] = destination or TARGET or "/Simulation"
        report.update(_simulate(manifest, plan, groups, report["simulation_destination"]))
    elif request:
        with sample_upload._gate, patterns._session(plan) as reader:
            report.update(_compare(reader, plan))
    if prepare(manifest).manifest_sha256 != plan.manifest_sha256:
        raise ValueError("Source set changed during comparison.")
    return report
