import hashlib
import json
import struct
import wave
from contextlib import nullcontext
from unittest.mock import Mock

import mido
import pytest
from mcp.client import Client
from test_patterns import synthetic

from digitakt import server
from digitakt.pattern_builder import wrap_sysex
from digitakt.storage import transfer_samples
from digitakt.transfer import prepare

MANIFEST = "set/Transfer.sha256"
SYX = "Digitakt/Bank A/A01.syx"
RAM = "\n".join(f"F 0B {n:03}" for n in range(1, 128))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def refresh(root):
    paths = sorted(p for p in root.rglob("*") if p.is_file() and p.name != "Transfer.sha256")
    (root / "Transfer.sha256").write_text("".join(f"{digest(p)}  {p.relative_to(root).as_posix()}\n" for p in paths))


@pytest.fixture
def kit(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "set"
    folder = root / "Digitakt"
    (folder / "Bank A").mkdir(parents=True)
    (root / "Mastered").mkdir()
    ram = "VIEW RAM,File,Frames,Duration s,SHA256\n"
    for number in [1, 2]:
        wav = root / "Mastered" / f"{number:03} Test.wav"
        with wave.open(str(wav), "wb") as stream:
            stream.setparams((1, 2, 48000, 0, "NONE", "NONE"))
            stream.writeframes(bytes([number, 0]) * 48)
        ram += f"{number},{wav.name},48,0.001,{digest(wav)}\n"
    (folder / "ViewRAM.csv").write_text(ram)
    raw = synthetic()
    raw[25192 + 160 * 7] = 1
    raw[14708] = 2
    raw[14710:24980] = b"\xff" * (24980 - 14710)
    struct.pack_into(">HH", raw, 24998, 120 * 120, 64)
    (root / SYX).write_bytes(wrap_sysex(raw))
    (folder / "Index.csv").write_text(
        "Song,BANK,PTN,NAME,LEN,BPM,Lock lanes,File,SHA256\n"
        f"1,A,A01,TEST,64,120,1,Bank A/A01.syx,{digest(root / SYX)}\n"
    )
    (folder / "Act 1.csv").write_text(
        "ROW,TRACK NO,TRACK ROW,BANK,PTN,PLAY ONCE,LEN,BPM,ROW MUTE,MUTED TRIG\n1,1,1,A,A01,1,64,120,T1,1\n"
    )
    refresh(root)
    monkeypatch.setenv("DIGITAKT_ROOT", str(root.parent))
    forbidden = Mock(side_effect=AssertionError("device access"))
    for name in ("open_input", "open_output", "get_input_names", "get_output_names"):
        monkeypatch.setattr(mido, name, forbidden)
    yield root
    forbidden.assert_not_called()


def test_remap_in_memory_and_readback(kit):
    before = (kit / SYX).read_bytes()
    observed = [{"number": 2, "file": "001 Test"}, {"number": 1, "file": "002 Test.wav"}]
    plan = prepare(MANIFEST, observed)
    assert plan.changed == ["A01"]
    assert plan.report()["sample_locks"] == 1
    assert (kit / SYX).read_bytes() == before
    assert plan.compare_export("set/" + SYX)["different"] == ["A01"]
    copy = kit.parent / "read.syx"
    target = plan.packets["A01"]
    copy.write_bytes(target)
    assert plan.compare_export(copy.name)["all_packets_equal"]
    copy.write_bytes(target + target)
    with pytest.raises(ValueError, match="duplicate"):
        plan.compare_export(copy.name)
    copy.write_bytes(target[:100])
    with pytest.raises(ValueError, match="complete"):
        plan.compare_export(copy.name)
    extra = wrap_sysex(synthetic(), 1)
    copy.write_bytes(extra)
    result = plan.compare_export(copy.name)
    assert result["unexpected"] == ["A02"] and result["missing"] == ["A01"]
    assert not result["all_packets_equal"]


@pytest.mark.parametrize(
    ("filename", "old", "new", "error"),
    [
        ("Index.csv", "64,120", "32,120", "LEN"),
        ("Index.csv", ",TEST,", ",BAD,", "name"),
        ("Index.csv", "Bank A/", "../", "misaddressed"),
        ("Act 1.csv", ",T1,1", ",T1,2", "MUTED TRIG"),
        ("Act 1.csv", "64,120", "64,90", "BPM"),
    ],
)
def test_consistency_even_if_rehashed(kit, filename, old, new, error):
    path = kit / "Digitakt" / filename
    path.write_text(path.read_text().replace(old, new))
    refresh(kit)
    with pytest.raises(ValueError, match=error):
        prepare(MANIFEST)


def test_incomplete_or_duplicate_manifest(kit):
    sha = kit / "Transfer.sha256"
    original = sha.read_text()
    sha.write_text(original + original)
    with pytest.raises(ValueError, match="Duplicate"):
        prepare(MANIFEST)
    sha.write_text(original.replace(SYX, "unrelated"))
    with pytest.raises(ValueError, match="mismatched"):
        prepare(MANIFEST)
    sha.write_text(original + f"{'0' * 64}  Digitakt/Bank B/B01.syx\n")
    with pytest.raises(ValueError, match="Unaccounted"):
        prepare(MANIFEST)
    sha.write_text(original + f"{'0' * 64}  ../secret\n")
    with pytest.raises(ValueError, match="invalid path"):
        prepare(MANIFEST)


def test_mixed_snapshot(kit, monkeypatch):
    from digitakt import transfer

    check = transfer.check_songs

    def rebuild(*args, **kwargs):
        tables = check(*args, **kwargs)
        (kit / "Transfer.sha256").write_text("")
        return tables

    monkeypatch.setattr(transfer, "check_songs", rebuild)
    with pytest.raises(ValueError, match="changed during validation"):
        prepare(MANIFEST)


def test_audio_steps_match_locks_and_levels(kit):
    song = kit / "Song" / "Full"
    song.mkdir(parents=True)
    sheet = song / "AudioSteps.csv"
    header = "PTN,Track,STEP,VIEW RAM,Sample Lock,DEL,REV\n"
    row = "A01,T8,64,002 Test,1,0,0\n"
    sheet.write_text(header + row)
    refresh(kit)
    assert prepare(MANIFEST).report()["audio_steps_checked"] == 1
    for bad in ["", row + row, row.replace("002", "001"), row.replace("1,0,0", "1,0,8")]:
        sheet.write_text(header + bad)
        refresh(kit)
        with pytest.raises(ValueError, match="AudioSteps"):
            prepare(MANIFEST)


@pytest.mark.parametrize("failure", ["readback", "wrong_path", "occupied", "source", "timeout"])
def test_abort_sample_upload(kit, failure):
    p = prepare(MANIFEST)
    written = []

    def ram():
        if not written:
            return RAM
        path = "/incoming/001 Test" if failure != "wrong_path" else "/else/001 Test"
        return RAM.replace("0B 001", f"96B 001 {path}")

    def upload(step, data):
        written.append(data)
        if failure == "timeout":
            raise TimeoutError("no response")

    def download(number):
        assert number == 1
        data = written[0]
        if failure == "readback":
            return data[:-1] + bytes([data[-1] ^ 1])
        return data

    if failure == "source":
        (kit / "Mastered" / "001 Test.wav").write_bytes(b"replaced")

    def incoming():
        return "F 96B abcd1234 002 Test" if written and failure == "occupied" else ""

    with pytest.raises(ValueError, match="Stopped at"):
        transfer_samples(
            p.samples,
            p.audio_dir,
            destination="/incoming",
            ram=ram,
            incoming=incoming,
            upload=upload,
            download=download,
        )
    assert len(written) == (0 if failure == "source" else 1)


def test_no_outside_access(kit, monkeypatch):
    real = kit / "Digitakt" / "Bank A"
    outside = kit.parent / "other"
    real.rename(outside)
    real.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="regular local file"):
        prepare(MANIFEST)
    monkeypatch.delenv("DIGITAKT_ROOT")
    with pytest.raises(ValueError, match="DIGITAKT_ROOT"):
        prepare(MANIFEST)


async def test_mcp_offline_end_to_end(kit):
    before = {p: digest(p) for p in kit.rglob("*") if p.is_file()}
    async with Client(server.app) as client:

        async def call(name, **args):
            r = await client.call_tool(name, args)
            assert not r.is_error, r
            return json.loads(r.content[0].text)

        report = await call("prepare_transfer", manifest=MANIFEST, simulate=True, readback="set/" + SYX)
        assert not report["sent"] and not report["device_verified"]
        assert report["pattern_simulation"]["confirmed"] == 1
        assert report["sample_simulation"]["confirmed"] == 2
        assert report["export_comparison"]["all_packets_equal"]
        assert report["steps"] == 64 and report["view_ram"] == "planned_only"
        assert report["unused_samples"] == []
        assert report["fx_send_locks"] == {"delay": 0, "reverb": 0}
        assert report["order"] == ["A01"]
        preview = await call(
            "plan_sample_upload", destination="/incoming", manifest=MANIFEST, ram_listing=RAM, incoming_listing=""
        )
        assert not preview["sent"] and len(preview["queue"]) == 2
        report = await call(
            "prepare_transfer",
            manifest=MANIFEST,
            ram_listing=RAM.replace("0B 001", "38KiB 001 /incoming/002 Test").replace(
                "0B 002", "39KiB 002 /incoming/001 Test"
            ),
        )
        assert report["view_ram"] == "supplied_names_only" and report["remapped_patterns"] == ["A01"]
        sends = await call("inspect_pattern_fx", path="set/" + SYX, pattern="A01")
        assert sends["tracks"]["T8"]["delay"]["value"] == 0
        fx = await call("preview_fx", channel=9, values={"delay_time": 23, "reverb_decay": 43})
        assert fx["sent"] is False and len(fx["messages"]) == 8
        for args in ({"view_ram": []}, {"simulate": "false"}, {"view_ram": [], "ram_listing": RAM}):
            assert (await client.call_tool("prepare_transfer", {"manifest": MANIFEST, **args})).is_error
    assert {p: digest(p) for p in kit.rglob("*") if p.is_file()} == before


async def test_inventory_and_audio_from_mcp(kit, monkeypatch):
    reader = Mock()
    get_reader = Mock(side_effect=lambda **kwargs: nullcontext(reader))
    monkeypatch.setattr(server, "open_reader", get_reader)
    reader.version.return_value = b"0089\x001.51A\0"
    audio = struct.pack(">BBHII", 0, 0, 0, 96, 48000) + bytes(52) + b"\x00\x01" * 48
    assignments = {2: 1, 7: 2}
    memory = b"".join(
        struct.pack(">IIHB", assignments.get(n, 0), len(audio) if n in assignments else 0, n, 0) for n in range(1, 128)
    )
    reader.ram.return_value = struct.pack(">I", 127) + memory + struct.pack(">I", 8) + bytes(80)
    reader.directory.side_effect = {
        b"/\0": bytes(9) + b"Dincoming\0",
        b"/incoming\0": b"".join(struct.pack(">IIB", n, len(audio), 0) + f"F{n:03} Test\0".encode() for n in [1, 2]),
    }.__getitem__
    reader.sample_path.side_effect = lambda h, s: struct.pack(">BII", 1, s, h) + f"/incoming/{h:03} Test\0".encode()
    reader.open_sample.return_value = struct.pack(">BII", 1, 7, len(audio))
    reader.read_block.return_value = struct.pack(">BIIII", 1, 7, len(audio), 0, len(audio)) + audio
    reader.close_sample.return_value = struct.pack(">II", 7, len(audio))
    async with Client(server.app) as client:

        async def call(name, **args):
            reply = await client.call_tool(name, args)
            assert not reply.is_error, reply
            return json.loads(reply.content[0].text)

        for name, args in [("read_view_ram", {}), ("list_drive", {}), ("verify_sample", {"ram_number": 2})]:
            assert not (await call(name, **args))["requested"]
            assert (await client.call_tool(name, {**args, "request": "true"})).is_error
        for args in [
            {},
            {"path": "/x", "ram_number": 7},
            {"path": "/../x"},
            {"number": 2, "path": "/x"},
            {"ram_number": 0},
            {"ram_number": True},
            {"manifest": MANIFEST, "number": 3, "ram_number": 2},
        ]:
            assert (await client.call_tool("verify_sample", {**args, "request": True})).is_error
        assert (await client.call_tool("read_view_ram", {"manifest": "bad", "request": True})).is_error
        get_reader.assert_not_called()
        ram = await call("read_view_ram", request=True, manifest=MANIFEST, destination="/incoming")
        assert ram["comparison"]["mapping_by_name"] == {"1": 2, "2": 7}
        assert ram["comparison"]["mapping_by_hash_size"] == {"1": 2, "2": 7}
        assert ram["comparison"]["incoming_conflicts"] == [1, 2]
        assert not ram["content_verified"]
        report = await call("prepare_transfer", view_ram=ram["view_ram"], manifest=MANIFEST)
        assert report["remapped_patterns"] == ["A01"]
        directory = await call("list_drive", path="/incoming", request=True, resolve_names=True)
        path = directory["entries"][0]["resolved_path"]
        reader.open_sample.assert_not_called()
        reader.sample_path.reset_mock()
        actual = await call("verify_sample", ram_number=2, request=True, manifest=MANIFEST, number=1)
        reader.sample_path.assert_called_once_with(1, len(audio))
        assert actual["content_verified"] and actual["path"] == path
        assert actual["frames"] == 48 and actual["pcm_sha256"] == hashlib.sha256(b"\x01\x00" * 48).hexdigest()
        other = await call("verify_sample", path=path, request=True, manifest=MANIFEST, number=2)
        assert other["compared"] and not other["content_verified"]
        bare = await call("verify_sample", path=path, request=True)
        assert not bare["compared"] and not bare["content_verified"]
        assert (await client.call_tool("verify_sample", {"request": True, "ram_number": 1})).is_error
        reader.sample_path.side_effect = lambda h, s: struct.pack(">BII", 1, s, h) + f"/Other/{h:03} Alias\0".encode()
        alias = (await call("read_view_ram", request=True, manifest=MANIFEST, destination="/incoming"))["comparison"]
        assert alias["mapping_by_name"] is None
        assert alias["mapping_by_hash_size"] == {"1": 2, "2": 7}
        assert not alias["content_verified"]
        reader.sample_path.side_effect = lambda h, s: struct.pack(">BII", 1, s, h) + f"/Bad/{3 - h:03} Test\0".encode()
        conflict = (await call("read_view_ram", request=True, manifest=MANIFEST, destination="/incoming"))["comparison"]
        assert conflict["mapping_disagreement"] and not conflict["content_verified"]
        reader.sample_path.side_effect = lambda h, s: (
            struct.pack(">BII", 1, s, h) + f"/Other/{h:03} Test.WAV\0".encode()
        )
        reader.directory.side_effect = {
            b"/\0": bytes(9) + b"Dincoming\0",
            b"/incoming\0": struct.pack(">IIB", 23, len(audio), 0) + b"F001 Test.WAV\0",
        }.__getitem__
        partial = (await call("read_view_ram", request=True, manifest=MANIFEST, destination="/incoming"))["comparison"]
        assert partial["mapping_by_name"] == {"1": 2, "2": 7}
        assert partial["mapping_by_hash_size"] is None and partial["mapping_disagreement"] is True
        reader.directory.side_effect = {b"/\0": b""}.__getitem__
        absent = (await call("read_view_ram", request=True, manifest=MANIFEST, destination="/incoming"))["comparison"]
        assert absent["incoming"] == "absent" and absent["mapping_disagreement"] is None
