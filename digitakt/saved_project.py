"""Read a named Mk1 +Drive project in memory. Never select, save or load a project.

The result is the compressed Transfer payload. The caller must validate its
envelope and checksum before decoding it. It excludes WAVs and unsaved edits.
Wire reference: github.com/dagargo/elektroid/blob/3.4/src/connectors/elektron.c
"""

import struct
from dataclasses import dataclass

from . import inventory, storage_wire

_LIST = b"/projects\0" + struct.pack(">IIB", 0, 0, 1)
_OPTIONS = struct.pack(">IB", storage_wire.BLOCK, 1)
_ENTRY = struct.Struct(">BBIIHBB")
_CHUNK = struct.Struct(">BIIIBII")
_LIMIT = 4 * 1024**2  # allocation bound, not the compressed file length
_NAME = 32


class ProjectReader(storage_wire.Reader):
    guard_traffic = True


def open_reader(*, timeout=60):
    return storage_wire._session(ProjectReader, timeout)


def _key(name: str) -> str:
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= _NAME
        or not name.strip()
        or not name.isprintable()
        or name in (".", "..")
        or "/" in name
        or "\\" in name
    ):
        raise ValueError("Expected one exact saved project name.")
    try:
        name.encode("cp1252")
    except UnicodeEncodeError:
        raise ValueError("Expected a cp1252 project name.") from None
    return name.casefold()


def _identity(reader: ProjectReader) -> bytes:
    if not getattr(reader, "guard_traffic", False):
        raise ValueError("Expected a guarded project reader.")
    device = reader.device_id()
    if len(device) != 4 or device in (bytes(4), b"\xff" * 4) or inventory.firmware(reader) != "1.51A":
        raise ValueError("Expected a uniquely identified Digitakt Mk1 on OS 1.51A.")
    return device


@dataclass(frozen=True)
class Entry:
    label: str
    valid: bool
    size: int
    record: bytes


class DensePrefix(dict):
    """Mk1 lists 1..N and reports N+1. Missing entries are not proof of vacancy."""


def _catalog(reader: ProjectReader, *, complete=False) -> dict[int, Entry]:
    """Parse an unpaged result. Never expose the other projects through the MCP server."""
    data = reader._ask(0x53, _LIST)
    pos = 13
    if data[:1] != b"\x01" or not pos <= len(data) <= pos + 128 * (_NAME + 1 + _ENTRY.size):
        raise ValueError("Invalid saved project listing.")
    entries = {}
    while pos < len(data):
        start = pos
        end = data.find(b"\0", start, start + _NAME + 1)
        if end < 0 or end + 1 + _ENTRY.size > len(data):
            raise ValueError("Truncated saved project record.")
        sub, kind, number, size, _, valid, metadata = _ENTRY.unpack_from(data, end + 1)
        pos = end + 1 + _ENTRY.size
        if (
            sub != 0
            or kind != 2
            or not 1 <= number <= 128
            or number in entries
            or valid not in (0, 1)
            or metadata not in (0, 1)
        ):
            raise ValueError("Unexpected saved project record.")
        try:
            label = data[start:end].decode("cp1252")
        except UnicodeDecodeError:
            raise ValueError("Invalid saved project name encoding.") from None
        entries[number] = Entry(label, bool(valid), size, data[start:pos])
    # LIST returns first, next, declared count. Refuse even a record-aligned truncation for writes.
    first, following, declared = struct.unpack_from(">III", data, 1)
    if (
        complete and first == 0 and 0 < declared == len(entries) < 128
        and following == declared + 1 and set(entries) == set(range(1, following))
        and all(item.valid for item in entries.values())
    ):
        return DensePrefix(entries)
    if complete and (declared != len(entries) or first not in (0, 1) or (len(entries) < 128 and following != 129)):
        raise ValueError("Incomplete saved project listing. Cannot verify a free destination.")
    return entries


def _select(entries: dict[int, Entry], key: str, number: int | None = None) -> tuple[int, bytes]:
    if number is not None and (type(number) is not int or not 1 <= number <= 128):
        raise ValueError("Expected project number 1–128.")
    matches = [
        (n, item)
        for n, item in entries.items()
        if (number is None or n == number) and item.valid and item.label.casefold() == key
    ]
    if not matches:
        raise ValueError("Saved project not found.")
    if len(matches) != 1 or not 0 < matches[0][1].size <= _LIMIT:
        raise ValueError("Ambiguous or invalid saved project. Check its number and name.")
    n, item = matches[0]
    return n, item.record


def _lookup(reader: ProjectReader, key: str, number: int | None = None) -> tuple[int, bytes]:
    return _select(_catalog(reader), key, number)


def resolve(reader: ProjectReader, name: str) -> int:
    """Resolve one exact case-insensitive name, without opening any project."""
    key = _key(name)
    _identity(reader)
    return _lookup(reader, key)[0]


def _download(reader: ProjectReader, number: int) -> bytes:
    path = f"/projects/{number}".encode("ascii") + b"\0"
    opened = reader._ask(0x54, path + _OPTIONS)
    if opened[:1] != b"\x01" or len(opened) < 5:
        raise ValueError("Cannot open saved project for reading.")
    job = opened[1:5]
    payload = bytearray()
    try:
        if opened[5:] != _OPTIONS:
            raise ValueError("Unexpected saved project compression or block size.")
        for seq in range(520):
            reply = reader._ask(0x55, job + struct.pack(">I", seq))
            if len(reply) < _CHUNK.size or reply[0] != 1:
                raise ValueError("Invalid saved project read response.")
            _, handle, index, _, last, _, length = _CHUNK.unpack_from(reply)
            if len(reply) != _CHUNK.size + length or length > storage_wire.BLOCK:
                raise ValueError("Invalid saved project block length.")
            # Reply zero may be empty with uninitialized fields. No other empty reply is valid.
            if not seq and not length:
                continue
            if handle != int.from_bytes(job, "big") or index != seq or last not in (0, 1):
                raise ValueError("Saved project block sequence or job mismatch.")
            if not length or len(payload) + length > _LIMIT:
                raise ValueError("Empty or oversized saved project transfer.")
            payload.extend(reply[_CHUNK.size :])
            if last:
                break
        else:
            raise ValueError("Saved project block limit exceeded.")
    finally:
        closed = reader._ask(0x56, job)
    if closed != b"\x01" + job + struct.pack(">I", len(payload)):
        raise ValueError("Saved project close or total length mismatch.")
    return bytes(payload)


def read_saved(reader: ProjectReader, name: str, *, number: int | None = None) -> bytes:
    """Check device, firmware, VIEW RAM and the selected entry across the read."""
    key = _key(name)
    device = _identity(reader)
    snapshot = reader.ram()
    inventory._decode_ram(snapshot)
    entry = _lookup(reader, key, number)
    payload = _download(reader, entry[0])
    if _identity(reader) != device or reader.ram() != snapshot or _lookup(reader, key, number) != entry:
        raise ValueError("Device, VIEW RAM or saved project entry changed during the read.")
    return payload
