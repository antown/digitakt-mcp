"""Bounded local reads. No paths are accessible unless the client sets a root."""

import os
from pathlib import Path

from .patterns import summarize

SIZE = 31613


def local_file(relative: str, suffix: str) -> Path:
    base = os.environ.get("DIGITAKT_ROOT")
    if not base or not Path(base).is_absolute():
        raise ValueError("Set DIGITAKT_ROOT to an absolute directory for file tools.")
    root = Path(base).resolve(strict=True)
    file = (root / relative).resolve(strict=True)
    if not file.is_relative_to(root) or file.suffix.lower() != suffix or not file.is_file():
        raise ValueError(f"Expected {suffix} under DIGITAKT_ROOT.")
    return file


def pattern_packets(relative: str) -> list[bytes]:
    file = local_file(relative, ".syx")
    with file.open("rb") as stream:
        data = stream.read(128 * SIZE + 1)
    if not data or len(data) % SIZE:
        raise ValueError("Expected 1–128 complete Mk1 PatternKit packets.")
    items = [data[pos : pos + SIZE] for pos in range(0, len(data), SIZE)]
    if len({packet[9] for packet in items}) != len(items):
        raise ValueError("Duplicate pattern address in SysEx file.")
    return items


def stored_patterns(relative: str) -> list[dict]:
    return [summarize(packet) for packet in pattern_packets(relative)]
