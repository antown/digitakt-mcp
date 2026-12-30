"""Synthetic replacement peer. Real Mk1 behavior for 0x19 on an occupied number is unverified."""

import struct
import wave
from types import SimpleNamespace

import pytest
from test_sample_upload import device, writes  # noqa: F401
from test_transfer import MANIFEST, kit  # noqa: F401

from digitakt import sample_replace as replace
from digitakt.drive_listing import decode_path
from digitakt.upload_codec import sample_data

OLD = "/incoming/001 Test"
OTHER = "/incoming/002 Test"
ALT = "edit.wav"
PCM = b"\x31\x02" * 4500


def _wav(path, pcm=PCM, rate=48000):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", "NONE"))
        stream.writeframes(pcm)


@pytest.fixture
def peer(kit, device, monkeypatch):  # noqa: F811
    monkeypatch.setattr(replace, "_pending", None)
    _wav(kit.parent / ALT)
    device.incoming = True
    device.slots = {1: OLD, 2: OTHER}
    for n, path in device.slots.items():
        device.files[path] = sample_data(bytes([n, 0]) * 48)
    respond = device.respond

    def occupied(code, args):
        if code != 0x19:
            return respond(code, args)
        assert args[0] == 0 and args[-4:] == b"\xff\x00\x01\x01"
        path = decode_path(args[1:-4])
        assert path in device.files and 1 in device.slots
        device.slots[1] = path
        return b"\x01" + bytes(4)

    device.respond = occupied
    return device


def live(restore=False):
    return replace.preview(MANIFEST, 1, ALT, request=True, restore=restore, destination="/incoming")


def submit(preview):
    return replace.upload(preview["confirmation_id"], project_confirmed=True, send=True)


def test_replace_restore_and_reuse_without_deleting(peer):
    originals = peer.files.copy()
    plan = replace.preview(MANIFEST, 1, ALT, destination="/incoming")
    assert not plan["requested"] and not plan["sent"] and not peer.calls
    assert plan["affected_patterns"] == ["A01"] and "confirmation_id" not in plan
    report = live()
    path = report["path"]
    assert path == plan["path"] and path.startswith("/incoming/001 ALT ")
    assert report["before_path"] == OLD and not report["project_verified"] and not report["reuse"]
    assert not writes(peer)
    result = submit(report)
    assert result["sent"] and result["assignment"]["content_verified"] and not result["project_saved"]
    assert peer.slots == {1: path, 2: OTHER}
    assert peer.files == {**originals, path: sample_data(PCM)}
    assert writes(peer) == [0x40, 0x42, 0x42, 0x41, 0x19]
    with pytest.raises(ValueError):
        submit(report)
    assert live()["blockers"]
    restore = live(restore=True)
    assert restore["before_path"] == path and restore["path"] == OLD and restore["reuse"]
    assert submit(restore)["assignment"]["content_verified"]
    assert peer.slots == {1: OLD, 2: OTHER}
    assert submit(live())["reused"]
    assert peer.files == {**originals, path: sample_data(PCM)}
    assert writes(peer) == [0x40, 0x42, 0x42, 0x41, 0x19, 0x19, 0x19]


def test_explicit_gate_and_expiry(peer, monkeypatch):
    report = live()
    token = report["confirmation_id"]
    count = len(peer.calls)
    assert not replace.upload(token)["sent"]
    for options in ({"send": True}, {"project_confirmed": 1, "send": True}, {"send": 1}):
        with pytest.raises(ValueError):
            replace.upload(token, **options)
    monkeypatch.setattr(replace, "time", SimpleNamespace(monotonic=lambda: float("inf")))
    with pytest.raises(ValueError, match="expired"):
        submit(report)
    assert len(peer.calls) == count and not writes(peer)


def test_invalid_local_inputs_never_open_device(peer, kit, monkeypatch):  # noqa: F811
    wav = kit.parent / ALT
    (kit.parent / "link.wav").symlink_to(wav)
    for path in ("../edit.wav", "link.wav", "set/Transfer.sha256", "set/Mastered/001 Test.wav"):
        with pytest.raises(ValueError):
            replace.preview(MANIFEST, 1, path, request=True, destination="/incoming")
    for bad_number in (0, True, 3):
        with pytest.raises(ValueError):
            replace.preview(MANIFEST, bad_number, ALT, request=True, destination="/incoming")
    with pytest.raises(ValueError):
        replace.preview(MANIFEST, 1, ALT, request=1, destination="/incoming")
    for data in (b"", b"bad", wav.read_bytes()[:-1]):
        wav.write_bytes(data)
        with pytest.raises(ValueError):
            live()
    _wav(wav, rate=44100)
    with pytest.raises(ValueError):
        live()
    _wav(wav)
    monkeypatch.setattr(replace, "RAM_BYTES", len(PCM))
    with pytest.raises(ValueError, match="exceed"):
        live()
    assert not peer.calls


@pytest.mark.parametrize("reason", ["extra", "missing", "foreign", "other", "collision", "firmware", "ram", "drive"])
def test_refuse_unrelated_or_incomplete_kit(peer, reason):
    normal = peer.respond
    if reason == "extra":
        peer.slots[3] = OTHER
    elif reason == "missing":
        del peer.slots[2]
    elif reason == "foreign":
        peer.slots[1] = OTHER
    elif reason == "other":
        peer.files[OTHER] = sample_data(b"\x03\x00" * 48)
    elif reason == "collision":
        peer.files[replace.preview(MANIFEST, 1, ALT, destination="/incoming")["path"]] = sample_data(b"\x00\x00" * 4500)
    elif reason == "firmware":
        peer.respond = lambda op, args: b"0089\x001.52\0" if op == 2 else normal(op, args)
    else:
        flag = b"\x02" if reason == "ram" else b"\x01"
        peer.respond = lambda op, args: struct.pack(">BQQ", 1, 1, 2) if op == 5 and args == flag else normal(op, args)
    report = live()
    assert report["blockers"] and "confirmation_id" not in report and not writes(peer)


def test_recheck_wav_and_device_after_preview(peer, kit):  # noqa: F811
    report = live()
    _wav(kit.parent / ALT, b"\x73\x07" * 4500)
    with pytest.raises(ValueError):
        submit(report)
    report = live()
    normal = peer.respond
    peer.respond = lambda op, args: b"ABCD" if op == 3 else normal(op, args)
    with pytest.raises(ValueError):
        submit(report)
    assert not writes(peer)


@pytest.mark.parametrize("bad_path", [OLD, "/alias"])
def test_same_device_metadata_cannot_substitute_for_pcm_checks(peer, bad_path):
    preview = live()
    peer.files = {"/alias": peer.files[OLD], **peer.files}
    actual = peer._metadata
    expected = actual(OLD)
    peer.files[bad_path] = sample_data(b"\x7f\x02" * 48)
    peer._metadata = lambda path: expected if path == bad_path else actual(path)
    assert live()["blockers"]
    with pytest.raises(ValueError):
        submit(preview)
    assert not writes(peer)


@pytest.mark.parametrize("path", [OLD, "alternate"])
def test_restore_needs_both_verified_files(peer, path):
    change = live()
    submit(change)
    target = change["path"] if path == "alternate" else path
    data = peer.files[target]
    peer.files[target] = data[:-1] + bytes([data[-1] ^ 1])
    assert live(restore=True)["blockers"]
    assert writes(peer).count(0x19) == 1


def test_refusal_leaves_original_and_staged_file_without_retry(peer):
    report = live()
    normal = peer.respond
    peer.respond = lambda op, args: b"\0" if op == 0x19 else normal(op, args)
    with pytest.raises(ValueError, match="Changes may remain"):
        submit(report)
    with pytest.raises(ValueError):
        submit(report)
    assert peer.slots == {1: OLD, 2: OTHER} and peer.files[report["path"]] == sample_data(PCM)
    assert writes(peer) == [0x40, 0x42, 0x42, 0x41, 0x19]


@pytest.mark.parametrize("fault", ["pcm", "tracks", "samples", "ignored"])
def test_stop_on_corruption_or_unexpected_assignments(peer, fault):
    report = live()
    normal = peer.respond

    def mutate(op, args):
        if op == 0x19 and fault == "ignored":
            return b"\x01"
        reply = normal(op, args)
        if op == 0x41 and fault == "pcm":
            peer.files[report["path"]] = sample_data(bytes(len(PCM)))
        if op == 0x19 and fault == "samples":
            peer.slots[2] = OLD
        if op == 0x17 and peer.counts[0x19] and fault == "tracks":
            return reply[:-10] + bytes(10)
        return reply

    peer.respond = mutate
    with pytest.raises(ValueError):
        submit(report)
    assert writes(peer).count(0x19) == (0 if fault == "pcm" else 1)
