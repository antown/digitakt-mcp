"""Validate a complete set's single-play SONG MODE tables without MIDI access."""

import csv
import io
from pathlib import Path

from .songs import plan_mutes

_MAX_BYTES = 256 * 1024
_EXTRA_FIELDS = {"TRACK NO", "TRACK ROW", "BANK", "PLAY ONCE", "MUTED TRIG"}


def _tables(folder: Path) -> list[Path]:
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Expected a local song directory, not a symlink.")
    names = {path.name for path in folder.glob("Act *.csv")}
    if not 1 <= len(names) <= 16:
        raise ValueError("Expected 1–16 Act tables for one project.")
    ordered = [f"Act {number}.csv" for number in range(1, len(names) + 1)]
    if set(ordered) != names:
        raise ValueError("Expected consecutive table names starting at Act 1.csv.")
    return [folder / name for name in ordered]


def _rows(path: Path, raw: bytes | None = None):
    if raw is None:
        if path.is_symlink() or not path.is_file():
            raise ValueError("Expected a regular CSV file, not a symlink.")
        with path.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("Song CSV exceeds 256 KiB.")
    text = raw.decode("utf-8-sig")
    # Share the SONG EDIT parser's PTN, ROW, LEN, BPM, ROW MUTE and 99-row checks.
    plan = plan_mutes(text)["rows"]
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    header = [field.strip().upper() for field in next(reader)]
    missing = _EXTRA_FIELDS.difference(header)
    if missing:
        raise ValueError(f"Missing columns: {', '.join(sorted(missing))}.")
    for row, fields in zip(plan, (line for line in reader if line), strict=True):
        data = dict(zip(header, (value.strip() for value in fields), strict=True))
        where = f"Row {row['row']}"
        if data["BANK"].upper() != row["pattern"][0]:
            raise ValueError(f"{where} BANK disagrees with PTN.")
        if data["PLAY ONCE"] != "1":
            raise ValueError(f"{where} PLAY ONCE must be 1 in an expanded song table.")
        if data["MUTED TRIG"].split() != [str(n) for n in row["muted_trigs"]]:
            raise ValueError(f"{where} MUTED TRIG must list the ROW MUTE buttons in ascending order.")
        yield row, data


def check_songs(folder: Path, patterns: dict[str, dict], *, verified: dict[Path, bytes] | None = None) -> list[dict]:
    """Cross-check ordered Act tables against the entire indexed pattern set."""
    result = []
    seen = set()
    song = song_row = 0
    try:
        tables = _tables(folder)
    except OSError as exc:
        raise ValueError("Cannot list song tables.") from exc
    if verified is not None and set(tables) != verified.keys():
        raise ValueError("Act files changed during validation.")
    for path in tables:
        addresses = []
        details = []
        steps = 0
        try:
            for row, data in _rows(path, verified[path] if verified is not None else None):
                address = row["pattern"]
                pattern = patterns.get(address)
                where = f"Row {row['row']} ({address})"
                if pattern is None:
                    raise ValueError(f"{where} references an unknown pattern.")
                if not isinstance(pattern, dict) or not {"song", "length", "bpm"} <= pattern.keys():
                    raise ValueError(f"{where} has incomplete pattern metadata.")
                if pattern["song"] == song + 1:
                    song += 1
                    song_row = 0
                song_row += 1
                if not song or pattern["song"] != song or data["TRACK NO"] not in (str(song), f"{song:02}"):
                    raise ValueError(f"{where} TRACK NO disagrees with the pattern index or set order.")
                if data["TRACK ROW"] not in (str(song_row), f"{song_row:02}"):
                    raise ValueError(f"{where} expected TRACK ROW {song_row}.")
                if row["steps"] != pattern["length"] or row["bpm"] != pattern["bpm"]:
                    raise ValueError(f"{where} LEN or BPM disagrees with the indexed pattern.")
                addresses.append(address)
                details.append(row)
                steps += row["steps"]
        except (csv.Error, OSError, ValueError) as exc:
            raise ValueError(f"{path.name}: {exc}") from exc
        seen.update(addresses)
        result.append({"file": path.name, "rows": len(addresses), "steps": steps, "patterns": addresses})
        if verified is not None:
            result[-1]["details"] = details
    missing = sorted(patterns.keys() - seen)
    if missing:
        raise ValueError(f"Patterns missing from song tables: {', '.join(missing)}.")
    return result
