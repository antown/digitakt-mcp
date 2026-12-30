"""Read-only inventory of Mk1 sample numbers and +Drive directory entries."""

import re
import struct
from functools import lru_cache

from .drive_listing import decode_directory, decode_path, encode_path
from .drive_target import destination_path
from .ram_map import match_ram, wav_stem
from .sample_map import DEVICE_SAMPLE_HEADER, MAX_SAMPLES
from .storage_wire import Reader

_RAM = struct.Struct(">IIHB")
_TRACK = struct.Struct(">IIH")
_TRACK_COUNT = 8
_RAM_END = 4 + MAX_SAMPLES * _RAM.size


def firmware(reader: Reader) -> str:
    version = re.fullmatch(rb"[0-9A-Za-z]{4}\x00([0-9]+\.[0-9]+[A-Za-z0-9.-]*)\x00", reader.version())
    if not version:
        raise ValueError("Unexpected Mk1 firmware reply.")
    return version[1].decode("ascii")


def _lookup(reader: Reader, sample_hash: int, size: int) -> str | None:
    """The device can choose one of several files with this hash and size."""
    reply = reader.sample_path(sample_hash, size)
    if reply[:1] == b"\x00":
        return None
    if reply[:9] != b"\x01" + struct.pack(">II", size, sample_hash):
        raise ValueError("Unexpected sample path status, size or hash.")
    path = decode_path(reply[9:])
    if path == "/":
        raise ValueError("Expected a sample path.")
    return path


def directory_path(path: str) -> str:
    path = decode_path(encode_path(path))
    if path.count("/") > 32:
        raise ValueError("Directory path is too deep.")
    return path


def drive(reader: Reader, path: str, resolve_names: bool = False) -> list[dict]:
    """Require evidence for each directory, even if its own listing is empty."""
    path = directory_path(path)
    entries = decode_directory(reader.directory(encode_path("/")))
    current = ""
    if path != "/":
        for part in path[1:].split("/"):
            current += "/" + part
            if not any(row["name"] == part and row["kind"] == "directory" for row in entries):
                raise ValueError(f"Directory not found on +Drive: {current}")
            entries = decode_directory(reader.directory(encode_path(current)))
    if resolve_names:
        files = [row for row in entries if row["kind"] == "file"]
        if len(files) > MAX_SAMPLES:
            raise ValueError("Resolve at most 127 files per listing.")
        lookup = lru_cache(maxsize=MAX_SAMPLES)(_lookup)
        for row in files:
            row["resolved_path"] = lookup(reader, row["hash"], row["size"])
    return entries


def _decode_ram(data: bytes):
    if (
        len(data) != _RAM_END + 4 + _TRACK_COUNT * _TRACK.size
        or struct.unpack_from(">I", data)[0] != MAX_SAMPLES
        or struct.unpack_from(">I", data, _RAM_END)[0] != _TRACK_COUNT
    ):
        raise ValueError("Expected 127 VIEW RAM records and 8 track records.")
    occupied, free = [], []
    keys = {0: (0, 0)}  # OFF has no record on the wire.
    for i, (h, size, number, used) in enumerate(_RAM.iter_unpack(data[4:_RAM_END]), 1):
        if number != i or used not in (0, 1) or (not size and (h or used)):
            raise ValueError(f"Ambiguous VIEW RAM record at {i:03}.")
        keys[i] = (h, size)
        if size:
            occupied.append({"number": number, "hash": h, "size": size, "used": bool(used)})
        else:
            free.append(i)

    tracks = {}
    for i, (h, size, number) in enumerate(_TRACK.iter_unpack(data[_RAM_END + 4 :]), 1):
        if keys.get(number) != (h, size):
            raise ValueError(f"T{i} and VIEW RAM disagree.")
        tracks[f"T{i}"] = {"number": number, "loaded": bool(size)}
    return occupied, free, tracks


def assignment(reader: Reader, snapshot: bytes, number: int) -> dict:
    occupied, _, _ = _decode_ram(snapshot)
    for row in occupied:
        if row["number"] == number:
            row["path"] = _lookup(reader, row["hash"], row["size"])
            if row["path"] is not None:
                return row
    raise ValueError("No resolved sample at this VIEW RAM number.")


def read_ram(reader: Reader) -> dict:
    data = reader.ram()
    occupied, free, tracks = _decode_ram(data)

    lookup = lru_cache(maxsize=MAX_SAMPLES)(_lookup)
    unresolved, rows = [], []
    for row in occupied:
        path = row["path"] = lookup(reader, row["hash"], row["size"])
        if path is None:
            unresolved.append(row["number"])
        else:
            rows.append({"number": row["number"], "file": path.rsplit("/", 1)[1]})
    if reader.ram() != data:
        raise ValueError("VIEW RAM or track assignments changed during the query.")
    return {
        "capacity": MAX_SAMPLES,
        "occupied": occupied,
        "free_numbers": free,
        "tracks": tracks,
        "unresolved": unresolved,
        "view_ram": None if unresolved else rows,
        "content_verified": False,
    }


def destination_listing(reader: Reader, destination: str) -> tuple[list[dict], tuple[str, ...], bool]:
    """Traverse each parent exactly. Report missing folders in creation order; reject aliases and locks."""
    parts = destination_path(destination)[1:].split("/")
    entries = decode_directory(reader.directory(encode_path("/")))
    for i, part in enumerate(parts):
        match = next((e for e in entries if wav_stem(e["name"]).casefold() == part.casefold()), None)
        if match is None:
            missing = tuple("/" + "/".join(parts[:j]) for j in range(i + 1, len(parts) + 1))
            return [], missing, False
        if match["name"] != part or match["kind"] != "directory" or match["protected"]:
            return [], (), True
        path = "/" + "/".join(parts[: i + 1])
        entries = decode_directory(reader.directory(encode_path(path)))
    return entries, (), False


def _match_incoming(samples, entries, inventory):
    """Match exact planned filenames in the selected folder to RAM by device metadata, even for an alias."""
    catalog = {wav_stem(e["name"]): e for e in entries if e["kind"] == "file"}
    by_id = {(row["hash"], row["size"]): row["number"] for row in inventory["occupied"]}
    if inventory["unresolved"] or len(samples) != len(inventory["occupied"]) or len(by_id) != len(samples):
        return None
    result = {}
    for sample in samples:
        entry = catalog.get(wav_stem(sample["file"]))
        if entry is None or entry["size"] != DEVICE_SAMPLE_HEADER + 2 * sample["frames"]:
            return None
        number = by_id.get((entry["hash"], entry["size"]))
        if number is None or number in result.values():
            return None
        result[sample["number"]] = number
    return result


def compare_plan(reader: Reader, plan, inventory: dict, destination: str | None = None) -> dict:
    """Describe name matches and conflicts. Never authorize a write based on names or empty RAM."""
    samples = plan.samples
    names = {wav_stem(s["file"]): s["number"] for s in samples}
    found = set()
    other = []
    for item in inventory["occupied"]:
        if item["path"] is None:
            continue
        planned = names.get(wav_stem(item["path"].rsplit("/", 1)[1]))
        if planned is not None:
            found.add(planned)
        else:
            other.append(item["number"])
    mapping = None
    if inventory["view_ram"] is not None and len(found) == len(samples) == len(inventory["occupied"]):
        mapping = match_ram(samples, inventory["view_ram"])

    conflicts = metadata = disagreement = None
    state = "not_checked"
    if destination is not None:
        destination = destination_path(destination)
        entries, missing, conflict = destination_listing(reader, destination)
        state = "conflict" if conflict else "absent" if missing else "directory"
        if state == "directory":
            metadata = _match_incoming(samples, entries, inventory)
            present = {wav_stem(e["name"]).casefold() for e in entries}
            conflicts = [s["number"] for s in samples if wav_stem(s["file"]).casefold() in present]
            if mapping is not None:
                if metadata is not None:
                    disagreement = mapping != metadata
                else:
                    ids = {row["number"]: (row["hash"], row["size"]) for row in inventory["occupied"]}
                    for entry in entries:
                        n = names.get(wav_stem(entry["name"]))
                        if n is not None and ids[mapping[n]] != (entry["hash"], entry["size"]):
                            disagreement = True
                            break
    return {
        "manifest_sha256": plan.manifest_sha256,
        "sample_count": len(samples),
        "not_matched_by_name": [s["number"] for s in samples if s["number"] not in found],
        "other_numbers": other,
        "mapping_by_name": mapping,
        "mapping_by_hash_size": metadata,
        "mapping_disagreement": disagreement,
        "destination": destination,
        "destination_status": state,
        "destination_conflicts": conflicts,
        "incoming": state,
        "incoming_conflicts": conflicts,
        "content_verified": False,
    }
