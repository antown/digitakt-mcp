"""Plan manual Digitakt Mk1 SONG EDIT row mutes from inline CSV."""

import csv
import io
import re

BPM_RANGE = (20, 300)

TRIGS = {label: n for n, label in enumerate([*(f"T{i}" for i in range(1, 9)), *"ABCDEFGH"], 1)}
REQUIRED = {"ROW", "PTN", "LEN", "BPM", "ROW MUTE"}


def _mutes(value: str, row: int, field: str) -> set[int]:
    muted: set[int] = set()
    for part in value.split("/") if value else []:
        label = part.strip()
        if re.fullmatch(r"MIDI +[A-H]", label):
            label = label[-1]
        if label not in TRIGS or TRIGS[label] in muted:
            raise ValueError(f"Row {row} {field} needs unique tracks T1-T8 or A-H separated by /.")
        muted.add(TRIGS[label])
    return muted


def _buttons(start: set[int], target: set[int]) -> dict[str, list[int]]:
    return {"mute": sorted(target - start), "unmute": sorted(start - target)}


def plan_mutes(csv_text: str) -> dict:
    reader = csv.reader(io.StringIO(csv_text.removeprefix("\ufeff"), newline=""), strict=True)
    header = [s.strip().upper() for s in next(reader, [])]
    if not REQUIRED.issubset(header) or len(header) != len(set(header)):
        raise ValueError("CSV needs unique headers including ROW, PTN, LEN, BPM, ROW MUTE.")
    rows = []
    previous: dict[str, tuple[int, set[int]]] = {}
    for fields in reader:
        if not fields:
            continue
        row = len(rows) + 1
        if row > 99:
            raise ValueError("A Digitakt song supports up to 99 rows.")
        if len(fields) != len(header):
            raise ValueError(f"Row {row} must have {len(header)} CSV fields.")
        data = dict(zip(header, (s.strip().upper() for s in fields), strict=True))
        if data["ROW"] not in (str(row), f"{row:02}"):
            raise ValueError(f"Expected consecutive ROW {row:02}.")
        pattern = data["PTN"]
        if not re.fullmatch(r"[A-H](?:0[1-9]|1[0-6])", pattern):
            raise ValueError(f"Row {row} PTN must be A01-H16.")
        length = data["LEN"]
        if re.fullmatch(r"K(?:[01][0-9]|2[0-4])", length):
            length = str(1000 + int(length[1:]))
        if not re.fullmatch(r"[0-9]{1,4}", length) or not 2 <= int(length) <= 1024:
            raise ValueError(f"Row {row} LEN must be 2-1024 steps.")
        bpm = data["BPM"]
        low, high = BPM_RANGE
        if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3})?", bpm) or not low <= float(bpm) <= high:
            raise ValueError(f"Row {row} BPM must be numeric and within {low}-{high}.")
        target = _mutes(data["ROW MUTE"], row, "ROW MUTE")
        entry = {
            "row": row,
            "pattern": pattern,
            "steps": int(length),
            "bpm": float(bpm),
            "muted_trigs": sorted(target),
            "enabled_trigs": sorted(set(TRIGS.values()) - target),
        }
        if "CURRENT MUTE" in data:
            current = _mutes(data["CURRENT MUTE"], row, "CURRENT MUTE")
            entry["press_trigs"] = _buttons(current, target)
        if pattern in previous:
            prior_row, prior = previous[pattern]
            entry["if_copied_from"] = {"row": prior_row, **_buttons(prior, target)}
        previous[pattern] = row, target
        rows.append(entry)
    if not rows:
        raise ValueError("CSV must contain at least one song row.")
    return {
        "instructions": (
            "Manual only. Open SONG EDIT > ROW MUTE > YES. Check each row's current mutes first. "
            "New rows can inherit pattern mutes. Target lists describe final states, not button presses. "
            "Press only changed TRIGs, once each. Use press_trigs for supplied CURRENT MUTE, "
            "or if_copied_from only if the row still matches that earlier row."
        ),
        "trigs": TRIGS,
        "rows": rows,
    }
