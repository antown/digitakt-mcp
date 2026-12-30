"""Build a verified, in-memory Mk1 transfer plan. No MIDI, subprocesses or file writes."""

import csv
import hashlib
import io
import re
import struct
from dataclasses import dataclass
from pathlib import Path

from . import pattern_builder as pb
from .fx import inspect_sends
from .patterns import decode_pattern, index_of
from .projects import SIZE, local_file
from .ram_map import match_ram, remap_decoded
from .sample_map import check_samples
from .set_songs import check_songs

INDEX = ["Song", "BANK", "PTN", "NAME", "LEN", "BPM", "Lock lanes", "File", "SHA256"]


def _read(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file() or path.parent.is_symlink():
        raise ValueError(f"{path.name}: expected a regular local file.")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path.name}: file exceeds {limit} bytes.")
    return data


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest(data: bytes) -> dict[str, str]:
    # Never open paths supplied by the checksum file. Match generated paths only.
    digests = {}
    for line in data.decode("utf-8-sig").splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
        if not match:
            raise ValueError("Malformed Transfer.sha256 record.")
        key = match[2]
        if key in digests or "\\" in key or any(x in ("", ".", "..") for x in key.split("/")):
            raise ValueError("Duplicate or invalid path in Transfer.sha256.")
        digests[key] = match[1].lower()
    return digests


def _pattern_info(packet: bytes, row: dict, mapping: dict[int, int]) -> tuple[dict, bytes]:
    address = row["PTN"]
    raw, summary, offsets = decode_pattern(packet)
    if summary["pattern"] != address or raw[pb.PATTERN_KIT_INDEX[9]] != index_of(address):
        raise ValueError(f"{address}: PatternKit address mismatch.")
    if not summary["name"] or summary["name"] != row["NAME"]:
        raise ValueError(f"{address}: pattern name mismatch.")

    locks_start = pb.PATTERN_PLOCKS_INDEX[9]
    name_at = locks_start + pb.NUM_PLOCKS * 130
    rate, length = struct.unpack_from(">HH", raw, name_at + 18)
    lanes = sum(raw[i] != 255 for i in range(locks_start, name_at, 130))
    if not 1 <= length <= 64 or not 20 * 120 <= rate <= 300 * 120:
        raise ValueError(f"{address}: invalid pattern length or tempo.")
    if row["LEN"] != str(length) or float(row["BPM"]) != rate / 120 or row["Lock lanes"] != str(lanes):
        raise ValueError(f"{address}: LEN, BPM or lock count differs from Index.csv.")
    for track, data in summary["tracks"].items():
        if any(step > length for step in data["steps"]):
            raise ValueError(f"{address} {track}: trig beyond pattern length.")
    missing = set(offsets.values()) - {0} - mapping.keys()
    if missing:
        raise ValueError(f"{address}: missing VIEW RAM numbers {sorted(missing)}.")
    target = remap_decoded(packet, raw, offsets, mapping)
    sends = inspect_sends(raw, summary)["tracks"]
    hits = {}
    for label, params in sends.items():
        track = summary["tracks"][label]
        for step in track["steps"]:
            number = track["sample_locks"].get(str(step), track["sample"])
            levels = tuple(params[key]["locks"].get(str(step), params[key]["value"]) for key in ("delay", "reverb"))
            hits[label, step] = (number, int(number != track["sample"]), *levels)
    info = {
        "hits": hits,
        "length": length,
        "bpm": rate / 120,
        "song": int(row["Song"]),
        "locks": lanes,
        "fx_locks": {fx: sum(len(v[fx]["locks"]) for v in sends.values()) for fx in ("delay", "reverb")},
        "sample_locks": sum(len(t.get("sample_locks", {})) for t in summary["tracks"].values()),
        "samples": set(offsets.values()) - {0},
    }
    return info, target


def _check_hits(tables: list[bytes], patterns: dict, samples: list[dict]) -> int:
    """Cross-check authored sample selection and send levels before any RAM permutation."""
    names = {s["file"][:-4]: s["number"] for s in samples}
    remaining = {(ptn, *key): hit for ptn, p in patterns.items() for key, hit in p["hits"].items()}
    total = len(remaining)
    required = {"PTN", "Track", "STEP", "VIEW RAM", "Sample Lock", "DEL", "REV"}
    for data in tables:
        rows = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        header = rows.fieldnames or []
        if not required.issubset(header) or len(set(header)) != len(header):
            raise ValueError("Invalid AudioSteps.csv header.")
        for row in rows:
            if None in row or None in row.values():
                raise ValueError("Malformed AudioSteps.csv row.")
            key = row["PTN"], row["Track"], int(row["STEP"])
            values = names.get(row["VIEW RAM"]), int(row["Sample Lock"]), int(row["DEL"]), int(row["REV"])
            if remaining.pop(key, None) != values:
                raise ValueError(f"{key}: AudioSteps.csv and PatternKit disagree on trig, SAMP, DEL or REV.")
    if remaining:
        raise ValueError(f"{next(iter(remaining))}: missing from AudioSteps.csv.")
    return total


@dataclass
class TransferPlan:
    """Verified destinations. The map can be a prediction, never evidence of hardware state."""

    manifest_sha256: str
    audio_dir: Path
    samples: list[dict]
    mapping: dict[int, int]
    mapped_by_name: bool
    patterns: dict[str, dict]
    packets: dict[str, bytes]
    songs: list[dict]
    changed: list[str]
    verified_hits: int | None

    def report(self) -> dict:
        used = set().union(*(info["samples"] for info in self.patterns.values()))
        return {
            "mode": "offline",
            "sent": False,
            "device_verified": False,
            "manifest_sha256": self.manifest_sha256,
            "view_ram": "supplied_names_only" if self.mapped_by_name else "planned_only",
            "samples": len(self.samples),
            "pcm_bytes": sum(item["frames"] * 2 for item in self.samples),
            "unused_samples": sorted(self.mapping.keys() - used),
            "sample_plan": [{"file": s["file"], "number": self.mapping[s["number"]]} for s in self.samples],
            "patterns": len(self.packets),
            "order": list(self.packets),
            "sample_locks": sum(p["sample_locks"] for p in self.patterns.values()),
            "fx_send_locks": {fx: sum(p["fx_locks"][fx] for p in self.patterns.values()) for fx in ("delay", "reverb")},
            "shared_fx_verified": False,
            "audio_steps_checked": self.verified_hits,
            "remapped_patterns": self.changed,
            "songs": [{k: song[k] for k in ("file", "rows", "steps")} for song in self.songs],
            "song_rows": sum(song["rows"] for song in self.songs),
            "steps": sum(song["steps"] for song in self.songs),
        }

    def compare_export(self, path: str) -> dict:
        """Check exact packets from an independent pattern dump, never infer missing ones."""
        data = _read(local_file(path, ".syx"), 128 * SIZE)
        if not data or len(data) % SIZE:
            raise ValueError("Expected 1–128 complete Mk1 PatternKit packets.")
        results = {}
        for start in range(0, len(data), SIZE):
            packet = data[start : start + SIZE]
            _, summary, _ = decode_pattern(packet)
            address = summary["pattern"]
            if address in results:
                raise ValueError(f"{address}: duplicate readback packet.")
            results[address] = packet == self.packets.get(address)
        return {
            "matching": [addr for addr in self.packets if results.get(addr)],
            "different": [addr for addr in self.packets if results.get(addr) is False],
            "missing": [addr for addr in self.packets if addr not in results],
            "unexpected": sorted(results.keys() - self.packets.keys()),
            "all_packets_equal": self.packets.keys() == results.keys() and all(results.values()),
        }


def prepare(manifest: str, view_ram: list[dict] | None = None) -> TransferPlan:
    """Validate all WAV, PatternKit and Act inputs against one local manifest."""
    source = local_file(manifest, ".sha256")
    if source.name != "Transfer.sha256":
        raise ValueError("Expected Transfer.sha256.")
    root, folder = source.parent, source.parent / "Digitakt"
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Expected local Digitakt folder.")
    original = _read(source, 2**20)
    expected = _manifest(original)
    checked = set()

    def verify(path: Path, digest: str):
        key = path.relative_to(root).as_posix()
        if expected.get(key) != digest:
            raise ValueError(f"{key}: missing or mismatched Transfer.sha256 entry.")
        checked.add(key)

    def table(path: Path) -> bytes:
        data = _read(path, 256 * 1024)
        verify(path, _digest(data))
        return data

    ram_csv = folder / "ViewRAM.csv"
    table(ram_csv)
    samples = check_samples(ram_csv, root / "Mastered")
    table(ram_csv)
    for item in samples:
        verify(root / "Mastered" / item["file"], item["sha256"])
    mapping = match_ram(samples, view_ram) if view_ram is not None else {s["number"]: s["number"] for s in samples}
    rows = csv.DictReader(io.StringIO(table(folder / "Index.csv").decode("utf-8-sig"), newline=""), strict=True)
    if rows.fieldnames != INDEX:
        raise ValueError("Unexpected Index.csv header.")
    patterns, packets, changed = {}, {}, []
    last = -1
    for row in rows:
        if None in row or None in row.values():
            raise ValueError("Malformed Index.csv row.")
        address = row["PTN"]
        idx = index_of(address)
        relative = f"Bank {address[0]}/{address}.syx"
        if idx <= last or row["BANK"] != address[0] or row["File"] != relative:
            raise ValueError(f"{address}: duplicate, unordered or misaddressed Index.csv entry.")
        last = idx
        path = folder / relative
        packet = _read(path, SIZE)
        digest = _digest(packet)
        verify(path, digest)
        if digest != row["SHA256"].lower():
            raise ValueError(f"{address}: SHA256 differs from Index.csv.")
        patterns[address], packets[address] = _pattern_info(packet, row, mapping)
        if packets[address] != packet:
            changed.append(address)
    if not patterns:
        raise ValueError("Empty Index.csv.")
    act_paths = sorted(folder.glob("Act *.csv"))
    if not 1 <= len(act_paths) <= 16:
        raise ValueError("Expected 1–16 Act tables.")
    acts = {path: table(path) for path in act_paths}
    songs = check_songs(folder, patterns, verified=acts)
    for song in songs:
        table(folder / song["file"])
    associated = {
        k
        for k in expected
        if k.startswith("Mastered/")
        and k.lower().endswith(".wav")
        or k.startswith("Digitakt/")
        and k.lower().endswith(".syx")
        or k.startswith("Digitakt/Act ")
        and k.endswith(".csv")
    }
    if associated - checked:
        raise ValueError(f"Unaccounted-for transfer files: {sorted(associated - checked)[:5]}.")
    # Optional reference tables live one directory per track, never outside the set.
    references = [Path(k) for k in expected if k.endswith("/Full/AudioSteps.csv")]
    verified_hits = None
    if references:
        if len(references) != len({p["song"] for p in patterns.values()}):
            raise ValueError("Expected one AudioSteps.csv per song in Index.csv.")
        for ref in references:
            if len(ref.parts) != 3 or ":" in str(ref) or (root / ref.parts[0]).is_symlink():
                raise ValueError("Invalid AudioSteps.csv location.")
        verified_hits = _check_hits([table(root / ref) for ref in references], patterns, samples)
    if original != _read(source, 2**20):
        raise ValueError("Transfer.sha256 changed during validation. Wait for the export to finish.")
    return TransferPlan(
        _digest(original),
        root / "Mastered",
        samples,
        mapping,
        view_ram is not None,
        patterns,
        packets,
        songs,
        changed,
        verified_hits,
    )
