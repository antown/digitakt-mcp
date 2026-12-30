"""One PatternKit at a time, using caller-provided operations. No hardware adapter."""

from . import pattern_builder as pb
from .patterns import decode_pattern, index_of


def _validated(frames: dict[str, bytes], label: str) -> dict[str, bytes]:
    if not isinstance(frames, dict) or not 1 <= len(frames) <= 128:
        raise ValueError(f"{label}: expected 1–128 addressed PatternKits.")
    snapshot = frames.copy()
    for address, packet in snapshot.items():
        try:
            index = index_of(address)
            raw, _, _ = decode_pattern(packet)
            if packet[9] != index or raw[pb.PATTERN_KIT_INDEX[9]] != index:
                raise ValueError("PatternKit address mismatch")
        except ValueError as exc:
            raise ValueError(f"{address}: invalid {label}: {exc}") from exc
    return snapshot


def _run(packets, baseline, read, write, backup):
    confirmed = skipped = backups = 0
    for address, target in packets.items():
        stage = "read"
        try:
            current = read(address)
            if type(current) is not bytes:
                raise ValueError("expected packet bytes")
            if current == target:
                skipped += 1
                continue
            if current != baseline[address]:
                raise ValueError("destination differs from approved baseline")
            stage = "backup"
            saved = backup(address, current)
            if type(saved) is not bytes or saved != current:
                raise ValueError("backup verification failed")
            backups += 1
            stage = "recheck"
            latest = read(address)
            if type(latest) is not bytes or latest != current:
                raise ValueError("destination changed during backup")
            stage = "write"
            if write(address, target) is False:
                raise ValueError("write rejected")
            stage = "readback"
            result = read(address)
            if type(result) is not bytes or result != target:
                raise ValueError("packet differs from target")
            confirmed += 1
        except Exception as exc:
            raise ValueError(f"{address}: {stage} failed: {str(exc) or type(exc).__name__}") from exc
    return {"confirmed": confirmed, "skipped": skipped, "backups": backups}


def transfer_patterns(packets: dict[str, bytes], baseline: dict[str, bytes], *, read, write, backup) -> dict:
    """Validate all packets before callbacks. Stop on first failure, never retry a write.

    read(address) returns bytes. backup(address, original) must preserve the original
    and return the bytes read back from that copy. write(address, target) must raise
    or return False on failure. The caller owns the independently approved baseline.
    """
    targets = _validated(packets, "target")
    if not isinstance(baseline, dict) or targets.keys() != baseline.keys():
        other = baseline.keys() if isinstance(baseline, dict) else set()
        raise ValueError(f"Baseline address mismatch: {sorted(map(str, targets.keys() ^ other))}")
    originals = _validated(baseline, "baseline")
    return _run(targets, originals, read, write, backup)


def simulate_patterns(packets: dict[str, bytes]) -> dict:
    """Exercise the same queue against freshly generated blank Mk1 v9 memory only."""
    targets = _validated(packets, "target")
    blank = pb._get_v9_blank_template()
    originals = {}
    for address in targets:
        index = index_of(address)
        blank[pb.PATTERN_KIT_INDEX[9]] = index
        originals[address] = pb.wrap_sysex(blank, index)
    memory = originals.copy()
    saved = {}
    counts = _run(targets, originals, memory.__getitem__, memory.__setitem__, saved.setdefault)
    return {"mode": "simulation", "sent": False, "device_verified": False, **counts}
