"""Synthetic images with the two calibration rows. No project export is distributed."""

import csv
import struct

import pytest

from digitakt.project_songs import patch_songs, prepare_songs, verify_songs

FIRST = 3_566_080
STRIDE = 3072
HEADER = ["ROW", "TRACK NO", "TRACK ROW", "BANK", "PTN", "PLAY ONCE", "LEN", "BPM", "ROW MUTE", "MUTED TRIG"]


def blank_project() -> bytes:
    image = bytearray(3_615_236)
    image[:8] = bytes.fromhex("beefbace0000000e")
    image[-4:] = bytes.fromhex("bacef00c")
    for i in range(-1, 16):
        pos = FIRST + i * STRIDE
        image[pos + 3] = 1
        image[pos + 2896 : pos + 2898] = b"\x38\x40"
    return bytes(image)


def calibration(raw: bytes | None = None, *, unnamed: bool = True) -> bytes:
    image = bytearray(blank_project() if raw is None else raw)
    image[FIRST + 20 : FIRST + 31] = bytes.fromhex("00 00 02 0000 2940 fffe 0040")
    image[FIRST + 49 : FIRST + 60] = bytes.fromhex("01 00 00 0000 3480 7fff 0020")
    if not unnamed:
        image[FIRST + 4 : FIRST + 7] = b"CAL"
        image[FIRST + 22] = 0
    image[FIRST + 2891 : FIRST + 2894] = b"\x00\x02\xfe"
    return bytes(image)


def tables(folder, count=3, rows=2, bpm="120.5", plays=1):
    patterns = {}
    for number in range(1, count + 1):
        address = f"{'H' if number == count else 'A'}{number:02}"
        patterns[address] = {"length": 64, "song": number, "bpm": float(bpm)}
        with (folder / f"Act {number}.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(HEADER)
            for row in range(1, rows + 1):
                mutes = ("T2/T8/MIDI A/MIDI H", "2 8 9 16") if row % 2 else ("", "")
                writer.writerow([row, number, row, address[0], address, plays, 64, bpm, *mutes])
    return patterns


def flipped(data, offset):
    image = bytearray(data)
    image[offset] ^= 1
    return bytes(image)


@pytest.mark.parametrize("count,rows,unnamed", [(1, 1, False), (3, 5, True), (4, 2, False), (16, 99, True)])
def test_complete_song_table_roundtrip(tmp_path, count, rows, unnamed):
    patterns = tables(tmp_path, count, rows)
    raw = blank_project()
    reference = calibration(unnamed=unnamed)
    plan = prepare_songs(raw, tmp_path, patterns)
    assert not plan["calibration_matched"] and plan["mute_bit"] is None
    assert plan["rows_per_song"] == [rows] * count
    assert plan["steps"] == 64 * rows * count
    assert plan["rows_with_mutes"] == (rows + 1) // 2 * count
    patched = patch_songs(raw, reference, tmp_path, patterns)
    report = verify_songs(patched, reference, tmp_path, patterns)
    assert report == dict(plan, calibration_matched=True, mute_bit=1)
    assert report["requested_end"] == "STOP" and not report["ready_for_import"]
    assert patched[:FIRST] == raw[:FIRST]
    assert patched[FIRST + STRIDE * count :] == raw[FIRST + STRIDE * count :]
    last = patched[FIRST + STRIDE * (count - 1) : FIRST + STRIDE * count]
    assert last[4:20].rstrip(b"\0") == f"ACT {count}".encode()
    assert last[2891:2894] == bytes([0, rows, 0xFE])
    assert last[20:25] == bytes([7 * 16 + count - 1, 0, 0, 0, 0])
    assert struct.unpack_from(">HHH", last, 25) == (14460, 0x8182, 64)
    if rows > 1:
        assert last[56:58] == b"\x00\x00"  # No tracks muted on the second row.
    assert not any(last[20 + rows * 29 : 2891])


@pytest.mark.parametrize("offset", [0, -1, FIRST - STRIDE + 5, FIRST, FIRST + 4, FIRST + 2896, FIRST + STRIDE * 15 + 5])
def test_damaged_or_occupied_target(tmp_path, offset):
    patterns = tables(tmp_path)
    raw = flipped(blank_project(), offset)
    with pytest.raises(ValueError):
        prepare_songs(raw, tmp_path, patterns)
    with pytest.raises(ValueError):
        patch_songs(raw, calibration(), tmp_path, patterns)


@pytest.mark.parametrize("offset", [4, 20, 21, 22, 25, 27, 30, 47, 49, 50, 56, 57, 78, 2892, 2893, 2895, 2896, 3076])
def test_reference_must_match_known_answers(tmp_path, offset):
    patterns = tables(tmp_path)
    with pytest.raises(ValueError):
        patch_songs(blank_project(), flipped(calibration(), FIRST + offset), tmp_path, patterns)


@pytest.mark.parametrize("offset", [-12, 4, 20, 21, 26, 27, 28, 29, 47, 78, 2891, 2892, 2893, 2896, 3 * STRIDE + 4])
def test_readback_rejects_damaged_row_or_trailer(tmp_path, offset):
    patterns = tables(tmp_path)
    reference = calibration()
    patched = patch_songs(blank_project(), reference, tmp_path, patterns)
    with pytest.raises(ValueError):
        verify_songs(flipped(patched, FIRST + offset), reference, tmp_path, patterns)


def test_different_control_masks_rejected(tmp_path):
    wrong = bytearray(calibration())
    wrong[FIRST + 27 : FIRST + 29] = b"\x00\x01"
    wrong[FIRST + 56 : FIRST + 58] = b"\x80\x00"
    with pytest.raises(ValueError, match="track masks"):
        patch_songs(blank_project(), bytes(wrong), tmp_path, tables(tmp_path))


def test_missing_reference_invalid_length_and_repeat(tmp_path):
    patterns = tables(tmp_path)
    raw = blank_project()
    for bad in (raw, None, raw[:-1], raw + bytes(1)):
        with pytest.raises(ValueError):
            patch_songs(raw, bad, tmp_path, patterns)
    with pytest.raises(ValueError, match="PLAY ONCE"):
        patch_songs(raw, calibration(), tmp_path, tables(tmp_path, plays=2))
    with pytest.raises(ValueError, match="BPM"):
        prepare_songs(raw, tmp_path, tables(tmp_path, bpm="120.001"))
