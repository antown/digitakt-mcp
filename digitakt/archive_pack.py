"""Rebuild a validated Mk1 Transfer export entirely in memory. No file or MIDI access."""

import hashlib
import io
import shutil
import struct
import zipfile
import zlib
from collections.abc import Callable
from copy import copy

from . import project_archive as container
from . import project_encode, project_payload

Editor = Callable[[bytes, dict, dict[str, bytes]], tuple[bytes, dict]]


def _encode(raw: bytes) -> bytes:
    # 0088 and 0089 share the block stream and trailer. Its CRC excludes the
    # header. Never put the address-bearing USB header in a Transfer archive.
    header = project_payload._HEADER
    encoded = project_encode.encode_saved(raw, 1)
    return header + encoded[len(header) :]


def _rebuild(original: zipfile.ZipFile, name: str, payload: bytes) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", allowZip64=False) as target:
        target.comment = original.comment
        for info in original.infolist():
            # ZipFile mutates ZipInfo on write. Preserve the source catalog for verification.
            clone = copy(info)
            with target.open(clone, "w") as out:
                if info.filename == name:
                    out.write(payload)
                else:
                    with original.open(info) as member:
                        shutil.copyfileobj(member, out)
            clone.external_attr = info.external_attr  # ZipFile supplies a default for zero.
    return output.getvalue()


def _verify_members(original: zipfile.ZipFile, rebuilt: zipfile.ZipFile, name: str, payload: bytes) -> None:
    if original.comment != rebuilt.comment or original.namelist() != rebuilt.namelist():
        raise ValueError("Rebuilt project ZIP catalog differs.")
    fields = ("date_time", "compress_type", "comment", "extra", "create_system", "internal_attr", "external_attr")
    for before, after in zip(original.infolist(), rebuilt.infolist(), strict=True):
        if any(getattr(before, field) != getattr(after, field) for field in fields):
            raise ValueError("Rebuilt project member metadata differs.")
        if after.filename == name:
            if rebuilt.read(after) != payload:
                raise ValueError("Rebuilt project Payload differs.")
            continue
        with original.open(before) as a, rebuilt.open(after) as b:
            while True:
                block = a.read(65536)
                if b.read(65536) != block:
                    raise ValueError("Rebuilt project changed an unrelated member.")
                if not block:
                    break


def pack_archive(source: bytes, *, edit: Editor | None = None) -> tuple[bytes, dict]:
    """Repack one Transfer 1.0 / Mk1 OS 1.51 build 0088 export.

    The optional trusted editor validates its allowed edits and returns an expanded
    image plus JSON details. It receives the validated image, source audit and WAVs
    keyed by archive path. No new sample hashes or VIEW RAM numbers are inferred.
    """
    if not isinstance(source, bytes) or (edit is not None and not callable(edit)):
        raise ValueError("Expected project bytes and an optional editor.")
    try:
        stream = io.BytesIO(source)
        count = container._check_directory(stream, len(source))
        with zipfile.ZipFile(stream) as original:
            audit = container._audit(original, count, len(source), decode_project=True)
            name = audit["payload_name"]
            payload = original.read(name)
            raw = project_payload.decode_blocks_checked(payload)
            image, edits = raw, {}
            if edit is not None:
                wavs = {s["filename"]: original.read(s["filename"]) for s in audit["samples"]}
                image, edits = edit(raw, audit, wavs)
                del wavs
                if not isinstance(image, bytes) or not isinstance(edits, dict):
                    raise ValueError("Expected expanded project bytes and an edit report.")
            if image != raw:
                payload = _encode(image)
            data = _rebuild(original, name, payload)
            result_stream = io.BytesIO(data)
            count = container._check_directory(result_stream, len(data))
            with zipfile.ZipFile(result_stream) as rebuilt:
                report = container._audit(rebuilt, count, len(data), decode_project=True)
                _verify_members(original, rebuilt, name, payload)
                if project_payload.decode_blocks_checked(rebuilt.read(name)) != image:
                    raise ValueError("Rebuilt project differs from the intended expanded image.")
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        NotImplementedError,
        RecursionError,
        EOFError,
        zlib.error,
        struct.error,
    ) as exc:
        raise ValueError(f"Invalid Transfer archive: {exc}") from exc
    report.update(
        edits=edits,
        source_sha256=hashlib.sha256(source).hexdigest(),
        archive_sha256=hashlib.sha256(data).hexdigest(),
        payload_changed=image != raw,
        archive_contents_verified=True,
        expanded_bytes_verified=True,
    )
    return data, report
