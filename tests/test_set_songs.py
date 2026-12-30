import csv

import pytest

from digitakt.set_songs import check_songs

HEADER = ["ROW", "TRACK NO", "TRACK ROW", "BANK", "PTN", "PLAY ONCE", "LEN", "BPM", "ROW MUTE", "MUTED TRIG"]
FIRST = ["1", "1", "1", "A", "A01", "1", "64", "120.5", "T1/MIDI B", "1 10"]
PATTERN = {"length": 64, "bpm": 120.5, "song": 1}


def write_act(folder, rows, number=1, header=HEADER):
    with (folder / f"Act {number}.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)


def test_repeated_pattern_and_new_song(tmp_path):
    write_act(tmp_path, [FIRST, [], ["2", "1", "2", "A", "A01", "1", "64", "120.5", "", ""]])
    write_act(tmp_path, [["1", "2", "1", "H", "H16", "1", "32", "83", "T8/H", "8 16"]], 2)
    patterns = {"A01": PATTERN, "H16": {"length": 32, "bpm": 83.0, "song": 2}}
    assert check_songs(tmp_path, patterns) == [
        {"file": "Act 1.csv", "rows": 2, "steps": 128, "patterns": ["A01", "A01"]},
        {"file": "Act 2.csv", "rows": 1, "steps": 32, "patterns": ["H16"]},
    ]


@pytest.mark.parametrize(
    "column,bad",
    [
        ("ROW", "2"),
        ("TRACK NO", "2"),
        ("TRACK ROW", "2"),
        ("BANK", "B"),
        ("PTN", "A02"),
        ("PLAY ONCE", "2"),
        ("LEN", "32"),
        ("BPM", "120"),
        ("ROW MUTE", "T1/MIDI B/B"),
        ("MUTED TRIG", "1 9"),
        ("MUTED TRIG", "1 10 10"),
    ],
)
def test_inconsistent_row(tmp_path, column, bad):
    row = FIRST.copy()
    row[HEADER.index(column)] = bad
    write_act(tmp_path, [row])
    with pytest.raises(ValueError, match="Act 1.csv"):
        check_songs(tmp_path, {"A01": PATTERN})


def test_song_order_and_coverage(tmp_path):
    write_act(tmp_path, [FIRST])
    with pytest.raises(ValueError, match="metadata"):
        check_songs(tmp_path, {"A01": {}})
    with pytest.raises(ValueError, match="TRACK NO"):
        check_songs(tmp_path, {"A01": dict(PATTERN, song=2)})
    with pytest.raises(ValueError, match="A02"):
        check_songs(tmp_path, {"A01": PATTERN, "A02": PATTERN})
    write_act(tmp_path, [FIRST], 2)
    with pytest.raises(ValueError, match="TRACK ROW"):
        check_songs(tmp_path, {"A01": PATTERN})


def test_table_limits_and_numeric_order(tmp_path):
    with pytest.raises(ValueError, match="1–16"):
        check_songs(tmp_path, {"A01": PATTERN})
    write_act(tmp_path, [FIRST], 2)
    with pytest.raises(ValueError, match="consecutive"):
        check_songs(tmp_path, {"A01": PATTERN})
    for n in range(1, 17):
        write_act(tmp_path, [["1", "1", str(n), *FIRST[3:]]], n)
    assert check_songs(tmp_path, {"A01": PATTERN})[9]["file"] == "Act 10.csv"
    write_act(tmp_path, [FIRST], 17)
    with pytest.raises(ValueError, match="1–16"):
        check_songs(tmp_path, {"A01": PATTERN})


def test_malformed_tables(tmp_path):
    write_act(tmp_path, [FIRST[:-1]], header=HEADER[:-1])
    with pytest.raises(ValueError, match="MUTED TRIG"):
        check_songs(tmp_path, {"A01": PATTERN})
    write_act(tmp_path, [[str(n), "1", str(n), *FIRST[3:]] for n in range(1, 101)])
    with pytest.raises(ValueError, match="99 rows"):
        check_songs(tmp_path, {"A01": PATTERN})
    for invalid in [b"", b'"bad quotation', b"\xff", bytes(256 * 1024 + 1)]:
        (tmp_path / "Act 1.csv").write_bytes(invalid)
        with pytest.raises(ValueError, match="Act 1.csv"):
            check_songs(tmp_path, {"A01": PATTERN})


def test_reject_symlinks(tmp_path):
    write_act(tmp_path, [FIRST])
    directory = tmp_path / "set"
    directory.mkdir()
    (directory / "Act 1.csv").symlink_to(tmp_path / "Act 1.csv")
    (tmp_path / "alias").symlink_to(tmp_path, target_is_directory=True)
    for folder in (directory, tmp_path / "alias"):
        with pytest.raises(ValueError, match="symlink"):
            check_songs(folder, {"A01": PATTERN})
