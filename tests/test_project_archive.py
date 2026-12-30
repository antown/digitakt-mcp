"""Entirely synthetic Transfer containers in memory. No real archives, audio or devices."""

import io
import json
import os
import stat
import struct
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from digitakt import project_archive as audit

NAME = "Samples/One/001 Test.wav"
ROW = {"FileName": NAME, "FileSize": 72, "Hash": "123456789"}
META = {
    "FormatVersion": "1.0",
    "ProductType": ["14"],
    "FileType": "Project",
    "FirmwareVersion": "1.51",
    "Payload": "TEST",
}
PAYLOAD = b"opaque bytes"


def wav(rate=48000):
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    body = b"WAVEfmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", 8) + bytes(8)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def container(meta=None, entries=None, compression=zipfile.ZIP_STORED):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=compression) as archive:
        if meta is None:
            meta = {**META, "Samples": [ROW]}
        archive.writestr("manifest.json", meta if isinstance(meta, bytes) else json.dumps(meta))
        if entries is None:
            entries = [("TEST", PAYLOAD), ("Samples/", b""), (NAME, wav())]
        for name, data in entries:
            archive.writestr(name, data)
    return stream.getvalue()


def check(data, suffix=".dtprj", mode=stat.S_IFREG, *, decode_project=False):
    # Fake only the outer path and stat calls. Use the real ZIP and RIFF parsers.
    info = os.stat_result((mode, 1, 2, 1, 0, 0, len(data), 0, 0, 0))
    stream = io.BytesIO(data)
    stream.fileno = lambda: -1
    path = Mock(suffix=suffix)
    path.open.return_value = stream
    path.lstat.return_value = info
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(audit, "Path", lambda _: path)
        patch.setattr(audit, "os", SimpleNamespace(fstat=lambda _: info, path=os.path))
        report = audit.audit_archive(Path("mock.dtprj"), decode_project=decode_project)
    path.open.assert_called_once_with("rb")
    return report


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_container_only(compression):
    data = container(compression=compression)
    report = check(data)
    assert report["crc_verified"] and not report["payload_verified"] and not report["compatibility_verified"]
    assert report["archive_bytes"] == len(data)
    assert report["payload_size"] == len(PAYLOAD)
    assert report["file_count"] == 3 and report["sample_count"] == 1
    assert report["format_version"] == "1.0" and report["firmware"] == "1.51"
    assert report["product_type"] == ["14"] and report["file_type"] == "Project"
    assert report["warnings"] == [] and report["unknown"]
    (sample,) = report["samples"]
    assert sample["filename"] == NAME and sample["hash"] == ROW["Hash"]
    assert sample["size"] == 72 and sample["wav_bytes"] == len(wav()) == 52
    assert (sample["channels"], sample["rate"], sample["bits_per_sample"], sample["frames"]) == (1, 48000, 16, 4)
    json.dumps(report)


def test_optional_decoder_gets_only_crc_checked_payload_and_sample_metadata(monkeypatch):
    decoder = Mock(return_value={"result": "partial"})
    monkeypatch.setitem(sys.modules, "digitakt.project_payload", SimpleNamespace(inspect_payload=decoder))
    data = container()
    assert "project" not in check(data)
    for version in [{"FormatVersion": "1.1"}, {"FirmwareVersion": "1.51A"}]:
        with pytest.raises(ValueError, match="decoding requires"):
            check(container({**META, **version}), decode_project=True)
    for flag in [1, "true"]:
        with pytest.raises(ValueError, match="boolean"):
            check(data, decode_project=flag)
    with pytest.raises(ValueError, match="CRC"):
        check(data.replace(PAYLOAD, b"X" * len(PAYLOAD)), decode_project=True)
    decoder.assert_not_called()
    report = check(data, decode_project=True)
    decoder.assert_called_once_with(PAYLOAD, report["samples"])
    assert report["project"] == {"result": "partial"} and not report["payload_verified"]
    assert "SONG MODE" in report["unknown"][0]


@pytest.mark.parametrize("extra", [{}, {"Samples": []}])
def test_without_samples(extra):
    report = check(container({**META, **extra}, [("TEST", PAYLOAD)]))
    assert report["sample_count"] == 0 and report["warnings"] and report["crc_verified"]


def test_nonstandard_rate_and_extra_data_are_reported():
    report = check(container(entries=[("TEST", PAYLOAD), (NAME, wav(44100)), ("extra", b"unrecognized")]))
    assert report["samples"][0]["rate"] == 44100
    assert len(report["warnings"]) == 2 and report["extra_files"] == ["extra"]


@pytest.mark.parametrize("needle", [PAYLOAD, b"FirmwareVersion", b"WAVEfmt ", b"unrecognized"])
def test_crc_checked_for_every_file(needle):
    archive = bytearray(container(entries=[("TEST", PAYLOAD), (NAME, wav()), ("extra", b"unrecognized")]))
    archive[archive.index(needle)] ^= 1
    with pytest.raises(ValueError, match="CRC"):
        check(archive)


@pytest.mark.parametrize(
    "name",
    [
        "/abs",
        "../TEST",
        "x/../y",
        "x/./y",
        "x//y",
        r"x\y",
        "C:/file",
        "x./file",
        "test",
        "TEST/sub",
        "Samples/extra.wav",
    ],
)
def test_unsafe_duplicate_or_unlisted_path(name):
    with pytest.raises(ValueError):
        check(container(entries=[("TEST", PAYLOAD), (NAME, wav()), (name, b"extra")]))


def test_non_regular_entry():
    link = zipfile.ZipInfo("link")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with pytest.raises(ValueError, match="link"):
        check(container(entries=[("TEST", PAYLOAD), (NAME, wav()), (link, b"TEST")]))


@pytest.mark.parametrize(
    "bad",
    [
        b"not-json",
        b'{"a":1,"a":2}',
        b'{"a":NaN}',
        [],
        {"ProductType": ["12"]},
        {"FileType": "Sound"},
        {"Payload": "missing"},
        {"Payload": "manifest.json"},
        {"Payload": NAME},
        {"Samples": [ROW, ROW]},
        {"Samples": None},
        {"Samples": [None]},
        {"Samples": [{**ROW, "FileName": "Samples/missing.wav"}]},
        {"Samples": [{**ROW, "FileName": "Samples/../TEST.wav"}]},
        {"Samples": [{**ROW, "Hash": True}]},
        {"Samples": [{**ROW, "Hash": "not numeric"}]},
        {"Samples": [{**ROW, "FileSize": -1}]},
        {"FormatVersion": []},
        {"FirmwareVersion": " "},
    ],
)
def test_manifest_validation(bad):
    meta = {**META, **bad} if isinstance(bad, dict) else bad
    with pytest.raises(ValueError):
        check(container(meta))


@pytest.mark.parametrize(
    "entries",
    [
        [("TEST", b""), (NAME, wav())],
        [(NAME, wav())],
        [("TEST", PAYLOAD)],
        [("TEST", PAYLOAD), (NAME, b"invalid")],
        [("TEST", PAYLOAD), (NAME, wav()[:-2])],
        [("TEST", PAYLOAD), (NAME, wav().replace(b"data", b"JUNK"))],
    ],
)
def test_invalid_payload_or_missing_and_damaged_wav(entries):
    with pytest.raises(ValueError):
        check(container(entries=entries))


def test_zip_limits_and_outer_path(monkeypatch):
    archive = container()
    for data in [b"", b"bad" * 100, archive[:-5], archive + b"unexpected"]:
        with pytest.raises(ValueError):
            check(data)
    with pytest.raises(ValueError):
        check(archive, suffix=".zip")
    with pytest.raises(ValueError):
        check(archive, mode=stat.S_IFLNK)
    for key in ["_ARCHIVE", "_MEMBERS", "_WAV", "_PAYLOAD"]:
        with monkeypatch.context() as limits:
            limits.setattr(audit, key, 1)
            with pytest.raises(ValueError):
                check(archive)
