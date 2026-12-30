import csv
import hashlib
import io
import struct
import wave

import pytest

from digitakt import sample_map
from digitakt.sample_map import check_samples


def wav(frames, *, rate=48000, channels=1, width=2):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((channels, width, rate, frames, "NONE", ""))
        stream.writeframes(bytes(frames * width * channels))
    return buffer.getvalue()


def write_map(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["VIEW RAM", "File", "Frames", "Duration s", "SHA256"])
        writer.writerows(rows)


@pytest.fixture
def bundle(tmp_path):
    table = tmp_path.resolve() / "ViewRAM.csv"
    audio = table.parent / "Mastered"
    audio.mkdir()
    rows = []
    for number, frames in enumerate((5, 9), 1):
        name = f"{number:03} Test, {number}.wav"
        data = wav(frames)
        (audio / name).write_bytes(data)
        rows.append([number, name, frames, round(frames / 48000, 6), hashlib.sha256(data).hexdigest()])
    write_map(table, rows)
    return table, audio, rows


def test_plan_preserves_numbers_and_hashes(bundle):
    table, audio, rows = bundle
    (audio / ".DS_Store").touch()
    assert check_samples(table, audio) == [
        {"number": row[0], "file": row[1], "frames": row[2], "sha256": row[4]} for row in rows
    ]


@pytest.mark.parametrize(
    "column,value",
    [
        (0, 0),
        (0, 2),
        (0, 128),
        (1, "002 Wrong.wav"),
        (1, "001 ../other.wav"),
        (1, r"001 ..\other.wav"),
        (1, "001 Sound.aiff"),
        (2, 0),
        (2, 6),
        (3, "nan"),
        (3, "inf"),
        (3, 0.000105),
        (4, "0" * 64),
    ],
)
def test_bad_entry(bundle, column, value):
    table, audio, rows = bundle
    rows[0][column] = value
    write_map(table, rows)
    with pytest.raises(ValueError):
        check_samples(table, audio)


@pytest.mark.parametrize("kind", ["header", "empty", "duplicate", "extra", "missing", "content"])
def test_incomplete_or_inconsistent_plan(bundle, kind):
    table, audio, rows = bundle
    if kind == "header":
        table.write_text("VIEW RAM,File,Frames\n", encoding="utf-8")
    elif kind == "empty":
        write_map(table, [])
    elif kind == "duplicate":
        write_map(table, [rows[0], rows[0]])
    elif kind == "extra":
        (audio / "003 Unlisted.WAV").write_bytes(wav(10))
    elif kind == "missing":
        (audio / rows[0][1]).unlink()
    else:
        path = audio / rows[1][1]
        path.write_bytes(path.read_bytes()[:-1] + b"\x01")
    with pytest.raises(ValueError):
        check_samples(table, audio)


@pytest.mark.parametrize(
    "payload",
    [
        wav(5, rate=44100),
        wav(5, channels=2),
        wav(5, width=3),
        wav(4),
        wav(5)[:-1],
        wav(5) + b"bad",
        wav(5).replace(b"data", b"JUNK"),
        b"not a wav",
        # A truncated payload with an adjusted, seemingly valid RIFF length.
        b"RIFF" + struct.pack("<I", len(wav(5)) - 10) + wav(5)[8:-2],
    ],
)
def test_bad_wav_with_matching_hash(bundle, payload):
    table, audio, rows = bundle
    (audio / rows[0][1]).write_bytes(payload)
    rows[0][4] = hashlib.sha256(payload).hexdigest()
    write_map(table, rows)
    with pytest.raises(ValueError, match="001 Test"):
        check_samples(table, audio)


@pytest.mark.parametrize("target", ["csv", "dir", "wav"])
def test_reject_links_even_when_bytes_match(bundle, target):
    table, audio, rows = bundle
    path = {"csv": table, "dir": audio, "wav": audio / rows[0][1]}[target]
    original = path.rename(path.with_suffix(".original"))
    path.symlink_to(original, target_is_directory=target == "dir")
    with pytest.raises(ValueError, match="symlink"):
        check_samples(table, audio)


def test_limits_count_and_total_pcm_not_container_bytes(bundle, monkeypatch):
    table, audio, _ = bundle
    monkeypatch.setattr(sample_map, "RAM_BYTES", 28)
    assert len(check_samples(table, audio)) == 2
    monkeypatch.setattr(sample_map, "RAM_BYTES", 26)
    with pytest.raises(ValueError, match="RAM"):
        check_samples(table, audio)
    monkeypatch.setattr(sample_map, "MAX_SAMPLES", 1)
    with pytest.raises(ValueError, match="samples"):
        check_samples(table, audio)
