"""Offline MCP archive previews, matching writes, path bounds and contention."""

import hashlib
import json
import os

import pytest
from mcp.client import Client
from test_archive_edit import make_inputs
from test_project_archive import META, container
from test_transfer import MANIFEST, kit  # noqa: F401

from digitakt import archive_files, archive_pack, server
from digitakt.project_archive import audit_archive


async def test_mcp_archive_preview_build_and_recheck(kit):  # noqa: F811
    raw, samples, waves = make_inputs(kit)
    rows = [{"FileName": s["filename"], "Hash": s["hash"], "FileSize": s["size"]} for s in samples]
    data = container({**META, "Samples": rows}, [("TEST", archive_pack._encode(raw)), *waves.items()])
    original = kit.parent / "Original.dtprj"
    original.write_bytes(data)
    output = kit.parent / "Remix.dtprj"
    args = {
        "source": original.name,
        "output": output.name,
        "manifest": MANIFEST,
        "patterns": ["A01"],
        "shared_fx": {"A01": {"reverb_mix": 73, "delay_pingpong": 1}},
    }
    async with Client(server.app) as client:
        preview = json.loads((await client.call_tool("preview_project_archive", args)).content[0].text)
        assert not preview["written"] and not output.exists()
        assert preview["edits"]["changed_patterns"] == ["A01"]
        assert preview["edits"]["song_mode"]["manifest_rows_not_written"] == 1
        assert preview["expanded_bytes_verified"] and not preview["transfer_import_verified"]
        assert [x["number"] for x in preview["edits"]["checked_samples"]] == [1, 2]
        args["preview_sha256"] = preview["preview_sha256"]
        result = await client.call_tool("build_project_archive", args)
        assert result.is_error and not output.exists()
        args["write"] = True
        args["shared_fx"]["A01"] = {"delay_pingpong": 1, "reverb_mix": 73}
        report = json.loads((await client.call_tool("build_project_archive", args)).content[0].text)
        assert report == {**preview, "written": True}
        assert original.read_bytes() == data
        assert hashlib.sha256(output.read_bytes()).hexdigest() == preview["archive_sha256"]
        assert audit_archive(output, decode_project=True)["project"]["pattern_kit_pairs"] == 128
        result = await client.call_tool("build_project_archive", args)
        assert result.is_error


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("DIGITAKT_ROOT", str(tmp_path))
    (tmp_path / "in.dtprj").write_bytes(b"synthetic")
    return tmp_path


@pytest.mark.parametrize(
    "output",
    [
        "in.dtprj",
        "../out.dtprj",
        "/out.dtprj",
        "out.wav",
        "file:stream.dtprj",
        "folder\\out.dtprj",
        "x/../out.dtprj",
        ".dtprj",
        "fake/./out.dtprj",
        "bad\x00name.dtprj",
    ],
)
def test_bad_output(local, output):
    with pytest.raises(ValueError):
        archive_files.assemble("in.dtprj", output)
    assert (local / "in.dtprj").read_bytes() == b"synthetic"


def test_reject_links_or_implicit_root(local, monkeypatch):
    (local / "link").symlink_to(local)
    (local / "file.dtprj").symlink_to(local / "missing.dtprj")
    for out in ["link/out.dtprj", "file.dtprj"]:
        with pytest.raises(ValueError, match="(S|s)ymlink"):
            archive_files.assemble("in.dtprj", out)
    with pytest.raises(ValueError, match="manifest"):
        archive_files.assemble("in.dtprj", "out.dtprj", patterns=["A01"])
    monkeypatch.delenv("DIGITAKT_ROOT")
    with pytest.raises(ValueError, match="DIGITAKT_ROOT"):
        archive_files.assemble("in.dtprj", "out.dtprj")


def test_previews_pin_source_and_destination(local, monkeypatch):
    def pack(source, *, edit):
        assert edit is None
        return b"done", {
            "source_sha256": hashlib.sha256(source).hexdigest(),
            "archive_sha256": hashlib.sha256(b"done").hexdigest(),
            "archive_bytes": 4,
            "sample_count": 0,
            "project": {"build": "0088"},
            "edits": {},
            "warnings": [],
            "archive_contents_verified": True,
            "expanded_bytes_verified": True,
            "payload_changed": False,
        }

    monkeypatch.setattr(archive_pack, "pack_archive", pack)
    preview = archive_files.assemble("in.dtprj", "out.dtprj")["preview_sha256"]
    with pytest.raises(ValueError, match="Preview again"):
        archive_files.assemble("in.dtprj", "other.dtprj", preview_sha256=preview)
    (local / "in.dtprj").write_bytes(b"new")
    with pytest.raises(ValueError, match="Preview again"):
        archive_files.assemble("in.dtprj", "out.dtprj", preview_sha256=preview)
    assert {p.name for p in local.iterdir()} == {"in.dtprj"}


def test_parallel_writer_wins_without_clobber(local, monkeypatch):
    link = os.link

    def race(source, target, **kwargs):
        (local / "out.dtprj").write_bytes(b"other writer")
        link(source, target, **kwargs)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(FileExistsError):
        archive_files._publish(local / "out.dtprj", b"mine")
    assert (local / "out.dtprj").read_bytes() == b"other writer"
    assert not list(local.glob(".digitakt-*"))
