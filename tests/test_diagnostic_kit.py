"""Ephemeral diagnostic sets. No real files, instruments, playback or permanent fixtures."""

import os
import struct
from pathlib import Path

import mido
import pytest
import rtmidi

from digitakt import direct, sample_batch, sample_replace
from digitakt.diagnostic_kit import diagnostic_set
from digitakt.pattern_builder import PATTERN_KIT_INDEX
from digitakt.pattern_fx import inspect_shared
from digitakt.patterns import decode_pattern
from digitakt.sample_map import pcm_payload
from digitakt.transfer import prepare

PARENT = "work/digitakt-diagnostics"


@pytest.fixture
def root(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No MIDI access is allowed for the diagnostic fixture.")

    for name in ("open_input", "open_output", "get_input_names", "get_output_names"):
        monkeypatch.setattr(mido, name, forbidden)
    for name in ("MidiIn", "MidiOut"):
        monkeypatch.setattr(rtmidi, name, forbidden)
    tmp_path = tmp_path.resolve()
    monkeypatch.setenv("DIGITAKT_ROOT", str(tmp_path))
    (tmp_path / PARENT).mkdir(parents=True)
    return tmp_path


def test_rehearse_both_packets_and_two_samples(root):
    with diagnostic_set(PARENT) as (manifest, replacement):
        assert not Path(manifest).is_absolute() and not Path(replacement).is_absolute()
        assert os.environ["DIGITAKT_ROOT"] == str(root)
        report = direct.check(manifest, simulate=True, act=1)
        assert not report["sent"] and not report["requested"]
        assert report["mode"] == "simulation" and report["samples_and_patterns_equal"]
        assert report["file_writes"] == report["ram_assignments"] == report["matching_samples"] == 2
        assert report["matching_patterns"] == report["verified_backups"] == 2
        assert report["pattern_batches"] == [["A01"], ["A02"]]
        assert report["act_rows"] == [2]
        assert report["song_mode"] == "saved_project_copy" and not report["song_mode_verified"]
        assert report["song_preview_tool"] == "preview_song_upload"
        assert not (root / "work/digitakt-backups").exists()
    assert not list((root / PARENT).iterdir())
    assert os.environ["DIGITAKT_ROOT"] == str(root)


@pytest.mark.parametrize("first", [1, 2, 15])
def test_quiet_markers_and_only_one_fx_difference(root, first):
    with diagnostic_set(PARENT, first=first) as (manifest, replacement):
        plan = prepare(manifest)
        addresses = [f"A{first:02}", f"A{first + 1:02}"]
        assert list(plan.packets) == plan.songs[0]["patterns"] == addresses
        assert [(s["number"], s["file"]) for s in plan.samples] == [
            (1, "001 MCP DIAG A.wav"),
            (2, "002 MCP DIAG B.wav"),
        ]
        files = [plan.audio_dir / s["file"] for s in plan.samples] + [root / replacement]
        payloads = [bytes(pcm_payload(p.read_bytes(), 4800, p.name)) for p in files]
        assert len(set(payloads)) == 3
        for pcm in payloads:
            assert [v for v in struct.unpack("<4800h", pcm) if v] == [16, -16]
        settings = []
        for number, (address, packet) in enumerate(plan.packets.items(), 1):
            raw, info, _ = decode_pattern(packet)
            assert info["pattern"] == address == addresses[number - 1]
            assert packet[9] == raw[PATTERN_KIT_INDEX[9]] == first + number - 2
            assert info["name"] == ("MCP DIAG A", "MCP DIAG B")[number - 1]
            assert all(not t["steps"] for t in info["tracks"].values())
            assert info["tracks"]["T1"]["sample"] == number
            assert all(info["tracks"][f"T{i}"]["sample"] == 0 for i in range(2, 9))
            settings.append(inspect_shared(raw)["values"])
        assert [s.pop("delay_time") for s in settings] == [23, 24]
        assert settings[0] == settings[1]
        assert (
            sample_replace.preview(manifest, 1, replacement, destination="/incoming")["affected_patterns"]
            == addresses[:1]
        )


@pytest.mark.parametrize("first", [-1, 0, 16, 17, False, True, 2.0, "2", None])
def test_first_must_leave_two_addresses_in_bank_a(root, first):
    with pytest.raises(ValueError), diagnostic_set(PARENT, first=first):
        pytest.fail("Invalid diagnostic pattern pair")
    assert not list((root / PARENT).iterdir())


def test_stable_drive_names_and_replacement(root):
    reports = []
    for _ in range(2):
        with diagnostic_set(PARENT) as (manifest, replacement):
            files = sample_batch.preview(manifest, destination="/incoming")["sample_plan"]
            assert [s["path"] for s in files] == ["/incoming/001 MCP DIAG A", "/incoming/002 MCP DIAG B"]
            change = sample_replace.preview(manifest, 1, replacement, destination="/incoming")
            assert not change["requested"] and not change["sent"]
            assert change["affected_patterns"] == ["A01"]
            assert change["path"] == "/incoming/001 ALT 3af1dde547164ace"
            restore = sample_replace.preview(manifest, 1, replacement, restore=True, destination="/incoming")
            assert change["path"] == restore["before_path"]
            assert restore["path"] == change["before_path"] == files[0]["path"]
            reports.append(change)
    assert reports[0] == reports[1]


def test_cleanup_on_error_keeps_backups_and_existing_files(root):
    marker = root / PARENT / "existing"
    backup = root / "work/digitakt-backups/keep.syx"
    backup.parent.mkdir()
    for path in (marker, backup):
        path.write_bytes(b"keep")
    with pytest.raises(RuntimeError, match="abort"), diagnostic_set(PARENT) as (manifest, replacement):
        assert (root / manifest).is_file() and (root / replacement).is_file()
        raise RuntimeError("abort")
    assert list((root / PARENT).iterdir()) == [marker]
    assert marker.read_bytes() == backup.read_bytes() == b"keep"


@pytest.mark.parametrize(
    "parent",
    [
        "",
        "work",
        "work/missing",
        "work/../work/digitakt-diagnostics",
        "/tmp",
        "work/digitakt-backups",
        "work/link",
        None,
    ],
)
def test_parent_must_be_existing_dedicated_local_directory(root, parent):
    (root / "work/digitakt-backups").mkdir()
    (root / "work/link").symlink_to(root / PARENT, target_is_directory=True)
    with pytest.raises(ValueError), diagnostic_set(parent):
        pytest.fail("unexpected diagnostic folder")
    assert not list((root / PARENT).iterdir())


def test_unset_root(root, monkeypatch):
    monkeypatch.delenv("DIGITAKT_ROOT")
    with pytest.raises(ValueError, match="DIGITAKT_ROOT"), diagnostic_set(PARENT):
        pytest.fail("unexpected diagnostic folder")
