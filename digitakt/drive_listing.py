"""Pure codecs for absolute +Drive paths and unpacked Mk1 directory replies."""

import struct
import unicodedata

# Local parsing limits, not claims about the firmware's storage capacity.
MAX_NAME_BYTES = 255
MAX_PATH_BYTES = 1024  # includes the terminating NUL
MAX_PAYLOAD_BYTES = 1024**2
MAX_ENTRIES = 16_384
_HEADER = struct.Struct(">IIBc")
_KINDS = {b"F": "file", b"D": "directory"}


def _name_key(name: str) -> str:
    """Validate one component. Keep the spelling for display, compare sample aliases."""
    # Each decoded cp1252 character occupies exactly one byte on the wire.
    if not 1 <= len(name) <= MAX_NAME_BYTES:
        raise ValueError(f"Expected a +Drive name of 1–{MAX_NAME_BYTES} bytes.")
    if name != name.strip() or any(c in "/\\:" or unicodedata.category(c) in {"Cc", "Cf"} for c in name):
        raise ValueError("Invalid whitespace, separator or control character in +Drive name.")
    key = unicodedata.normalize("NFC", name).casefold().removesuffix(".wav")
    if key in ("", ".", ".."):
        raise ValueError("Empty or relative +Drive name.")
    return key


def _decode(data: bytes) -> str:
    try:
        return data.decode("cp1252")
    except UnicodeDecodeError as exc:
        raise ValueError("Invalid cp1252 bytes in +Drive name.") from exc


def encode_path(path: str) -> bytes:
    """Encode an absolute +Drive path in NFC, without resolving relative components."""
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("Expected an absolute +Drive path starting with '/'.")
    if len(path) > 2 * MAX_PATH_BYTES:
        raise ValueError("Oversized +Drive path.")
    path = unicodedata.normalize("NFC", path)
    if len(path) + 1 > MAX_PATH_BYTES:
        raise ValueError(f"+Drive path exceeds {MAX_PATH_BYTES} bytes including NUL.")
    if path != "/":
        for component in path[1:].split("/"):
            _name_key(component)
    try:
        return path.encode("cp1252") + b"\x00"
    except UnicodeEncodeError as exc:
        raise ValueError("+Drive path cannot be encoded in cp1252.") from exc


def decode_path(data: bytes) -> str:
    """Decode exactly one complete, absolute +Drive path, including its final NUL."""
    if not isinstance(data, bytes) or len(data) > MAX_PATH_BYTES:
        raise ValueError(f"Expected at most {MAX_PATH_BYTES} bytes of +Drive path data.")
    if not data.endswith(b"\x00") or b"\x00" in data[:-1]:
        raise ValueError("Expected exactly one NUL-terminated +Drive path without trailing data.")
    path = _decode(data[:-1])
    if encode_path(path) != data:
        raise ValueError("Noncanonical +Drive path encoding.")
    return path


def decode_directory(payload: bytes) -> list[dict]:
    """Read only the unpacked bytes after opcode 0x90. No status byte or count."""
    if not isinstance(payload, bytes) or len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError(f"Expected at most {MAX_PAYLOAD_BYTES} bytes of +Drive directory data.")
    entries = []
    seen = set()
    pos = 0
    while pos < len(payload):
        if len(entries) >= MAX_ENTRIES:
            raise ValueError(f"+Drive directory exceeds {MAX_ENTRIES} entries.")
        if len(payload) - pos < _HEADER.size:
            raise ValueError(f"Truncated +Drive record header at byte {pos}.")
        file_hash, size, protected, kind = _HEADER.unpack_from(payload, pos)
        if protected not in (0, 1) or kind not in _KINDS:
            raise ValueError(f"Invalid protection flag or entry type at byte {pos}.")
        start = pos + _HEADER.size
        end = payload.find(b"\x00", start, start + MAX_NAME_BYTES + 1)
        if end == -1:
            raise ValueError(f"Unterminated or oversized +Drive name at byte {start}.")
        name = _decode(payload[start:end])
        key = _name_key(name)
        if key in seen:
            raise ValueError(f"Ambiguous duplicate +Drive name at byte {start}: {name!r}.")
        seen.add(key)
        entries.append(
            {"name": name, "kind": _KINDS[kind], "hash": file_hash, "size": size, "protected": bool(protected)}
        )
        pos = end + 1
    return entries
