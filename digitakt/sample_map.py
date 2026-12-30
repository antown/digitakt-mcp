"""Verify a numbered, contiguous Mk1 VIEW RAM upload plan against local WAV files."""

import csv
import hashlib
import io
import math
import os
import re
import stat
import struct
from pathlib import Path

RATE = 48_000
RAM_BYTES = 64 * 1024**2
MAX_SAMPLES = 127
DEVICE_SAMPLE_HEADER = 64
HEADER = ["VIEW RAM", "File", "Frames", "Duration s", "SHA256"]
PCM_FORMAT = struct.pack("<HHIIHH", 1, 1, RATE, RATE * 2, 2, 16)


def _read(path: Path, limit: int) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ValueError(f"{path.name}: expected a regular file up to {limit} bytes, without symlinks.")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError(f"{path.name}: file changed before opening.")
        data = stream.read(limit + 1)
    if len(data) != info.st_size:
        raise ValueError(f"{path.name}: file size changed during verification.")
    return data


def pcm_payload(data: bytes, frames: int, name: str) -> memoryview:
    # Check every chunk boundary, including the actual payload. A WAV header alone
    # can report the expected frame count even if the last samples are missing.
    if (
        len(data) < 12
        or data[:4] != b"RIFF"
        or data[8:12] != b"WAVE"
        or int.from_bytes(data[4:8], "little") + 8 != len(data)
    ):
        raise ValueError(f"{name}: invalid or truncated RIFF/WAVE file.")
    pos = 12
    found_format = False
    payload = None
    while pos + 8 <= len(data):
        kind, size = struct.unpack_from("<4sI", data, pos)
        pos += 8
        if kind == b"fmt ":
            if found_format or size < 16 or data[pos : pos + 16] != PCM_FORMAT:
                raise ValueError(f"{name}: expected one 48 kHz mono PCM16 format chunk.")
            found_format = True
        elif kind == b"data":
            if not found_format or payload is not None or size != 2 * frames:
                raise ValueError(f"{name}: expected one PCM data chunk of {frames} frames.")
            payload = memoryview(data)[pos : pos + size]
        pos += size + (size & 1)
    if pos != len(data) or payload is None:
        raise ValueError(f"{name}: missing or truncated WAV chunk.")
    return payload


def verified_wav(audio_dir: Path, sample: dict) -> bytes:
    """Recheck the upload source against the plan, even if the set is being rebuilt."""
    name = sample["file"]
    if Path(name).name != name or audio_dir.is_symlink():
        raise ValueError("Invalid sample source path.")
    wav = _read(audio_dir / name, sample["frames"] * 2 + 1024**2)
    if hashlib.sha256(wav).hexdigest() != sample["sha256"].lower():
        raise ValueError(f"{name}: SHA256 does not match VIEW RAM.")
    pcm_payload(wav, sample["frames"], name)
    return wav


def check_samples(csv_path: Path, audio_dir: Path) -> list[dict]:
    """Validate an empty-project sample plan. Does not read the device's actual VIEW RAM."""
    try:
        for folder in (csv_path.parent, audio_dir):
            if not folder.is_dir() or any(p.is_symlink() for p in (folder, *folder.parents)):
                raise ValueError(f"{folder.name}: expected a local directory without symlinks.")
        csv_text = _read(csv_path, 128 * 1024).decode("utf-8-sig")
        reader = csv.reader(io.StringIO(csv_text, newline=""), strict=True)
        if next(reader, None) != HEADER:
            raise ValueError(f"Expected CSV header {', '.join(HEADER)}.")
        entries = []
        total = 0
        for number, row in enumerate(reader, 1):
            if number > MAX_SAMPLES:
                raise ValueError(f"Mk1 projects support up to {MAX_SAMPLES} samples.")
            if len(row) != len(HEADER) or row[0] not in (str(number), f"{number:03}"):
                raise ValueError(f"Expected five fields for consecutive VIEW RAM {number:03}.")
            _, name, count, duration, digest = row
            if not re.fullmatch(rf"{number:03} [^/\\:\x00-\x1f]+\.wav", name, re.IGNORECASE):
                raise ValueError(f"VIEW RAM {number:03}: expected a plain filename like '{number:03} Name.wav'.")
            if not re.fullmatch(r"[1-9][0-9]{0,8}", count):
                raise ValueError(f"{name}: expected a positive frame count.")
            frames = int(count)
            total += frames * 2
            if total > RAM_BYTES:
                raise ValueError(f"{name}: total sample PCM exceeds Mk1 RAM ({RAM_BYTES} bytes).")
            # Duration s is rounded to six decimal places by the exporter.
            if not math.isclose(float(duration), frames / RATE, rel_tol=0, abs_tol=0.50001e-6):
                raise ValueError(f"{name}: Duration s does not match Frames at 48 kHz.")
            item = {"number": number, "file": name, "frames": frames, "sha256": digest.lower()}
            verified_wav(audio_dir, item)
            entries.append(item)
        if not entries:
            raise ValueError("Empty VIEW RAM sample list.")
        listed = {item["file"] for item in entries}
        actual = {p.name for p in audio_dir.iterdir() if p.suffix.lower() == ".wav"}
        if actual != listed:
            raise ValueError(f"VIEW RAM and WAV directory disagree on {min(actual ^ listed)}.")
        return entries
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ValueError(f"Cannot verify VIEW RAM files: {exc}") from exc
