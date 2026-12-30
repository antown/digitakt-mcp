"""SONG MODE analysis for Mk1 expanded project images. No device I/O.

The caller must validate the archive, OS and payload before passing decoded bytes.
The 0089 reader uses two known rows captured on OS 1.51A. The offline CAL helpers retain their
reference requirement. The saved-project copy path writes only the measured row layout.

Mk1 row fields: https://github.com/miguelRivero/digitakt-project-visualizer/blob/main/dtprj_songs.py
Related layout only: https://github.com/NoiseAndMatter/DNX/blob/main/docs/dn2-song-format.md
"""

import struct
from decimal import Decimal
from pathlib import Path

from .patterns import index_of
from .set_songs import _rows, check_songs
from .songs import TRIGS

_SIZE = 3_615_236
_SONG = 3072
_FIRST = _SIZE - 4 - 16 * _SONG
_ROWS = 20  # version and 16-byte name
_ROW = struct.Struct(">BB3xHHH18x")
_COUNT = _ROWS + 99 * _ROW.size
_END = _COUNT + 2
_TEMPO = _COUNT + 5
_STOP = 0xFE  # Observed with END STOP. Do not infer the meaning of other values.
# ROW MUTE is active high. Bit 0 mutes T1, bit 15 mutes MIDI H. No mutes = 0000.
_BLANK = struct.pack(">I", 1) + bytes(_TEMPO - 4) + struct.pack(">H", 120 * 120) + bytes(_SONG - _TEMPO - 2)


def _records(raw: bytes) -> list[bytes]:
    if not isinstance(raw, bytes) or len(raw) != _SIZE:
        raise ValueError("Expected a complete expanded Mk1 project.")
    if raw[:8] != bytes.fromhex("beefbace0000000e") or raw[-4:] != bytes.fromhex("bacef00c"):
        raise ValueError("Unexpected Mk1 project boundaries or version.")
    # The record preceding SONG 1 has no known purpose. Never write it.
    return [raw[pos : pos + _SONG] for pos in range(_FIRST - _SONG, _SIZE - 4, _SONG)]


def _empty(raw: bytes) -> None:
    if any(record != _BLANK for record in _records(raw)):
        raise ValueError("Expected empty SONG MODE records, including the preceding record.")


def describe_songs(raw: bytes, song: int | None = None) -> dict:
    """List saved row counts. Include details only for the selected song, never the scratch record."""
    if song is not None and (type(song) is not int or not 1 <= song <= 16):
        raise ValueError("Expected a song number from 1 to 16.")
    records = _records(raw)[1:]
    counts = [int.from_bytes(r[_COUNT:_END], "big") for r in records]
    if any(r[:4] != _BLANK[:4] or count > 99 for r, count in zip(records, counts, strict=True)):
        raise ValueError("Unexpected song record version or row count.")
    out = {"row_counts": counts, "total_rows": sum(counts), "song": song}
    if song is None:
        return out
    data = records[song - 1]
    rows = []
    for i in range(counts[song - 1]):
        offset = _ROWS + i * _ROW.size
        pattern, repeat, tempo, mask, length = _ROW.unpack_from(data, offset)
        if pattern >= 128 or repeat >= 32 or not 2 <= length <= 1024:
            raise ValueError(f"Unknown structure in song {song}, row {i + 1}.")
        bank = chr(65 + pattern // 16)
        muted = [n for n in TRIGS.values() if mask & (1 << (n - 1))]
        rows.append({
            "row": i + 1,
            "bank": bank,
            "pattern": f"{bank}{1 + pattern % 16:02}",
            "repeat": repeat + 1,
            "length": length,
            "stored_bpm": tempo / 120 if 2400 <= tempo <= 36000 else None,
            "tempo_ticks": tempo,
            "track_mask": f"{mask:04x}",
            "muted_trigs": muted,
            "muted_tracks": [track if n <= 8 else f"MIDI {track}" for track, n in TRIGS.items() if n in muted],
            "label_code": data[offset + 2],
        })
    end = data[_END] if rows else None
    out.update(rows=rows, end_byte=end, end="STOP" if end == _STOP else None)
    return out


def compare_guide(saved: dict, guide: dict) -> dict:
    """Compare only observable stored fields. Labels, global tempo, swing and playback are excluded."""
    expected, actual = guide["rows"], saved["rows"]
    differences = []
    for wanted, got in zip(expected, actual, strict=False):
        diff = {}
        for field in ("pattern", "repeat", "length", "bpm", "muted_trigs"):
            observed = got["stored_bpm" if field == "bpm" else field]
            if wanted[field] != observed:
                diff[field] = {"expected": wanted[field], "saved": observed}
        # Check the stored word independently of the writer and decoder. A shared
        # polarity mistake once let a fully muted song pass the round trip.
        bits = "".join("1" if n in wanted["muted_trigs"] else "0" for n in range(16, 0, -1))
        expected_mask = f"{int(bits, 2):04x}"
        if got["track_mask"] != expected_mask and "muted_trigs" not in diff:
            diff["track_mask"] = {"expected": expected_mask, "saved": got["track_mask"]}
        if diff:
            differences.append({"row": wanted["row"], "fields": diff})
    return {
        "act": guide["act"],
        "stored_fields_match": not differences and len(expected) == len(actual) and saved["end"] == guide["end"],
        "expected_rows": len(expected),
        "saved_rows": len(actual),
        "expected_end": guide["end"],
        "saved_end": saved["end"],
        "different_rows": differences,
    }


def _calibration(reference: bytes) -> bytes:
    """Accept just the explicit CAL fixture or the exact unnamed 1.51A control song."""
    preceding, song, *others = _records(reference)
    if preceding not in (_BLANK, song) or any(record != _BLANK for record in others):
        raise ValueError("Expected only SONG 1 in the calibration export.")
    # Do not silently inherit another label, song tempo, swing, row flag or stale unused row.
    expected = bytearray(_BLANK)
    struct.pack_into(">H", expected, _COUNT, 2)
    if song[_END] != _STOP:
        raise ValueError("Calibration must have END STOP. Unsupported or missing END byte.")
    expected[_END] = _STOP
    _ROW.pack_into(expected, _ROWS, 0, 0, 88 * 120, 0xFFFE, 64)
    _ROW.pack_into(expected, _ROWS + _ROW.size, 1, 0, 112 * 120, 0x7FFF, 32)
    if song[4:_ROWS] == bytes(16):
        # Keep the observed bytes. FFFE leaves only T1 open and 7FFF only MIDI H.
        expected[_ROWS + 2] = 2
    else:
        expected[4:7] = b"CAL"
    if expected == song:
        return song
    raise ValueError("Unrecognized CAL rows, track masks, song settings or unused bytes.")


def _plan(folder: Path, patterns: dict[str, dict]) -> list[list[tuple[int, int, int, int]]]:
    result = []
    for table in check_songs(folder, patterns):
        rows = []
        for row, _ in _rows(folder / table["file"]):
            address = row["pattern"]
            pattern = patterns.get(address)
            if (
                not pattern
                or pattern["length"] != row["steps"]
                or pattern["bpm"] != row["bpm"]
                or len(rows) >= table["rows"]
                or address != table["patterns"][len(rows)]
            ):
                raise ValueError("Song CSV changed during validation.")
            index = 16 * (ord(address[0]) - ord("A")) + int(address[1:]) - 1
            ticks = Decimal(str(row["bpm"])) * 120
            if ticks != int(ticks):
                raise ValueError(f"{table['file']} row {row['row']} BPM cannot be represented exactly.")
            mask = sum(1 << (button - 1) for button in row["muted_trigs"])
            rows.append((index, int(ticks), mask, row["steps"]))
        if len(rows) != table["rows"]:
            raise ValueError("Song CSV changed during validation.")
        result.append(rows)
    return result


def _report(plan, calibrated: bool) -> dict:
    return {
        "songs": len(plan),
        "rows": sum(map(len, plan)),
        "rows_per_song": list(map(len, plan)),
        "steps": sum(row[3] for rows in plan for row in rows),
        "rows_with_mutes": sum(bool(row[2]) for rows in plan for row in rows),
        "play_once": True,
        "requested_end": "STOP",
        "calibration_matched": calibrated,
        "mute_bit": 1 if calibrated else None,
        "ready_for_import": False,
    }


def prepare_songs(raw: bytes, folder: Path, patterns: dict[str, dict]) -> dict:
    """Check space and expanded Act tables without editing anything or guessing a mute polarity."""
    _empty(raw)
    return _report(_plan(folder, patterns), False)


def _verify(raw: bytes, plan, calibration: bytes) -> None:
    preceding, *songs = _records(raw)
    if preceding != _BLANK or any(record != _BLANK for record in songs[len(plan) :]):
        raise ValueError("Unexpected data outside planned songs.")
    for number, rows in enumerate(plan, 1):
        song = songs[number - 1]
        if song[:4] != _BLANK[:4] or song[4:_ROWS] != f"ACT {number}".encode().ljust(16, b"\0"):
            raise ValueError(f"SONG {number} version or name differs.")
        if int.from_bytes(song[_COUNT:_END], "big") != len(rows) or song[_END:] != calibration[_END:]:
            raise ValueError(f"SONG {number} row count, END STOP or settings differ.")
        pos = _ROWS
        for i, (pattern, tempo, mask, length) in enumerate(rows, 1):
            row = song[pos : pos + _ROW.size]
            if (
                row[0] != pattern
                or any(row[1:5])
                or int.from_bytes(row[5:7], "big") != tempo
                or int.from_bytes(row[7:9], "big") != mask
                or int.from_bytes(row[9:11], "big") != length
                or any(row[11:])
            ):
                raise ValueError(f"SONG {number} row {i} differs from its single-play plan.")
            pos += _ROW.size
        if any(song[pos:_COUNT]):
            raise ValueError(f"SONG {number} contains unexpected trailing rows.")


def verify_songs(raw: bytes, reference: bytes, folder: Path, patterns: dict[str, dict]) -> dict:
    """Compare every prepared row and the fixed trailer against the CAL reference and Act tables."""
    calibration = _calibration(reference)
    plan = _plan(folder, patterns)
    _verify(raw, plan, calibration)
    return _report(plan, True)


def patch_songs(raw: bytes, reference: bytes, folder: Path, patterns: dict[str, dict]) -> bytes:
    """Return a new in-memory test image. Both arguments must be decoded project images.

    CAL must be the sole song, using the reference labels, row tempo, swing 50%, END STOP:
    A01 once at 88 BPM, 64 steps, T1 muted. A02 once at 112 BPM, 32 steps, MIDI H muted.
    """
    _empty(raw)
    calibration = _calibration(reference)
    plan = _plan(folder, patterns)
    image = bytearray(raw)
    for number, rows in enumerate(plan, 1):
        pos = _FIRST + (number - 1) * _SONG
        struct.pack_into("16s", image, pos + 4, f"ACT {number}".encode())
        struct.pack_into(">H", image, pos + _COUNT, len(rows))
        image[pos + _END] = calibration[_END]
        for i, (pattern, tempo, mask, length) in enumerate(rows):
            _ROW.pack_into(image, pos + _ROWS + i * _ROW.size, pattern, 0, tempo, mask, length)
    result = bytes(image)
    _verify(result, plan, calibration)
    return result


def render_song(guide: dict) -> bytes:
    """Build one unnamed SONG with explicit tempos, one pass per row and END STOP."""
    rows = guide["rows"]
    if not 1 <= len(rows) <= 99 or guide["end"] != "STOP":
        raise ValueError("Expected 1–99 rows and END STOP.")
    result = bytearray(_BLANK)
    for i, row in enumerate(rows):
        ticks = Decimal(str(row["bpm"])) * 120
        muted = row["muted_trigs"]
        if (
            row["row"] != i + 1
            or row["repeat"] != 1
            or not 2 <= row["length"] <= 1024
            or not 2400 <= ticks <= 36000
            or ticks != int(ticks)
            or muted != sorted(set(muted))
            or any(type(n) is not int or not 1 <= n <= 16 for n in muted)
        ):
            raise ValueError(f"Unrepresentable SONG row {i + 1}.")
        mask = sum(1 << (n - 1) for n in muted)
        _ROW.pack_into(result, _ROWS + i * _ROW.size, index_of(row["pattern"]), 0, int(ticks), mask, row["length"])
    struct.pack_into(">HB", result, _COUNT, len(rows), _STOP)
    return bytes(result)


def with_songs(raw: bytes, guides: dict[int, dict]) -> bytes:
    """Fill blank songs in a copy. Allow extending an exact, previously generated prefix."""
    existing = _records(raw)
    describe_songs(raw)
    if not guides or any(type(n) is not int or not 1 <= n <= 16 for n in guides):
        raise ValueError("Expected selected SONG numbers 1–16.")
    image = bytearray(raw)
    for number, guide in guides.items():
        before = existing[number]
        after = render_song(guide)
        if before != _BLANK:
            count = int.from_bytes(before[_COUNT:_END], "big")
            if not 0 < count <= len(guide["rows"]) or before != render_song({**guide, "rows": guide["rows"][:count]}):
                raise ValueError(f"SONG {number} is occupied. No replacement of existing rows or settings.")
        pos = _FIRST + (number - 1) * _SONG
        image[pos : pos + _SONG] = after
    result = bytes(image)
    for number, guide in guides.items():
        if not compare_guide(describe_songs(result, number), guide)["stored_fields_match"]:
            raise ValueError(f"SONG {number} differs from the planned rows.")
    return result
