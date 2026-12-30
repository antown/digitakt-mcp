"""Repack synthetic Mk1 exports in memory, without device access or user projects."""

import hashlib
import io
import json
import struct
import zipfile
from unittest.mock import Mock

import pytest
from test_project_archive import META, NAME, ROW, container, wav
from test_project_read import synthetic

from digitakt import archive_pack as pack
from digitakt import project_payload


@pytest.fixture(scope="module")
def source():
    return synthetic()


def _read(data, name="TEST"):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(name)


def _change(raw, report, wavs):
    assert report["project"]["sample_links"] == [{"filename": NAME, "candidate_numbers": [1, 4]}]
    assert wavs == {NAME: wav()}
    # A trusted editor changes one kit name. No other expanded byte may change.
    offset = 3211776 + 4
    return raw[:offset] + b"EDIT" + raw[offset + 4 :], {"patterns": ["A01"]}


def test_rebuild_keeps_order_metadata_and_file_contents(source):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.comment = b"example"
        archive.writestr("Samples/", b"")
        archive.writestr("TEST", _read(source))
        archive.writestr("manifest.json", b"\xef\xbb\xbf" + _read(source, "manifest.json"))
        member = zipfile.ZipInfo(NAME, (2020, 3, 5, 6, 8, 10))
        member.comment = b"synthetic"
        member.extra = struct.pack("<HH3s", 0xCAFE, 3, b"XYZ")
        archive.writestr(member, wav())
        archive.writestr("Notes/Touché.txt", b"additional data")
    data = stream.getvalue()
    rebuilt, report = pack.pack_archive(data)
    with zipfile.ZipFile(io.BytesIO(data)) as a, zipfile.ZipFile(io.BytesIO(rebuilt)) as b:
        assert b.comment == a.comment and b.namelist() == a.namelist()
        assert b.getinfo(NAME).date_time == member.date_time
        assert b.getinfo(NAME).comment == member.comment and b.getinfo(NAME).extra == member.extra
        for name in a.namelist():
            assert a.read(name) == b.read(name)
            assert a.getinfo(name).compress_type == b.getinfo(name).compress_type
    assert not report["payload_changed"] and report["edits"] == {}
    assert report["archive_contents_verified"] and report["expanded_bytes_verified"]
    assert report["extra_files"] == ["Notes/Touché.txt"]
    assert report["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert report["archive_sha256"] == hashlib.sha256(rebuilt).hexdigest()
    assert not report["compatibility_verified"]
    json.dumps(report)


def test_byte_exact_expanded_edit_and_0088_header(source):
    rebuilt, report = pack.pack_archive(source, edit=_change)
    before, after = _read(source), _read(rebuilt)
    assert before[:31] == after[:31] and after[9:13] == b"0088"
    expected, details = _change(project_payload.decode_blocks_checked(before), report, {NAME: wav()})
    assert project_payload.decode_blocks_checked(after) == expected
    assert _read(rebuilt, NAME) == wav()
    assert _read(rebuilt, "manifest.json") == _read(source, "manifest.json")
    assert report["edits"] == details and report["payload_changed"]
    assert report["project"]["pattern_kit_pairs"] == 128 and report["project"]["project_crc_verified"]
    with pytest.raises(ValueError, match="header"):
        project_payload.decode_saved(after, 1)


def test_invalid_input_never_reaches_editor(source):
    editor = Mock(side_effect=AssertionError("invalid input reached the editor"))
    wrong_build = _read(source).replace(b"0088", b"0089", 1)
    for data in (
        source[:-1],
        source.replace(wav(), wav()[:-1] + b"!"),
        container({**META, "FirmwareVersion": "1.51A"}),
        container(entries=[("TEST", wrong_build), (NAME, wav())]),
        container({**META, "Samples": [ROW]}, entries=[("TEST", b"!"), (NAME, wav()), ("../hidden", b"!")]),
        synthetic(bad_index=True),
        bytearray(source),
    ):
        with pytest.raises(ValueError):
            pack.pack_archive(data, edit=editor)
    editor.assert_not_called()
    with pytest.raises(ValueError):
        pack.pack_archive(source, edit=False)


def test_invalid_editor_output(source):
    with pytest.raises(ValueError, match="size"):
        pack.pack_archive(source, edit=lambda raw, *_: (raw[:-1], {}))
    with pytest.raises(ValueError, match="edit report"):
        pack.pack_archive(source, edit=lambda raw, *_: (raw, None))


def test_valid_zip_with_unexpected_member_change_is_rejected(monkeypatch, source):
    rebuild = pack._rebuild

    def tamper(original, name, payload):
        rebuilt = rebuild(original, name, payload)
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(rebuilt)) as before, zipfile.ZipFile(out, "w") as after:
            for entry in before.infolist():
                data = before.read(entry)
                after.writestr(entry, data[:-1] + b"!" if entry.filename == NAME else data)
        return out.getvalue()

    monkeypatch.setattr(pack, "_rebuild", tamper)
    with pytest.raises(ValueError, match="unrelated member"):
        pack.pack_archive(source, edit=_change)


def test_well_formed_payload_with_wrong_edit_is_rejected(monkeypatch, source):
    monkeypatch.setattr(pack, "_encode", lambda _: _read(source))
    with pytest.raises(ValueError, match="intended expanded image"):
        pack.pack_archive(source, edit=_change)
