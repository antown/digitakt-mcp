"""Synthetic, in-memory project images. No access to USB or the user's files."""

import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from mcp.client import Client
from test_project_payload import BLOCK, envelope, literals, stream
from test_project_songs import FIRST, STRIDE, blank_project, calibration, flipped
from test_transfer import MANIFEST, kit  # noqa: F401

from digitakt import project_payload, saved_project, server
from digitakt.project_songs import _calibration, describe_songs


def saved_image(raw, number):
    data = stream(*(literals(raw[p:p + BLOCK]) for p in range(0, len(raw), BLOCK)))
    header = bytearray(envelope(data))
    header[9:13] = b"0089"
    header[24] = number - 1
    return bytes(header)


def test_saved_build_and_address_are_bound():
    raw = blank_project()
    payload = saved_image(raw, 128)
    assert project_payload.decode_saved(payload, 128) == raw
    for bad in (None, -1, 0, 1, 127, 129, True):
        with pytest.raises(ValueError):
            project_payload.decode_saved(payload, bad)
    for i in [0, 12, 24, 30, 40, -12, -8, -1]:
        with pytest.raises(ValueError):
            project_payload.decode_saved(flipped(payload, i), 128)


def test_unnamed_song_matches_the_two_control_rows_on_mk1():
    # Literal, non-musical control rows. Check all 3072 bytes without the user's project.
    control = bytearray(3072)
    control[:4] = bytes.fromhex("00000001")
    control[20:49] = bytes.fromhex("00000200002940fffe0040000000000000000000000000000000000000")
    control[49:78] = bytes.fromhex("010000000034807fff0020000000000000000000000000000000000000")
    control[2891:2898] = bytes.fromhex("0002fe00003840")
    assert _calibration(calibration()) == bytes(control)


@pytest.mark.parametrize("bit", range(16))
def test_single_muted_track_in_each_mask_position(bit):
    data = bytearray(calibration())
    data[FIRST + 27 : FIRST + 29] = (1 << bit).to_bytes(2, "big")
    row = describe_songs(bytes(data), 1)["rows"][0]
    assert row["muted_trigs"] == [bit + 1]
    assert row["muted_tracks"] == [f"T{bit + 1}" if bit < 8 else f"MIDI {'ABCDEFGH'[bit - 8]}"]


@pytest.mark.parametrize(
    "mask, audible",
    [("ffff", []), ("ffbf", [7]), ("0000", list(range(1, 17))), ("0001", list(range(2, 17)))],
)
def test_row_mute_raw_bytes_independent_of_writer(mask, audible):
    # FFFF silenced the row on the Mk1. The audible T7-only row read back as FFBF.
    raw = bytearray(calibration())
    raw[FIRST + 27 : FIRST + 29] = bytes.fromhex(mask)
    row = describe_songs(bytes(raw), 1)["rows"][0]
    assert [n for n in range(1, 17) if n not in row["muted_trigs"]] == audible


def test_song_counts_and_row_limits():
    raw = calibration()
    assert describe_songs(raw) == {"song": None, "row_counts": [2] + [0] * 15, "total_rows": 2}
    assert describe_songs(raw, 16)["rows"] == []
    assert describe_songs(raw, 16)["end_byte"] is None
    assert describe_songs(flipped(raw, FIRST + 2893), 1)["end"] is None
    for bad in (0, 17, False, "1"):
        with pytest.raises(ValueError):
            describe_songs(raw, bad)
    for pos, value in [(3, 0), (2892, 100), (20, 128), (21, 32), (30, 1), (29, 5), (STRIDE + 2892, 100)]:
        image = bytearray(raw)
        image[FIRST + pos] = value
        with pytest.raises(ValueError):
            describe_songs(bytes(image), 1)


async def test_mcp_saved_song_read_only(monkeypatch):
    usb = Mock()
    opener = Mock(return_value=nullcontext(usb))
    get = Mock(return_value=saved_image(calibration(), 7))
    monkeypatch.setattr(saved_project, "open_reader", opener)
    monkeypatch.setattr(saved_project, "resolve", lambda reader, name: 7)
    monkeypatch.setattr(saved_project, "read_saved", get)
    async with Client(server.app) as client:
        tool = "read_saved_songs"
        args = {"project": "Example", "song": 1}
        result = await client.call_tool(tool, args)
        assert not result.is_error and not json.loads(result.content[0].text)["requested"]
        for bad in ({"project": "/bad"}, {"song": 17}, {"request": 1}, {"song": True}):
            assert (await client.call_tool(tool, {**args, "request": True, **bad})).is_error
        opener.assert_not_called()
        result = await client.call_tool(tool, {**args, "request": True})
        assert not result.is_error
        report = json.loads(result.content[0].text)
        assert report["project_number"] == 7 and report["project_crc_verified"]
        assert not report["sent"] and not report["includes_unsaved_edits"]
        assert [r["pattern"] for r in report["rows"]] == ["A01", "A02"]
        assert [r["length"] for r in report["rows"]] == [64, 32]
        assert [r["stored_bpm"] for r in report["rows"]] == [88, 112]
        assert [r["track_mask"] for r in report["rows"]] == ["fffe", "7fff"]
        assert [r["muted_trigs"] for r in report["rows"]] == [list(range(2, 17)), list(range(1, 16))]
        assert "T1" not in report["rows"][0]["muted_tracks"]
        assert "MIDI H" not in report["rows"][1]["muted_tracks"]
        assert [r["label_code"] for r in report["rows"]] == [2, 0]
        assert report["end_byte"] == 254 and report["end"] == "STOP"
        get.assert_called_once_with(usb, "Example")
        get.return_value = b"malformed"
        assert (await client.call_tool(tool, {**args, "request": True})).is_error


def test_compare_stored_fields_only(kit, monkeypatch):  # noqa: F811
    opener = Mock(return_value=nullcontext(Mock()))
    monkeypatch.setattr(saved_project, "open_reader", opener)
    monkeypatch.setattr(saved_project, "resolve", lambda reader, name: 7)
    data = bytearray(calibration())
    monkeypatch.setattr(saved_project, "read_saved", lambda *_: saved_image(bytes(data), 7))
    data[FIRST + 27 : FIRST + 29] = bytes.fromhex("0001")  # T1 muted in the CSV fixture
    args = {"project": "Example", "manifest": MANIFEST}
    with pytest.raises(server.ToolError, match="Select one song"):
        server.read_saved_songs(**args)
    assert json.loads(server.read_saved_songs(**args, song=1))["expected_rows"] == 1
    opener.assert_not_called()

    def compare():
        return json.loads(server.read_saved_songs(**args, song=1, request=True))["comparison"]

    result = compare()
    assert not result["stored_fields_match"] and result["saved_rows"] == 2
    assert result["different_rows"] == [{"row": 1, "fields": {"bpm": {"expected": 120, "saved": 88}}}]
    data[FIRST + 25 : FIRST + 27] = bytes.fromhex("3840")
    assert not compare()["stored_fields_match"]
    data[FIRST + 2892] = 1
    assert compare()["stored_fields_match"]
    data[FIRST + 2893] = 0
    assert not compare()["stored_fields_match"]
    data[FIRST + 2893] = 254
    data[FIRST + 28] = 0
    assert compare()["different_rows"][0]["fields"]["muted_trigs"] == {"expected": [1], "saved": []}
