"""Generate offline SONG EDIT sheets from synthetic two-pattern fixtures only."""

import hashlib
import json
import re
import sys
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import mido
import pytest
import rtmidi

from digitakt import song_sheet
from digitakt.diagnostic_kit import diagnostic_set


@contextmanager
def acts(root, counts=(99, 97, 43)):
    (root / "work/diagnostics").mkdir(parents=True)
    with diagnostic_set("work/diagnostics") as (manifest, _):
        folder = (root / manifest).parent
        number = 0
        for act, count in enumerate(counts, 1):
            lines = ["ROW,TRACK NO,TRACK ROW,BANK,PTN,PLAY ONCE,LEN,BPM,ROW MUTE,MUTED TRIG"]
            for row in range(1, count + 1):
                number += 1
                mute = "T1/T5/A/H,1 5 9 16" if number % 2 else ","
                lines.append(f"{row},1,{number},A,A{number % 2 + 1:02},1,16,120,{mute}")
            (folder / f"Digitakt/Act {act}.csv").write_text("\n".join(lines) + "\n")
        files = sorted(path for path in folder.rglob("*") if path.is_file() and path.name != "Transfer.sha256")
        (root / manifest).write_text(
            "".join(
                f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(folder).as_posix()}\n"
                for path in files
            )
        )
        yield manifest


@pytest.fixture
def root(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No real device access")

    for name in ("open_input", "open_output", "get_input_names", "get_output_names"):
        monkeypatch.setattr(mido, name, forbidden)
    for name in ("MidiIn", "MidiOut"):
        monkeypatch.setattr(rtmidi, name, forbidden)
    tmp_path = tmp_path.resolve()
    monkeypatch.setenv("DIGITAKT_ROOT", str(tmp_path))
    return tmp_path


def embedded(html):
    return json.loads(re.search(r'<script type="application/json" id="data">(.*?)</script>', html)[1])


def test_cli_complete_guide_without_remote_or_media_content(root, monkeypatch, capsys):
    with acts(root) as manifest:
        monkeypatch.setattr(sys, "argv", ["song_sheet", manifest])
        song_sheet.main()
        path = Path(capsys.readouterr().out.strip())
        assert path == root / "work/digitakt-transfer/SONG EDIT.html"
        html = path.read_text()
        data = embedded(html)
        assert data["digest"] == hashlib.sha256((root / manifest).read_bytes()).hexdigest()
    assert data["acts"][0]["rows"][0] == {
        "row": 1,
        "bank": "A",
        "pattern": "A02",
        "bpm": 120,
        "length": 16,
        "repeat": 1,
        "muted_trigs": [1, 5, 9, 16],
    }
    assert [len(a["rows"]) for a in data["acts"]] == [99, 97, 43]
    assert all(a["end"] == "STOP" and a["rows"][0]["row"] == 1 for a in data["acts"])
    assert data["acts"][2]["rows"][1]["muted_trigs"] == []
    assert str(root) not in html and "Mastered" not in html
    assert all(
        token not in html for token in ("http:", "https:", "<audio", "requestMIDIAccess", ".syx", ".wav", "fetch(")
    )
    assert "default-src 'none'" in html and "localStorage" in html
    assert date.today().strftime("%d.%m.%Y") + " · Codex · Источник Transfer.sha256" in html
    assert sorted(path.parent.iterdir()) == [path]


def test_clobber_only_explicitly_and_complete_file_survives_failure(root, monkeypatch):
    with acts(root, counts=(2,)) as manifest:
        path = song_sheet.generate(manifest)
        path.write_text("previous")
        with pytest.raises(FileExistsError, match="--replace"):
            song_sheet.generate(manifest)
        with pytest.raises(ValueError):
            song_sheet.generate(manifest, replace=1)
        assert path.read_text() == "previous"
        with monkeypatch.context() as patch:

            def failed(fd):
                raise OSError("flush failure")

            patch.setattr(song_sheet.os, "fsync", failed)
            with pytest.raises(OSError, match="flush failure"):
                song_sheet.generate(manifest, replace=True)
        assert path.read_text() == "previous" and list(path.parent.iterdir()) == [path]
        monkeypatch.setattr(sys, "argv", ["song_sheet", manifest, "--replace"])
        song_sheet.main()
        assert len(embedded(path.read_text())["acts"]) == 1


@pytest.mark.parametrize("kind", ["file", "folder", "input"])
def test_no_symlinks(root, kind):
    with acts(root, counts=(2,)) as manifest:
        target = root / "work/digitakt-transfer"
        trap = root / "elsewhere"
        trap.mkdir()
        if kind == "file":
            target.mkdir()
            (target / "SONG EDIT.html").symlink_to(trap / "sheet")
        elif kind == "folder":
            target.symlink_to(trap, target_is_directory=True)
        else:
            (root / "source").symlink_to((root / manifest).parent, target_is_directory=True)
            manifest = "source/Transfer.sha256"
        with pytest.raises((OSError, ValueError)):
            song_sheet.generate(manifest, replace=True)
        assert not list(trap.iterdir())


def test_changed_digest_aborts_before_output(root, monkeypatch):
    with acts(root, counts=(2,)) as manifest:
        guide = song_sheet.direct._guide

        def change(plan, act):
            data = guide(plan, act)
            path = root / manifest
            path.write_text("\n".join(reversed(path.read_text().splitlines())) + "\n")
            return data

        monkeypatch.setattr(song_sheet.direct, "_guide", change)
        with pytest.raises(ValueError, match="changed"):
            song_sheet.generate(manifest)
        assert not (root / "work/digitakt-transfer").exists()


def test_dangerous_folder_name_is_only_data(root):
    with acts(root, counts=(2,)) as manifest:
        folder = (root / manifest).parent
        moved = folder.rename(folder.with_name("<script>alert(1)"))
        try:
            html = song_sheet.generate((moved.relative_to(root) / "Transfer.sha256").as_posix()).read_text()
            assert "<script>alert(1)" not in html
            assert embedded(html)["name"] == "<script>alert(1)"
        finally:
            moved.rename(folder)
