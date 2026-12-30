import json
from unittest.mock import MagicMock

import mido
import pytest
from mcp.client import Client

from digitakt import server as hw


async def test_profile(monkeypatch):
    output = MagicMock()
    monkeypatch.setattr(mido, "open_output", output)
    monkeypatch.setattr(mido, "get_output_names", lambda: [hw.PORT])
    async with Client(hw.app) as client:
        assert {t.name for t in (await client.list_tools()).tools} == {
            "ports",
            "identify",
            "read_pattern",
            "read_saved_songs",
            "preview_song_upload",
            "upload_songs",
            "set_parameters",
            "inspect_pattern",
            "sample_usage",
            "project_samples",
            "preview_project_archive",
            "build_project_archive",
            "list_controls",
            "list_nrpn",
            "control_nrpn",
            "observe",
            "control",
            "song_row_mute_plan",
            "prepare_transfer",
            "preview_sample_change",
            "change_sample",
            "preview_pattern_upload",
            "preview_pattern_batch",
            "upload_patterns",
            "check_transfer",
            "plan_sample_upload",
            "read_view_ram",
            "list_drive",
            "verify_sample",
            "preview_sample_upload",
            "upload_sample",
            "preview_sample_batch",
            "upload_sample_batch",
            "apply_fx",
            "inspect_pattern_fx",
            "preview_fx",
        }
        args = {"name": "filter_cutoff", "channel": 2, "value": 64}
        preview = await client.call_tool("control", args)
        assert json.loads(preview.content[0].text) == {"sent": False, "hex": "B1 4A 40"}
        output.assert_not_called()
        await client.call_tool("control", dict(**args, send=True))
        output.return_value.__enter__.return_value.send.assert_called_once_with(
            mido.Message("control_change", channel=1, control=74, value=64)
        )


@pytest.mark.parametrize("names", [[], [hw.PORT, hw.PORT], [hw.PORT + " II"]])
def test_strict_ports(names):
    with pytest.raises(hw.ToolError):
        hw.unique(names)


def test_bounds():
    with pytest.raises(hw.ToolError):
        hw.control("filter_cutoff", 1, 128)


def test_native_input_uses_queue_and_releases_on_error(monkeypatch):
    port = MagicMock()
    monkeypatch.setattr(hw.midi.rtmidi, "MidiIn", lambda **kwargs: port)
    port.get_ports.return_value = ["other", hw.PORT]
    port.get_message.side_effect = [([248], 0.02), ([240, 1, 2, 247], 0.01), None]
    with pytest.raises(TimeoutError), hw.midi.input_port(hw.PORT) as source:
        assert [msg.type for msg in source.iter_pending()] == ["clock", "sysex"]
        raise TimeoutError
    port.open_port.assert_called_once_with(1)
    port.ignore_types.assert_called_once_with(False, False, True)
    port.set_callback.assert_not_called()
    port.close_port.assert_called_once()
    port.delete.assert_called_once()


@pytest.mark.parametrize("names", [[], [hw.PORT, hw.PORT], ["other"]])
def test_native_input_checks_unmerged_port_names(monkeypatch, names):
    port = MagicMock()
    monkeypatch.setattr(hw.midi.rtmidi, "MidiIn", lambda **kwargs: port)
    port.get_ports.return_value = names
    with pytest.raises(hw.ToolError), hw.midi.input_port(hw.PORT):
        pytest.fail("Ambiguous input")
    port.open_port.assert_not_called()
    port.delete.assert_called_once()


async def test_observe(monkeypatch):
    src = MagicMock()
    events = iter([mido.Message("control_change", channel=9, control=74, value=v) for v in (32, 45)])
    src.return_value.__enter__.return_value.poll.side_effect = lambda: next(events, None)
    monkeypatch.setattr(mido, "get_input_names", lambda: [hw.PORT])
    monkeypatch.setattr(hw.midi, "input_port", src)
    result = json.loads(await hw.observe(1))
    assert result["average_bpm"] is None
    (cc,) = result["observed_cc"]
    assert cc["channel"] == 10 and cc["value"] == 45 and "filter_cutoff" in cc["possible_names"]


HEADER = "ROW,PTN,LEN,BPM,ROW MUTE"


async def test_song_rows_offline(monkeypatch):
    def no_midi(*args, **kwargs):
        pytest.fail("Planner accessed a MIDI port")

    for name in ("open_input", "open_output", "get_input_names", "get_output_names"):
        monkeypatch.setattr(mido, name, no_midi)
    text = f"\ufeff{HEADER},CURRENT MUTE,NAME\r\n01,H16,64,126,T1/C,T1,One\r\n02,H16,K24,126.5,T1/B,T1/C,Two"
    async with Client(hw.app) as client:
        tool = next(t for t in (await client.list_tools()).tools if t.name == "song_row_mute_plan")
        assert tool.annotations.read_only_hint and not tool.annotations.open_world_hint
        response = await client.call_tool(tool.name, {"csv_text": text})
        first, second = json.loads(response.content[0].text)["rows"]
        assert first["press_trigs"] == {"mute": [11], "unmute": []}
        assert second["press_trigs"] == {"mute": [10], "unmute": [11]}
        assert second["if_copied_from"] == {"row": 1, "mute": [10], "unmute": [11]}
        assert second["steps"] == 1024 and second["bpm"] == 126.5
        assert second["muted_trigs"] == [1, 10]
        assert set(second["enabled_trigs"]) == set(range(1, 17)) - {1, 10}


def test_mute_plan_targets_and_repeats():
    plan = json.loads(hw.song_row_mute_plan(f"{HEADER}\n1,A01,2,20,T8/A/H\n2,H16,64,300,\n3,A01,K00,128,H"))
    a, b, c = plan["rows"]
    assert a["muted_trigs"] == [8, 9, 16] and b["muted_trigs"] == []
    assert "press_trigs" not in a and "if_copied_from" not in b
    assert c["if_copied_from"] == {"row": 1, "mute": [], "unmute": [8, 9]}


@pytest.mark.parametrize(
    "row",
    [
        "",
        "2,A01,64,123,",
        "1,I01,64,123,",
        "1,A00,64,123,",
        "1,A17,64,123,",
        "1,A01,1,123,",
        "1,A01,1025,123,",
        "1,A01,64,nan,",
        "1,A01,64,301,",
        "1,A01,64,123,T9",
        "1,A01,64,123,B/B",
        "1,A01,64,123,A//C",
        "1,A01,64,123",
        "1,A01,64,123,\n1,A02,64,123,",
    ],
)
def test_invalid_song_row(row):
    with pytest.raises(hw.ToolError):
        hw.song_row_mute_plan(f"{HEADER}\n{row}")


def test_song_row_limits():
    text = HEADER + "".join(f"\n{i},A01,64,120," for i in range(1, 100))
    assert len(json.loads(hw.song_row_mute_plan(text))["rows"]) == 99
    with pytest.raises(hw.ToolError):
        hw.song_row_mute_plan(text + "\n100,A02,64,120,")
