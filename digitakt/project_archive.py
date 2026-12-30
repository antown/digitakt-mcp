"""Read-only, bounded audit of Digitakt Mk1 Transfer project containers.

Manifest conventions: https://github.com/dagargo/elektroid/blob/3.4/src/connectors/elektron_pkg.c
This module deliberately does not interpret the binary Payload or open MIDI.
"""

import json
import os
import re
import stat
import struct
import unicodedata
import zipfile
import zlib
from pathlib import Path

# Local audit limits, not firmware specifications.
_MIB = 1024**2
_ARCHIVE = 128 * _MIB
_MEMBERS = 512
_WAV = 65 * _MIB
_PAYLOAD = 32 * _MIB
_END = struct.Struct("<4s4H2IH")


def _check_directory(stream, length: int) -> int:
    """Bound the central directory before ZipFile constructs an object for every entry."""
    if not _END.size <= length <= _ARCHIVE:
        raise ValueError("Invalid archive size.")
    stream.seek(max(0, length - 65535 - _END.size))
    tail = stream.read(65535 + _END.size)
    position = tail.rfind(b"PK\x05\x06")
    if position < 0 or position + _END.size > len(tail):
        raise ValueError("Missing ZIP end record.")
    _, disk, start, entries, count, size, offset, comment = _END.unpack_from(tail, position)
    end = length - _END.size - comment
    if (
        disk
        or start
        or entries != count
        or not 1 <= count <= _MEMBERS
        or size > _MIB
        or offset + size != end
        or len(tail) - position != _END.size + comment
    ):
        raise ValueError("Expected one bounded, non-ZIP64 project archive.")
    return count


def _path(name: str) -> str:
    if not isinstance(name, str) or not name or len(name) > 1024 or any(c in name for c in "\\:"):
        raise ValueError("Invalid project member name.")
    parts = name.split("/")
    if len(parts) > 32 or any(
        not p or len(p) > 255 or p != p.strip() or p.endswith(".") or not p.isprintable() for p in parts
    ):
        raise ValueError("Unsafe path in project archive.")
    return unicodedata.normalize("NFC", name).casefold()


def _catalog(archive: zipfile.ZipFile, count: int) -> dict[str, zipfile.ZipInfo]:
    members = archive.infolist()
    if len(members) != count or sum(i.file_size for i in members) > _ARCHIVE:
        raise ValueError("Unexpected ZIP entry count or expanded size.")
    files = {}
    seen = set()
    parents = set()
    for info in members:
        directory = info.is_dir()
        name = info.filename.removesuffix("/")
        key = _path(name)
        if key in seen or info.orig_filename != info.filename:
            raise ValueError("Duplicate or ambiguous archive path.")
        seen.add(key)
        parents.update(key[:i] for i, c in enumerate(key) if c == "/")
        kind = stat.S_IFMT(info.external_attr >> 16)
        if kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG) or info.flag_bits & 1:
            raise ValueError("Unsupported link, special or encrypted ZIP entry.")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or info.file_size > _WAV:
            raise ValueError("Unsupported ZIP compression or member size.")
        if directory:
            if info.file_size or info.CRC:
                raise ValueError("Directory contains unexpected data.")
        else:
            files[name] = info
    if parents.intersection(_path(name) for name in files):
        raise ValueError("Archive uses a file as a directory.")
    return files


def _read(archive, info, *, keep=False):
    """Read to EOF to trigger ZipFile CRC validation, including for unexpected files."""
    data = bytearray() if keep else None
    size = 0
    with archive.open(info) as member:
        while chunk := member.read(65536):
            size += len(chunk)
            if data is not None:
                data.extend(chunk)
    if size != info.file_size:
        raise ValueError("Truncated project member.")
    return data


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key in manifest.json.")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("Non-finite JSON value in manifest.json.")


def _manifest(archive, files):
    info = files.get("manifest.json")
    if not info or not 0 < info.file_size <= _MIB:
        raise ValueError("Expected a nonempty manifest.json up to 1 MiB.")
    manifest = json.loads(
        _read(archive, info, keep=True).decode("utf-8-sig"),
        object_pairs_hook=_unique_pairs,
        parse_constant=_invalid_constant,
    )
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError("Expected a manifest object.")
    # Transfer identifiers are separate from the USB storage protocol's device ID.
    if manifest.get("FileType") != "Project" or manifest.get("ProductType") != ["14"]:
        raise ValueError("Expected a Digitakt Mk1 Transfer project (ProductType 14).")
    for field in ("FirmwareVersion", "FormatVersion"):
        value = manifest.get(field)
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._ -]{1,64}", value) or not value.strip():
            raise ValueError(f"Invalid {field}.")
    payload = manifest.get("Payload")
    key = _path(payload)
    if "/" in payload or key in ("manifest.json", "samples") or payload not in files:
        raise ValueError("Expected a distinct root-level Payload file.")
    if not 0 < files[payload].file_size <= _PAYLOAD:
        raise ValueError("Empty or oversized project Payload.")
    return manifest


def _wav(data, name):
    """Walk RIFF chunks. Never infer WAV file length from the Elektron FileSize."""
    if (
        len(data) < 12
        or data[:4] != b"RIFF"
        or data[8:12] != b"WAVE"
        or int.from_bytes(data[4:8], "little") + 8 != len(data)
    ):
        raise ValueError(f"Invalid WAV header: {name}")
    pos = 12
    fmt = audio = None
    for _ in range(1024):
        if pos == len(data):
            break
        if pos + 8 > len(data):
            raise ValueError(f"Truncated WAV chunk: {name}")
        chunk, size = struct.unpack_from("<4sI", data, pos)
        pos += 8
        if pos + size > len(data):
            raise ValueError(f"Truncated WAV: {name}")
        if chunk == b"fmt ":
            if fmt is not None or size < 16:
                raise ValueError(f"Invalid WAV format chunk: {name}")
            fmt = struct.unpack_from("<HHIIHH", data, pos)
        elif chunk == b"data":
            if not fmt or audio is not None or not size:
                raise ValueError(f"Invalid WAV data chunk: {name}")
            audio = size
        pos += size + (size & 1)
    if pos != len(data) or not fmt or not audio:
        raise ValueError(f"Incomplete or excessive WAV chunks: {name}")
    codec, channels, rate, speed, align, bits = fmt
    if not channels or not rate or not align:
        raise ValueError(f"Invalid WAV parameters: {name}")
    frames = None
    if codec == 1:
        if not bits or (bits + 7) // 8 * channels != align or speed != rate * align or audio % align:
            raise ValueError(f"Inconsistent PCM data: {name}")
        frames = audio // align
    return {
        "wav_bytes": len(data),
        "format_code": codec,
        "channels": channels,
        "rate": rate,
        "bits_per_sample": bits,
        "frames": frames,
    }


def _audit(archive, count, length, *, decode_project):
    files = _catalog(archive, count)
    manifest = _manifest(archive, files)
    if decode_project and (manifest["FormatVersion"], manifest["FirmwareVersion"]) != ("1.0", "1.51"):
        raise ValueError("Project decoding requires Transfer FormatVersion 1.0 and FirmwareVersion 1.51.")
    payload = manifest["Payload"]
    expected = {"manifest.json", payload}
    rows = manifest.get("Samples", [])
    if not isinstance(rows, list) or len(rows) > 127:
        raise ValueError("Expected at most 127 manifest samples.")
    warnings = []
    samples = []
    if manifest["FormatVersion"] != "1.0":
        warnings.append("Unknown Transfer format version. Only the container structure was checked.")
    if not rows:
        warnings.append("No samples declared. This does not establish that the project uses no samples.")
    for row in rows:
        if not isinstance(row, dict) or not row:
            raise ValueError("Invalid manifest sample.")
        name = row.get("FileName")
        _path(name)
        if (
            not name.startswith("Samples/")
            or not name.lower().endswith(".wav")
            or name.lower().endswith("/.wav")
            or name not in files
            or name in expected
        ):
            raise ValueError(f"Expected a unique, present Samples/...wav file: {name}")
        expected.add(name)
        size, digest = row.get("FileSize"), row.get("Hash")
        if type(size) is not int or not 0 < size < 2**32:
            raise ValueError(f"Invalid FileSize: {name}")
        if type(digest) not in (int, str) or not re.fullmatch("[0-9]{1,10}", str(digest)) or int(digest) >= 2**32:
            raise ValueError(f"Invalid device Hash: {name}")
        wav = _wav(_read(archive, files[name], keep=True), name)
        if (wav["format_code"], wav["channels"], wav["rate"], wav["bits_per_sample"]) != (1, 1, 48000, 16):
            warnings.append(f"Not standard mono PCM16 at 48 kHz: {name}")
        samples.append({"filename": name, "size": size, "hash": digest, **wav})
    extras = sorted(files.keys() - expected)
    if any(_path(name).startswith("samples/") for name in extras):
        raise ValueError("Unlisted file under Samples/.")
    if extras:
        warnings.append("Additional archive files were checked only for ZIP integrity.")
    for name in extras:
        _read(archive, files[name])
    payload_data = _read(archive, files[payload], keep=decode_project)
    report = {
        "firmware": manifest["FirmwareVersion"],
        "format_version": manifest["FormatVersion"],
        "product_type": manifest["ProductType"],
        "file_type": manifest["FileType"],
        "payload_name": payload,
        "payload_size": files[payload].file_size,
        "archive_bytes": length,
        "uncompressed_bytes": sum(i.file_size for i in files.values()),
        "file_count": len(files),
        "sample_count": len(samples),
        "samples": samples,
        "crc_verified": True,
        "payload_verified": False,
        "compatibility_verified": False,
        "extra_files": extras,
        "warnings": warnings,
        "unknown": [
            "Payload contents, SONG MODE, VIEW RAM assignments, device compatibility and restoration.",
            "FileSize and Hash are manifest metadata. Neither is used to verify WAV content or ZIP CRC.",
        ],
    }
    if decode_project:
        from .project_payload import inspect_payload

        report["project"] = inspect_payload(bytes(payload_data), samples)
        report["unknown"][0] = "SONG MODE, actual device state, compatibility and restoration."
    return report


def audit_archive(path: Path, *, decode_project: bool = False) -> dict:
    """Audit one local .dtprj without extracting it or following a file symlink."""
    if type(decode_project) is not bool:
        raise ValueError("decode_project must be a boolean.")
    path = Path(path)
    info = path.lstat()
    if path.suffix.casefold() != ".dtprj" or not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected a regular .dtprj file.")
    try:
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError("Project changed before opening.")
            count = _check_directory(stream, info.st_size)
            with zipfile.ZipFile(stream) as archive:
                report = _audit(archive, count, info.st_size, decode_project=decode_project)
            final = os.fstat(stream.fileno())
            if (info.st_mtime_ns, info.st_size) != (final.st_mtime_ns, final.st_size):
                raise ValueError("Project changed during audit.")
            return report
    except (zipfile.BadZipFile, NotImplementedError, RecursionError, EOFError, zlib.error, struct.error) as exc:
        raise ValueError(f"Invalid project ZIP or manifest: {exc}") from exc
