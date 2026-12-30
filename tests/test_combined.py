import hashlib
import json
import zipfile
from unittest.mock import MagicMock

import mido
import pytest
from mcp.client import Client
from test_patterns import synthetic

from digitakt import server
from digitakt.pattern_builder import wrap_sysex


@pytest.fixture
def ports(monkeypatch):
    src, dst = MagicMock(), MagicMock()
    for name in ("get_input_names", "get_output_names"):
        monkeypatch.setattr(mido, name, lambda: [server.PORT])
    monkeypatch.setattr(server.midi, "input_port", src)
    monkeypatch.setattr(mido, "open_output", dst)
    return src, dst


async def test_batch(ports):
    _, dst = ports
    args = {"channel": 8, "values": {"frequency": 0, "amp_pan": 64}}
    async with Client(server.app) as client:
        preview = await client.call_tool("set_parameters", args)
        assert json.loads(preview.content[0].text) == {"sent": False, "messages": ["B7 4A 00", "B7 0A 40"]}
        for bad in [
            {"channel": 0},
            {"values": {"mute": 0, "pan": 128}},
            {"values": {"bad": 1}},
            {"values": {"pan": 1, "amp_pan": 2}},
            {"send": "false"},
            {"values": {}},
        ]:
            reply = await client.call_tool("set_parameters", {**args, "send": True, **bad})
            assert reply.is_error
        dst.assert_not_called()
        result = await client.call_tool("set_parameters", {**args, "send": True})
        assert json.loads(result.content[0].text)["sent"]
        assert [c.args[0].hex() for c in dst.return_value.__enter__.return_value.send.call_args_list] == [
            "B7 4A 00",
            "B7 0A 40",
        ]


def test_identify(ports):
    src, dst = ports
    reply = mido.Message("sysex", data=[126, 0, 6, 2, 0, 32, 60, 1, 1, 1, 1, 1, 1, 1, 1])
    src.return_value.__enter__.return_value.poll.side_effect = [mido.Message("clock"), reply]
    assert json.loads(server.identify())["reply"] == reply.hex()
    dst.return_value.__enter__.return_value.send.assert_called_once_with(mido.Message("sysex", data=[126, 127, 6, 1]))


def test_live_request(ports):
    src, dst = ports
    assert not json.loads(server.read_pattern("H16"))["requested"]
    dst.assert_not_called()
    packet = bytes(wrap_sysex(synthetic(), 127))
    src.return_value.__enter__.return_value.poll.return_value = mido.Message.from_bytes(packet)
    report = json.loads(server.read_pattern("H16", True))
    assert report["name"] == "TEST" and report["packet_sha256"] == hashlib.sha256(packet).hexdigest()
    dst.return_value.__enter__.return_value.send.assert_called_once_with(
        mido.Message("sysex", data=[0, 32, 60, 10, 0, 96, 1, 1, 127, 0, 0, 0, 5])
    )
    with pytest.raises(ValueError, match="Unexpected response"):
        server.read_pattern("A01", True)


def test_local_files(tmp_path, monkeypatch, ports):
    root = tmp_path / "local"
    root.mkdir()
    data = wrap_sysex(synthetic(), 0) + wrap_sysex(synthetic(), 17)
    (root / "bank.syx").write_bytes(data)
    (tmp_path / "outside.syx").write_bytes(data)
    (root / "link.syx").symlink_to(tmp_path / "outside.syx")
    monkeypatch.setenv("DIGITAKT_ROOT", str(root))
    for bad in ("link.syx", "../outside.syx"):
        with pytest.raises(ValueError):
            server.sample_usage(bad)
    assert json.loads(server.inspect_pattern("bank.syx", "B02"))["bank"] == "B"
    assert json.loads(server.sample_usage("bank.syx"))["015"] == {"A01 T8": ["64"], "B02 T8": ["64"]}
    for p in ports:
        p.assert_not_called()


def test_manifest(tmp_path, monkeypatch):
    manifest = {
        "FirmwareVersion": "1.51A",
        "Payload": "kit",
        "Samples": [{"FileName": "test.wav", "FileSize": 123, "Hash": 456}],
    }
    with zipfile.ZipFile(tmp_path / "kit.dtprj", "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("kit", b"data")
    monkeypatch.setenv("DIGITAKT_ROOT", str(tmp_path))
    result = json.loads(server.project_samples("kit.dtprj"))
    assert result["samples"] == [{"filename": "test.wav", "size": 123, "hash": 456}]
    assert "payload" not in result
