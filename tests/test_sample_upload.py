"""Exercise complete transfers in memory. All port access is replaced."""

import json
import struct
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.client import Client
from test_transfer import MANIFEST, kit  # noqa: F401
from upload_device import FakeDigitakt

from digitakt import sample_upload as u
from digitakt import server
from digitakt.upload_codec import sample_data

WRITES = {0x11, 0x40, 0x42, 0x41, 0x19}
FILE = "/incoming/127 MCP TEST"


@pytest.fixture
def device(monkeypatch):
    fake = FakeDigitakt()

    @contextmanager
    def connect(client, timeout):
        fake.reset_sequence()
        peer = client(fake)
        peer.identify()
        yield peer

    out = Mock()
    out.get_ports.return_value = [u.midi.PORT]
    monkeypatch.setattr(u, "_pending", None)
    monkeypatch.setattr(u, "time", SimpleNamespace(monotonic=lambda: 120, sleep=lambda seconds: None))
    monkeypatch.setattr(u.rtmidi, "MidiOut", lambda: out)
    monkeypatch.setattr(u.storage_wire, "_session", connect)
    return fake


def writes(device):
    return [op for op, _ in device.calls if op in WRITES]


def live():
    return u.preview(None, 127, True, True, destination="/incoming")


def submit(report):
    return u.upload(report["confirmation_id"], report["number"], True, True)


def test_diagnostic_preserves_old_sample_and_tracks(device):
    device.files["/kit/other"] = sample_data(b"\x10\x08" * 25)
    device.slots[32] = "/kit/other"
    report = live()
    assert report["occupied_before"] == 1 and not writes(device)
    result = submit(report)
    assert device.slots == {32: "/kit/other", 127: FILE}
    assert result["sent"] and result["assignment"]["content_verified"] and result["preserved_samples"] == 1
    assert writes(device) == [0x11, 0x40, 0x42, 0x42, 0x41, 0x19]
    assert not result["project_saved"]
    assert [args for op, args in device.calls if op == 0x19] == [b"\0/incoming/127 MCP TEST\0\xff\x00\x7f\x01"]
    assert "number_in_use" in live()["blockers"]
    with pytest.raises(ValueError):
        submit(report)


def test_kit_wav_and_alias(device, kit):  # noqa: F811
    device.incoming = True
    device.files["/Alias"] = sample_data(b"\x02\x00" * 48)
    preview = u.preview(MANIFEST, 2, False, True, destination="/incoming")
    result = submit(preview)
    assert device.slots == {2: "/incoming/002 Test"}
    assert result["assignment"]["path"] == "/Alias"
    assert result["assignment"]["content_verified"]
    assert writes(device) == [0x40, 0x42, 0x41, 0x19]
    assert "view_ram_not_empty" in u.preview(MANIFEST, 1, False, True, destination="/incoming")["blockers"]


def test_block_existing_name_or_number(device):
    device.incoming = True
    device.files["/incoming/127 McP Test.WAV"] = sample_data(bytes(2))
    report = live()
    assert "file_exists" in report["blockers"] and "confirmation_id" not in report
    device.files = {"/x": sample_data(bytes(2))}
    device.slots[127] = "/x"
    assert "number_in_use" in live()["blockers"]
    assert not writes(device)


def test_preview_expiry_and_input_changes(device, monkeypatch):
    report = live()
    monkeypatch.setattr(u.time, "monotonic", lambda: 421)
    with pytest.raises(ValueError, match="expired"):
        submit(report)
    report = live()
    device.incoming = True
    with pytest.raises(ValueError, match="changed"):
        submit(report)
    assert not writes(device)


@pytest.mark.parametrize(
    "opcode,output",
    [
        (3, b"abcd"),
        (2, b"0010\x001.52\0"),
        (5, struct.pack(">BQQ", 1, 10, 20)),
        (0x17, None),
    ],
)
def test_preflight_safety(device, opcode, output):
    before = live()
    normal = device.respond

    def mutate(code, args):
        if code != opcode:
            return normal(code, args)
        if output is not None:
            return output
        raw = bytearray(normal(code, args))
        raw[-2:] = b"\0\x7f"
        return bytes(raw)

    device.respond = mutate
    with pytest.raises(ValueError):
        submit(before)
    assert not writes(device)
    if opcode == 0x17:
        assert "diagnostic_number_assigned_to_track" in live()["blockers"]


@pytest.mark.parametrize("op", [0x11, 0x40, 0x42, 0x41, 0x19])
def test_negative_ack_has_no_automatic_retry_or_cleanup(device, op):
    report = live()
    normal = device.respond
    device.respond = lambda code, args: b"\0" if code == op else normal(code, args)
    with pytest.raises(ValueError, match="Changes may remain"):
        submit(report)
    assert writes(device)[-1] == op and writes(device).count(op) == 1
    with pytest.raises(ValueError, match="matching"):
        submit(report)
    assert not device.slots


def test_pcm_mismatch_before_assignment(device):
    report = live()
    normal = device.respond

    def corrupt(code, args):
        reply = normal(code, args)
        if code == 0x41:
            device.files[FILE] = device.files[FILE][:-2] + b"\x55\xaa"
        return reply

    device.respond = corrupt
    with pytest.raises(ValueError, match="PCM on"):
        submit(report)
    assert 0x19 not in writes(device)


def test_ram_changes_before_assignment(device):
    report = live()
    normal = device.respond

    def change(code, args):
        reply = normal(code, args)
        if code == 0x41:
            device.slots[20] = FILE
        return reply

    device.respond = change
    with pytest.raises(ValueError, match="before assignment"):
        submit(report)
    assert 0x19 not in writes(device)


async def test_mcp_two_phase(device):
    async with Client(server.app) as client:

        async def call(tool, **kw):
            r = await client.call_tool(tool, kw)
            assert not r.is_error, r
            return json.loads(r.content[0].text)

        for args in (
            {"number": 127},
            {"number": 1, "diagnostic": True},
            {"number": 127, "diagnostic": True, "request": "true"},
        ):
            assert (await client.call_tool("preview_sample_upload", {**args, "destination": "/incoming"})).is_error
        offline = await call("preview_sample_upload", destination="/incoming", number=127, diagnostic=True)
        assert not offline["sent"] and not device.calls
        live = await call("preview_sample_upload", destination="/incoming", number=127, diagnostic=True, request=True)
        args = {"confirmation_id": live["confirmation_id"], "number": 127}
        assert not (await call("upload_sample", **args))["sent"]
        for diff in ({"number": 1}, {"confirmation_id": "X" * 32}, {"project_confirmed": False}, {"send": "true"}):
            assert (
                await client.call_tool("upload_sample", {**args, "send": True, "project_confirmed": True, **diff})
            ).is_error
        assert not writes(device)
        result = await call("upload_sample", **args, send=True, project_confirmed=True)
        assert result["assignment"]["frames"] == 4800
        assert (await client.call_tool("upload_sample", {**args, "send": True, "project_confirmed": True})).is_error
