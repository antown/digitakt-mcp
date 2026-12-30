"""Pure Mk1 sample encoding. No port access or arbitrary path destinations."""

import re
import struct
from array import array

from .drive_listing import decode_path, encode_path
from .drive_target import destination_path
from .sample_map import DEVICE_SAMPLE_HEADER, MAX_SAMPLES, RAM_BYTES, RATE
from .storage_wire import BLOCK


def sample_path(filename: str, destination: str | None = None) -> str:
    folder = destination_path(destination)
    if not isinstance(filename, str):
        raise TypeError("Expected a numbered WAV.")
    match = re.fullmatch(r"([0-9]{3}) ([^/\\:]+)\.(?i:wav)", filename)
    if not match or not 1 <= int(match[1]) <= MAX_SAMPLES or match[2] != match[2].strip():
        raise ValueError("Expected a plain numbered WAV from 001 through 127.")
    if filename[:-4].casefold().endswith(".wav"):
        raise ValueError("Ambiguous double WAV suffix.")
    return decode_path(encode_path(folder + "/" + filename[:-4]))


def load_args(path: str, number: int, destination: str | None = None) -> bytes:
    folder = destination_path(destination)
    if type(number) is not int or not 1 <= number <= MAX_SAMPLES:
        raise ValueError("Expected a VIEW RAM number from 001 through 127.")
    if not isinstance(path, str) or not path.startswith(f"{folder}/{number:03} "):
        raise ValueError("Sample path and VIEW RAM destination disagree.")
    if path != sample_path(path.removeprefix(folder + "/") + ".wav", folder):
        raise ValueError("Expected canonical sample destination.")
    # FF means RAM only. Do not select or reassign a track.
    return b"\x00" + encode_path(path) + struct.pack(">BHB", 0xFF, number, 1)


def sample_data(pcm: bytes | memoryview) -> bytes:
    if not isinstance(pcm, (bytes, memoryview)):
        raise TypeError("Expected PCM bytes.")
    pcm = memoryview(pcm)
    if not pcm.c_contiguous:
        raise ValueError("Expected contiguous PCM samples.")
    pcm = pcm.cast("B")
    if not 0 < len(pcm) <= RAM_BYTES or len(pcm) % 2:
        raise ValueError("Expected complete PCM16 frames within Mk1 RAM capacity.")
    header = struct.pack(">BBHIIIIB", 0, 0, 0, len(pcm), RATE, 0, len(pcm) // 2 - 1, 0x7F)
    words = array("h")
    words.frombytes(pcm)
    words.byteswap()
    return header.ljust(DEVICE_SAMPLE_HEADER, b"\x00") + words.tobytes()


def write_blocks(handle: int, data: bytes):
    if type(handle) is not int or not 0 <= handle < 2**32:
        raise ValueError("Invalid sample writer handle.")
    if (
        not isinstance(data, bytes)
        or not DEVICE_SAMPLE_HEADER < len(data) <= RAM_BYTES + DEVICE_SAMPLE_HEADER
        or len(data) % 2
    ):
        raise ValueError("Expected a complete Mk1 sample.")
    for offset in range(0, len(data), BLOCK):
        chunk = data[offset : offset + BLOCK]
        yield struct.pack(">III", handle, len(chunk), offset) + chunk
