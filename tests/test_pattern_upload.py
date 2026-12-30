"""Pattern transfers against a synthetic Mk1 storage peer and in-memory pattern bank."""

import hashlib
import json
from contextlib import nullcontext
from unittest.mock import Mock

import mido
import pytest
from mcp.client import Client
from test_pattern_queue import frame
from test_transfer import MANIFEST, digest, kit  # noqa: F401

from digitakt import pattern_builder as pb
from digitakt import pattern_upload as upload
from digitakt import server
from digitakt.patterns import decode_pattern
from digitakt.projects import pattern_packets
from digitakt.storage_wire import Reader
from digitakt.upload_codec import sample_data
from digitakt.virtual_storage import VirtualDigitakt


class Bank(Reader):
    def __init__(self):
        self.peer = VirtualDigitakt()
        super().__init__(self.peer)
        self.identify()
        for i in [1, 2]:
            path = f"/Test{i}"
            self.peer.files[path] = sample_data(bytes([i, 0]) * 48)
            self.peer.slots[i] = path
        self.patterns = {"A01": frame("A01"), "A02": pb.wrap_sysex(pb._get_v9_blank_template(), 1), "A03": frame("A03")}
        self.writes = []
        self.idle = Mock()

    def read(self, address):
        return self.patterns[address]

    def write(self, address, packet):
        self.writes.append(address)
        self.patterns[address] = packet


@pytest.fixture
def bank(kit, monkeypatch):  # noqa: F811
    memory = Bank()
    memory.root = kit.parent
    memory.plan = upload.prepare(MANIFEST)
    memory.plan.packets.update({p: frame(p, changed=True) for p in ("A02", "A03")})
    monkeypatch.setattr(upload, "_pending", None)
    monkeypatch.setattr(upload, "_session", lambda plan: nullcontext(memory))
    monkeypatch.setattr(upload, "prepare", lambda manifest: memory.plan)
    return memory


def live(*patterns, **kwargs):
    return upload.preview(MANIFEST, list(patterns), request=True, **kwargs)


def send(report):
    return upload.upload(report["confirmation_id"], send=True, project_confirmed=True)


def test_offline_never_opens_ports_or_writes(kit, monkeypatch):  # noqa: F811
    monkeypatch.setattr(upload, "_session", lambda plan: pytest.fail("unexpected MIDI"))
    report = upload.preview(MANIFEST, ["A01"])
    assert report["mode"] == "offline" and not report["sent"] and "confirmation_id" not in report
    assert not (kit.parent / "work").exists()


@pytest.mark.parametrize(
    "selection",
    [[], "A01", ["A01"] * 17, ["A16", "B01"], ["A01", "A03"], ["A03", "A02"], ["A02", "A02"], ["H16"], ["A00"]],
)
def test_bad_address_before_device_access(bank, selection, monkeypatch):
    monkeypatch.setattr(upload, "_session", lambda plan: pytest.fail("unexpected MIDI"))
    with pytest.raises(ValueError):
        upload.preview(MANIFEST, selection, request=True)


def test_pilot_then_bank_backup_exact_and_skip_identical(bank):
    for patterns in (["A02"], ["A01", "A02"]):
        with pytest.raises(ValueError, match="A01 alone"):
            live(*patterns)
    baseline = bank.patterns.copy()
    report = live("A01")
    assert report["verified_samples"] == 2 and report["pending"] == ["A01"]
    assert not (bank.root / "work").exists() and not bank.writes
    first = send(report)
    assert first["sent"] and first["confirmed"] == ["A01"] and not first["project_saved"]
    assert pattern_packets(first["backup"]) == [baseline["A01"]]
    report = live("A01", "A02", "A03")
    assert report["skipped"] == ["A01"] and report["pending"] == ["A02", "A03"]
    second = send(report)
    assert second["confirmed"] == ["A02", "A03"] and second["skipped"] == ["A01"]
    assert pattern_packets(second["backup"]) == [baseline["A02"], baseline["A03"]]
    assert digest(bank.root / second["backup"]) == second["backup_sha256"]
    assert bank.patterns == bank.plan.packets and bank.writes == ["A01", "A02", "A03"]
    assert "confirmation_id" not in live("A01", "A02", "A03")
    assert bank.peer.counts[0x30] == 10  # two actual PCM reads per successful live preview / upload
    assert bank.peer.counts[0x40] == bank.peer.counts[0x19] == 0


def test_fx_bound_to_preview(bank):
    fx = {"A01": {"delay_time": 23}}
    report = live("A01", shared_fx=fx)
    fx["A01"]["delay_time"] = 42
    send(report)
    raw, _, _ = decode_pattern(bank.read("A01"))
    assert raw[0x672A] == 23
    assert bank.read("A01") != bank.plan.packets["A01"]
    with pytest.raises(ValueError, match="A01 alone"):
        live("A02")
    assert live("A02", shared_fx={"A01": {"delay_time": 23}})["pending"] == ["A02"]


def test_token_and_literal_confirmations(bank, monkeypatch):
    with pytest.raises(ValueError):
        upload.preview(MANIFEST, ["A01"], request=1)
    report = live("A01")
    token = report["confirmation_id"]
    assert not upload.upload(token)["sent"]
    for args in ({"send": True}, {"send": True, "project_confirmed": 1}, {"send": 1, "project_confirmed": True}):
        with pytest.raises(ValueError):
            upload.upload(token, **args)
    with pytest.raises(ValueError, match="matching"):
        upload.upload("wrong", project_confirmed=True, send=True)
    monkeypatch.setattr(upload.time, "monotonic", lambda: upload._pending.expires)
    with pytest.raises(ValueError, match="expired"):
        send(report)
    assert not bank.writes


@pytest.mark.parametrize("change", ["device", "firmware", "manifest", "extra", "missing", "pcm", "occupied", "altered"])
def test_mismatch_refuses_all_writes_and_invalidates_token(bank, change):
    report = live("A01")
    if change == "device":
        bank.device_id = lambda: b"abcd"
    elif change == "firmware":
        bank.version = lambda: b"0089\x001.52\0"
    elif change == "manifest":
        bank.plan.manifest_sha256 = "changed"
    elif change == "extra":
        bank.peer.slots[3] = "/Test2"
    elif change == "missing":
        del bank.peer.slots[2]
    elif change == "pcm":
        bank.peer.files["/Test2"] = sample_data(b"\x01\0" * 48)
    elif change == "occupied":
        bank.patterns["A01"] = frame("A01", changed=True)
    else:
        raw = pb._get_v9_blank_template()
        raw[25202] ^= 1
        bank.patterns["A01"] = pb.wrap_sysex(raw, 0)
    with pytest.raises(ValueError):
        send(report)
    with pytest.raises(ValueError, match="matching"):
        send(report)
    assert not (bank.root / "work").exists() and not bank.writes


def test_incorrect_pcm_without_metadata_drift_is_blocked(bank):
    bank.peer.files["/Test2"] = sample_data(b"\x03\0" * 48)
    with pytest.raises(ValueError, match="002.*PCM"):
        live("A01")
    assert not bank.writes


def test_backup_refuses_symlink_and_existing_file(bank, monkeypatch):
    work = bank.root / "work"
    work.symlink_to(bank.root / "set", target_is_directory=True)
    with pytest.raises(OSError):
        send(live("A01"))
    work.unlink()
    monkeypatch.setattr(upload.secrets, "token_hex", lambda _: "fixed")
    folder = work / "digitakt-backups"
    folder.mkdir(parents=True)
    name = folder / "A01-A01-fixed.syx"
    name.write_bytes(b"preserve")
    with pytest.raises(FileExistsError):
        send(live("A01"))
    assert not bank.writes and name.read_bytes() == b"preserve"


def test_recheck_just_before_write(bank):
    bank.idle.side_effect = lambda: bank.patterns.update(A01=bank.plan.packets["A01"])
    with pytest.raises(ValueError, match="Backup: .*Destination changed"):
        send(live("A01"))
    assert not bank.writes


def test_stop_after_first_bad_readback_no_retry_and_all_backups(bank):
    bank.patterns["A01"] = bank.plan.packets["A01"]
    bank.write = lambda address, packet: bank.writes.append(address)
    report = live("A02", "A03")
    with pytest.raises(ValueError, match="No automatic retry.*Backup: .*A02: readback"):
        send(report)
    assert bank.writes == ["A02"]
    (backup,) = (bank.root / "work/digitakt-backups").glob("*.syx")
    assert backup.read_bytes() == bank.read("A02") + bank.read("A03")
    with pytest.raises(ValueError, match="matching"):
        send(report)


def test_wire_rejects_transport_and_unexpected_sysex():
    source, dst = Mock(), Mock()
    device = upload._Device(source, dst, 30)
    for message in ("start", "continue", "note_on", "control_change", "sysex"):
        source.poll.return_value = mido.Message(message)
        with pytest.raises(ValueError, match="Unexpected"):
            device.idle()
    dst.send.assert_not_called()


def test_observed_second_blank_variant_is_backed_up_unmodified(bank):
    raw = pb._get_v9_blank_template()
    raw[26462:26467:4] = b"\x64\x64"
    original = bank.patterns["A01"] = pb.wrap_sysex(raw)
    report = send(live("A01"))
    assert (bank.root / report["backup"]).read_bytes() == original


@pytest.mark.parametrize("offset", [24999, 25192, 0x672A, 25088 + 1424, 26462, 26466])
def test_silent_custom_pattern_is_protected(bank, offset):
    raw = pb._get_v9_blank_template()
    raw[offset] ^= 1
    bank.patterns["A01"] = pb.wrap_sysex(raw)
    with pytest.raises(ValueError, match="occupied"):
        live("A01")
    assert not bank.writes


def test_named_kit_on_empty_sequencer_is_protected(bank):
    raw = pb._get_v9_blank_template()
    raw[25092:25096] = b"MINE"
    bank.patterns["A01"] = pb.wrap_sysex(raw, 0)
    with pytest.raises(ValueError, match="occupied"):
        live("A01")
    assert not bank.writes


def template_raw():
    raw = pb._get_v9_blank_template()
    raw[26613], raw[26658], raw[26721] = 241, 1, 1
    return raw


@pytest.mark.parametrize("level", [0, 100])
def test_template_requires_full_original_packet_and_preserves_backup(bank, level):
    raw = template_raw()
    raw[26462] = raw[26466] = level
    original = bank.patterns["A01"] = pb.wrap_sysex(raw)
    expected = hashlib.sha256(original).hexdigest()
    assert not upload.is_empty_pattern(original, "A01")
    assert upload.is_empty_pattern(original, "A01", expected)
    assert not upload.is_empty_pattern(original, "A02", expected)
    assert not upload.is_empty_pattern(original[:10], "A01", expected)
    for wrong in (None, "0" * 64, hashlib.sha256(raw).hexdigest()):
        with pytest.raises(ValueError, match="occupied"):
            live("A01", template_a01_sha256=wrong)
    assert not bank.writes
    report = live("A01", template_a01_sha256=expected)
    assert report["pending"] == ["A01"] and report["baseline_sha256"] == {"A01": expected}
    result = send(report)
    assert result["confirmed"] == bank.writes == ["A01"]
    assert (bank.root / result["backup"]).read_bytes() == original
    assert result["backup_sha256"] == expected
    assert "confirmation_id" not in live("A01")
    with pytest.raises(ValueError, match="occupied"):
        live("A01", template_a01_sha256=expected)


@pytest.mark.parametrize("offset", [5, 24980, 25008, 25192, 0x672A, 26462, 26613, 26658, 26721, 26722])
def test_template_digest_alone_never_allows_other_fields(bank, offset):
    raw = template_raw()
    raw[offset] ^= 1
    packet = bank.patterns["A01"] = pb.wrap_sysex(raw)
    expected = hashlib.sha256(packet).hexdigest()
    with pytest.raises(ValueError, match="occupied"):
        live("A01", template_a01_sha256=expected)
    assert not bank.writes and not (bank.root / "work").exists()


def test_template_rejects_even_default_kit_label_and_other_addresses(bank):
    raw = template_raw()
    raw[25092:25097] = b"KIT 1"
    packet = pb.wrap_sysex(raw)
    assert not upload.is_empty_pattern(packet, "A01", hashlib.sha256(packet).hexdigest())
    packet = pb.wrap_sysex(template_raw(), 1)
    assert not upload.is_empty_pattern(packet, "A02", hashlib.sha256(packet).hexdigest())
    with pytest.raises(ValueError, match="occupied"):
        live("A01", template_a01_sha256=hashlib.sha256(bank.read("A01")).hexdigest())


def test_template_invalid_scope_or_digest_rejected_before_ports(bank, monkeypatch):
    monkeypatch.setattr(upload, "_session", lambda plan: pytest.fail("unexpected MIDI"))
    valid = "a" * 64
    for malformed in (False, 1, b"a" * 64, "", valid.upper(), valid[1:], valid + "a", valid + "\n", "z" * 64):
        with pytest.raises(ValueError, match="lowercase"):
            live("A01", template_a01_sha256=malformed)
    for selection in (["A02"], ["A01", "A02"]):
        with pytest.raises(ValueError, match="A01 alone"):
            live(*selection, template_a01_sha256=valid)
    del bank.plan.packets["A01"]
    with pytest.raises(ValueError, match="A01 alone"):
        live("A02", template_a01_sha256=valid)


def test_template_digest_checked_again_before_backup(bank):
    raw = template_raw()
    original = bank.patterns["A01"] = pb.wrap_sysex(raw)
    report = live("A01", template_a01_sha256=hashlib.sha256(original).hexdigest())
    raw[26462] = raw[26466] = 100
    bank.patterns["A01"] = pb.wrap_sysex(raw)
    with pytest.raises(ValueError, match="occupied"):
        send(report)
    assert not bank.writes and not (bank.root / "work").exists()


async def test_mcp_template_preflight(bank):
    packet = bank.patterns["A01"] = pb.wrap_sysex(template_raw())
    expected = hashlib.sha256(packet).hexdigest()
    options = {"manifest": MANIFEST, "patterns": ["A01"], "request": True}
    async with Client(server.app) as client:
        for wrong in (None, "0" * 64, "A" * 64, "short", 123):
            reply = await client.call_tool("preview_pattern_upload", options | {"template_a01_sha256": wrong})
            assert reply.is_error
        reply = await client.call_tool("preview_pattern_upload", options | {"template_a01_sha256": expected})
        assert not reply.is_error
        result = json.loads(reply.content[0].text)
        assert result["baseline_sha256"] == {"A01": expected} and result["confirmation_id"]
    assert not bank.writes


def test_mocked_single_packet_exchange_has_no_transport(monkeypatch):
    source, dst = Mock(), Mock()
    packet = frame("H16", changed=True)
    source.poll.return_value = mido.Message.from_bytes(packet)
    device = upload._Device(source, dst, 30)
    monkeypatch.setattr(device, "idle", Mock())
    assert device.read("H16") == packet
    device.write("H16", packet)
    request, write = [bytes(call.args[0].bytes()) for call in dst.send.call_args_list]
    assert request == bytes.fromhex("F0 00 20 3C 0A 00 60 01 01 7F 00 00 00 05 F7")
    assert write == packet
    device.idle.assert_called_once_with(4.6)


def test_no_clock_blocks_before_query(monkeypatch):
    source, dst = Mock(), Mock()
    device = upload._Device(source, dst, 30)
    monkeypatch.setattr(upload.time, "monotonic", Mock(side_effect=[1.0, 3.0]))
    with pytest.raises(ValueError, match="CLOCK SEND"):
        device.idle()
    dst.send.assert_not_called()


def test_ram_changes_after_first_packet_abort_rest_of_bank(bank):
    bank.patterns["A01"] = bank.plan.packets["A01"]
    write = bank.write

    def change(address, packet):
        write(address, packet)
        del bank.peer.slots[2]

    bank.write = change
    with pytest.raises(ValueError, match="Read back .*A02.*A03: write.*VIEW RAM"):
        send(live("A02", "A03"))
    assert bank.writes == ["A02"]


def test_slow_pcm_recheck_uses_separate_bounded_deadline(bank, monkeypatch):
    report = live("A01")
    clock = Mock()
    expires = upload._pending.expires
    clock.monotonic.side_effect = [expires - 1, expires, expires + 301]
    monkeypatch.setattr(upload, "time", clock)
    assert send(report)["confirmed"] == ["A01"]


def test_recheck_timeout_stops_before_backup(bank, monkeypatch):
    report = live("A01")
    clock = Mock()
    expires = upload._pending.expires
    clock.monotonic.side_effect = [expires - 1, expires, expires + upload._timeout(bank.plan)]
    monkeypatch.setattr(upload, "time", clock)
    with pytest.raises(ValueError, match="recheck exceeded"):
        send(report)
    assert not bank.writes and not (bank.root / "work").exists()


def test_simulated_backup_must_cover_all_packets_before_first_write(bank):
    bank.patterns["A01"] = bank.plan.packets["A01"]
    live("A02", "A03")
    with pytest.raises(ValueError, match="Rollback image"):
        upload._execute(bank, bank.plan, upload._pending, backup_fn=lambda items: ("memory", items["A02"]))
    assert not bank.writes
    result = upload._execute(
        bank, bank.plan, upload._pending, backup_fn=lambda items: ("memory", b"".join(items.values()))
    )
    assert result["confirmed"] == ["A02", "A03"] and not (bank.root / "work").exists()
