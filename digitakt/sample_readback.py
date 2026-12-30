"""Read one unprotected Mk1 +Drive sample. Never persist or play the returned audio."""

import hashlib
import struct
from array import array

from .drive_listing import encode_path
from .inventory import assignment, drive
from .sample_map import DEVICE_SAMPLE_HEADER as HEADER
from .sample_map import RAM_BYTES, RATE, pcm_payload, verified_wav
from .storage_wire import BLOCK, Reader


def read_pcm(reader: Reader, path: str, entry: dict) -> bytes:
    """Return canonical little-endian 16-bit mono audio. Lengths on the wire include the header."""
    total = entry["size"]
    if entry["kind"] != "file" or entry["name"] != path.rsplit("/", 1)[-1] or entry["protected"]:
        raise ValueError("Expected an unprotected +Drive sample.")
    if not HEADER < total <= RAM_BYTES + HEADER or total % 2:
        raise ValueError("Invalid sample size.")
    reply = reader.open_sample(encode_path(path))
    if reply[:1] == b"\x02":
        raise ValueError("Factory samples cannot be verified.")
    if reply[:1] != b"\x01" or len(reply) < 5:
        raise ValueError("Cannot open sample for reading.")
    handle = struct.unpack_from(">I", reply, 1)[0]
    audio = array("h")
    try:
        if reply[5:] != struct.pack(">I", total):
            raise ValueError("Sample size changed after listing.")
        for offset in range(0, total, BLOCK):
            length = min(BLOCK, total - offset)
            block = reader.read_block(handle, length, offset)
            prefix = struct.pack(">BIIII", 1, handle, length, offset, offset + length)
            if len(block) != len(prefix) + length or not block.startswith(prefix):
                raise ValueError(f"Unexpected sample block at byte {offset}.")
            data = block[len(prefix) :]
            if not offset:
                if data[:12] != struct.pack(">BBHII", 0, 0, 0, total - HEADER, RATE):
                    raise ValueError("Expected a complete 48 kHz mono Mk1 sample.")
                data = data[HEADER:]
            audio.frombytes(data)
    finally:
        closed = reader.close_sample(handle)
    if closed != struct.pack(">II", handle, total):
        raise ValueError("Sample read completion was not confirmed.")
    audio.byteswap()
    return audio.tobytes()


def _file(reader: Reader, path: str) -> dict:
    parent, _, name = path.rpartition("/")
    for entry in drive(reader, parent or "/"):
        if entry["name"] == name and entry["kind"] == "file":
            return entry
    raise ValueError("Sample missing from +Drive directory.")


def local_pcm(plan, number: int) -> memoryview:
    if type(number) is not int or not 1 <= number <= len(plan.samples):
        raise ValueError("Sample number is absent from the local plan.")
    sample = plan.samples[number - 1]
    wav = verified_wav(plan.audio_dir, sample)
    return pcm_payload(wav, sample["frames"], sample["file"])


def verify(reader: Reader, path: str | None, ram_number: int | None, expected: memoryview | None) -> dict:
    """Compare actual bytes, independent of file spelling and the device's sample hash."""
    if ram_number is not None:
        before = reader.ram()
        ram = assignment(reader, before, ram_number)
        path = ram["path"]
    if not path:
        raise ValueError("Missing +Drive sample path.")
    entry = _file(reader, path)
    if ram_number is not None and (ram["hash"], ram["size"]) != (entry["hash"], entry["size"]):
        raise ValueError("VIEW RAM and +Drive sample metadata disagree.")
    audio = read_pcm(reader, path, entry)
    if _file(reader, path) != entry:
        raise ValueError("+Drive entry changed during sample read.")
    if ram_number is not None and reader.ram() != before:
        raise ValueError("VIEW RAM changed during sample read.")
    return {
        "path": path,
        "ram_number": ram_number,
        "device_hash": entry["hash"],
        "frames": len(audio) // 2,
        "pcm_sha256": hashlib.sha256(audio).hexdigest(),
        "compared": expected is not None,
        "content_verified": expected is not None and audio == expected,
    }
