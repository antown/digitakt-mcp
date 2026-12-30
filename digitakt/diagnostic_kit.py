"""Ephemeral operator CLI fixture. No MIDI, project access or changes to DIGITAKT_ROOT."""

import hashlib
import os
import struct
import tempfile
import wave
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import pattern_builder as pb
from .pattern_fx import patch_shared
from .patterns import decode_pattern
from .sample_map import HEADER, RATE
from .transfer import INDEX

_FRAMES = RATE // 10


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _wav(path, marker):
    # A single bipolar marker in 100 ms of silence. Peak is below -66 dBFS.
    audio = bytearray(2 * _FRAMES)
    struct.pack_into("<hh", audio, 2 * marker * 1024, 16, -16)
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, RATE, 0, "NONE", "NONE"))
        stream.writeframes(audio)


def _pattern(number, name, index):
    raw = pb._get_v9_blank_template()
    raw[pb.PATTERN_KIT_INDEX[9]] = index
    _, summary, offsets = decode_pattern(pb.wrap_sysex(raw, index))
    if len(offsets) != 8 or any(track["steps"] for track in summary["tracks"].values()):
        raise ValueError("Expected a blank Mk1 template without trigs or SAMP locks.")
    for offset in offsets:
        raw[offset] = 0
    raw[min(offsets)] = number  # T1 only
    start = pb.PATTERN_PLOCKS_INDEX[9] + pb.NUM_PLOCKS * 130
    raw[start : start + 16] = name.encode("ascii").ljust(16, b"\0")
    struct.pack_into(">HH", raw, start + 18, 120 * 120, 16)
    packet, _ = patch_shared(pb.wrap_sysex(raw, index), {"delay_time": 22 + number})
    return packet


def _build(folder, first):
    audio = folder / "Mastered"
    patterns = folder / "Digitakt"
    audio.mkdir()
    (patterns / "Bank A").mkdir(parents=True)
    ram = [",".join(HEADER)]
    index = [",".join(INDEX)]
    act = ["ROW,TRACK NO,TRACK ROW,BANK,PTN,PLAY ONCE,LEN,BPM,ROW MUTE,MUTED TRIG"]
    for number, name in enumerate(("MCP DIAG A", "MCP DIAG B"), 1):
        wav = audio / f"{number:03} {name}.wav"
        _wav(wav, number)
        ram.append(f"{number},{wav.name},{_FRAMES},{_FRAMES / RATE:.6f},{_digest(wav)}")
        address = f"A{first + number - 1:02}"
        filename = f"Bank A/{address}.syx"
        path = patterns / filename
        path.write_bytes(_pattern(number, name, first + number - 2))
        index.append(f"1,A,{address},{name},16,120,0,{filename},{_digest(path)}")
        act.append(f"{number},1,{number},A,{address},1,16,120,,")
    for filename, rows in (("ViewRAM.csv", ram), ("Index.csv", index), ("Act 1.csv", act)):
        (patterns / filename).write_text("\n".join(rows) + "\n", encoding="ascii", newline="\n")

    # The optional alternate is deliberately not part of the two-file transfer.
    manifest = folder / "Transfer.sha256"
    files = sorted(path for path in folder.rglob("*") if path.is_file())
    manifest.write_text(
        "".join(f"{_digest(path)}  {path.relative_to(folder).as_posix()}\n" for path in files),
        encoding="ascii",
        newline="\n",
    )
    alternate = folder / "MCP DIAG ALT.wav"
    _wav(alternate, 3)
    return manifest, alternate


@contextmanager
def diagnostic_set(parent: str, *, first: int = 1) -> Iterator[tuple[str, str]]:
    """Yield root-relative manifest and replacement WAV paths for the lifetime of a CLI check.

    Supply an existing directory such as 'work/digitakt-diagnostics'. Keep the configured root
    fixed so persistent backups under work/digitakt-backups survive cleanup. This helper neither
    runs a transfer nor registers an MCP tool.
    """
    if type(first) is not int or not 1 <= first <= 15:
        raise ValueError("Choose the first of two consecutive bank A patterns (1–15).")
    base = Path(os.environ.get("DIGITAKT_ROOT", ""))
    if not base.is_absolute() or not isinstance(parent, str):
        raise ValueError("Expected an absolute DIGITAKT_ROOT and a relative diagnostic directory.")
    root = base.resolve(strict=True)
    parts = Path(parent).parts
    if len(parts) < 2 or parts[0] != "work" or parts[1].casefold() == "digitakt-backups" or ".." in parts:
        raise ValueError("Choose a dedicated directory below DIGITAKT_ROOT/work.")
    directory = root.joinpath(*parts)
    if not directory.is_dir() or directory.resolve(strict=True) != directory:
        raise ValueError("Expected an existing diagnostic directory without symlinks.")
    with tempfile.TemporaryDirectory(prefix="mk1-diagnostic-", dir=directory) as tmp:
        manifest, alternate = _build(Path(tmp), first)
        yield manifest.relative_to(root).as_posix(), alternate.relative_to(root).as_posix()
