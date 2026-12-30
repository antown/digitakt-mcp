"""Batch transfer safety using only synthetic patterns and the virtual +Drive."""

import wave
from contextlib import contextmanager

import pytest
from test_pattern_queue import frame
from test_pattern_upload import bank, send  # noqa: F401
from test_transfer import MANIFEST, digest, kit  # noqa: F401

from digitakt import pattern_progress
from digitakt import pattern_upload as upload
from digitakt.projects import pattern_packets
from digitakt.upload_codec import sample_data


@pytest.fixture
def multi(bank):  # noqa: F811
    bank.patterns["A01"] = bank.plan.packets["A01"]
    for address in ("A04", "B01", "B02", "H16"):
        bank.patterns[address] = frame(address)
        bank.plan.packets[address] = frame(address, changed=True)
    return bank


def preview(*addresses):
    return upload.preview_batch(MANIFEST, list(addresses), request=True)


def move_file(peer):
    # Preserve the sample bytes, hash, size and VIEW RAM number. Only its path changes.
    peer.files["/Moved/Test2"] = peer.files.pop("/Test2")
    peer.slots[2] = "/Moved/Test2"


@pytest.mark.parametrize(
    "addresses",
    [
        [],
        "A02",
        ["A01"],
        ["A01", "A02"],
        ["A02", "A04"],
        ["B01", "B01"],
        ["B02", "B01"],
        ["H16", "A02"],
        ["C01"],
        ["A02"] * 128,
    ],
)
def test_invalid_scope_before_connection(multi, monkeypatch, addresses):
    monkeypatch.setattr(upload, "_session", lambda plan: pytest.fail("unexpected connection"))
    with pytest.raises(ValueError):
        upload.preview_batch(MANIFEST, addresses, request=True)


def test_offline_preview_and_unverified_pilot(multi):
    result = upload.preview_batch(MANIFEST, ["A02", "B01"])
    assert not result["requested"] and not result["sent"] and "confirmation_id" not in result
    assert multi.peer.counts == {1: 1}
    multi.patterns["A01"] = frame("A01")
    with pytest.raises(ValueError):
        preview("A02", "B01")
    assert not multi.writes and not multi.peer.counts[0x30]


def test_single_session_single_pcm_pass_verified_backup_and_readback(multi, monkeypatch):
    multi.patterns["B01"] = multi.plan.packets["B01"]
    addresses = ["A02", "A03", "B01", "B02", "H16"]
    pending = ["A02", "A03", "B02", "H16"]
    originals = [multi.patterns[a] for a in pending]
    report = upload.preview_batch(MANIFEST, addresses, request=True)
    assert report["verified_samples"] == 0 and not multi.peer.counts[0x30]
    assert report["pending"] == pending and report["skipped"] == ["B01"]
    assert not multi.writes and not (multi.root / "work").exists()
    assert not upload.upload(report["confirmation_id"])["sent"]
    with pytest.raises(ValueError):
        upload.upload(report["confirmation_id"], send=True)
    addresses.clear()  # Changes to a caller's list cannot edit the confirmed scope.
    sessions = []
    events = []
    read, write = multi.read, multi.write

    @contextmanager
    def session(plan):
        sessions.append(plan)
        yield multi

    def record_read(address):
        events.append(("read", address))
        return read(address)

    def checked_write(address, packet):
        assert multi.peer.counts[0x30] == multi.peer.counts[0x31] == 2
        if not multi.writes:
            (backup,) = (multi.root / "work/digitakt-backups").glob("*.syx")
            assert backup.read_bytes() == b"".join(originals)
        events.append(("write", address))
        write(address, packet)

    monkeypatch.setattr(upload, "_session", session)
    multi.read, multi.write = record_read, checked_write
    notifications = []
    with pattern_progress.listen(notifications.append):
        sent = send(report)
    assert len(sessions) == 1
    assert sent["confirmed"] == multi.writes == pending
    assert sent["skipped"] == ["B01"] and not sent["project_saved"]
    assert sent["verified_samples"] == 2
    assert [s["stage"] for s in sent["stages"]] == ["check", "pcm", "write", "final"]
    assert all(s["done"] == s["total"] and s["eta_seconds"] == 0 for s in sent["stages"])
    updates = [s for s in notifications if s["stage"] == "write" and s["done"]]
    assert [s["label"] for s in updates] == pending
    assert all(s["eta_seconds"] is not None for s in updates)
    assert pattern_packets(sent["backup"]) == originals
    assert digest(multi.root / sent["backup"]) == sent["backup_sha256"]
    for i, address in enumerate(pending):
        start = events.index(("write", address))
        end = events.index(("write", pending[i + 1])) if i + 1 < len(pending) else len(events)
        assert ("read", address) in events[start + 1 : end]
    assert "confirmation_id" not in preview("A02", "A03", "B01", "B02", "H16")
    assert multi.peer.counts[0x30] == 2
    assert not any(multi.peer.counts[n] for n in (0x19, 0x40, 0x41, 0x42))


def test_pcm_content_required_even_if_all_metadata_stays_identical(multi, monkeypatch):
    report = preview("A02", "B01")
    peer = multi.peer
    original = {path: peer._metadata(path) for path in peer.files}
    monkeypatch.setattr(peer, "_metadata", original.__getitem__)
    peer.files["/Test2"] = sample_data(b"\x03\0" * 48)
    with pytest.raises(ValueError, match="PCM"):
        send(report)
    assert peer.counts[0x30] == 2
    assert not multi.writes and not (multi.root / "work").exists()
    with pytest.raises(ValueError):
        send(report)


@pytest.mark.parametrize("change", ["device", "firmware", "manifest", "pilot", "address", "ram", "path"])
def test_drift_invalidates_confirmation_before_first_write(multi, change):
    report = preview("A02", "B01")
    if change == "device":
        multi.device_id = lambda: b"abcd"
    elif change == "firmware":
        multi.version = lambda: b"0089\x001.52\0"
    elif change == "manifest":
        multi.plan.manifest_sha256 = "changed"
    elif change == "pilot":
        multi.patterns["A01"] = frame("A01")
    elif change == "address":
        multi.patterns["B01"] = multi.plan.packets["B01"]
    elif change == "ram":
        multi.peer.slots[2] = "/Test1"
    else:
        move_file(multi.peer)
    with pytest.raises(ValueError):
        send(report)
    with pytest.raises(ValueError):
        send(report)
    assert not multi.writes and not (multi.root / "work").exists()


@pytest.mark.parametrize("change", ["device", "pilot", "ram", "path", "address", "manifest", "readback"])
def test_fault_between_banks_preserves_every_original_and_never_retries(multi, change):
    report = preview("A02", "B01", "B02")
    originals = b"".join(multi.patterns[a] for a in report["pending"])
    write = multi.write

    def fault(address, packet):
        write(address, packet)
        if address != "A02":
            return
        if change == "device":
            multi.device_id = lambda: b"abcd"
        elif change == "pilot":
            multi.patterns["A01"] = frame("A01")
        elif change == "ram":
            del multi.peer.slots[2]
        elif change == "path":
            move_file(multi.peer)
        elif change == "address":
            multi.patterns["B01"] = multi.plan.packets["B01"]
        elif change == "manifest":
            (multi.root / MANIFEST).write_text("changed")
        else:
            multi.patterns[address] = frame(address)

    multi.write = fault
    with pytest.raises(ValueError):
        send(report)
    with pytest.raises(ValueError):
        send(report)
    assert multi.writes == ["A02"]
    (backup,) = (multi.root / "work/digitakt-backups").glob("*.syx")
    assert backup.read_bytes() == originals


def test_success_does_not_cache_pcm_across_sessions(multi):
    report = preview("A02")
    send(report)
    with pytest.raises(ValueError):
        send(report)
    assert multi.peer.counts[0x30] == 2
    send(preview("B01"))
    assert multi.peer.counts[0x30] == 4 and multi.writes == ["A02", "B01"]


def test_changed_path_after_backup_stops_even_the_first_bank(multi):
    report = preview("A02", "B01")
    multi.idle.side_effect = lambda: move_file(multi.peer)
    with pytest.raises(ValueError, match="Backup: .*Drive"):
        send(report)
    assert not multi.writes


def test_manifest_changed_mid_bank_stops_before_next_write(multi):
    report = preview("A02", "A03")
    write = multi.write

    def change(address, packet):
        write(address, packet)
        (multi.plan.audio_dir.parent / "Transfer.sha256").write_text("rebuilding")

    multi.write = change
    with pytest.raises(ValueError, match="manifest changed"):
        send(report)
    assert multi.writes == ["A02"]


def test_two_banks_reduce_260_pcm_reads_to_65_preserving_every_packet(multi):
    """Count complete reads. These small synthetic samples cannot predict real USB speed."""
    peer = multi.peer
    for i in range(3, 66):
        name = f"{i:03} Test"
        file = multi.plan.audio_dir / (name + ".wav")
        data = bytes([i, 0]) * 48
        with wave.open(str(file), "wb") as stream:
            stream.setparams((1, 2, 48000, 0, "NONE", "NONE"))
            stream.writeframes(data)
        multi.plan.samples.append({"number": i, "file": file.name, "frames": 48, "sha256": digest(file)})
        peer.slots[i] = "/Test/" + name
        peer.files[peer.slots[i]] = sample_data(data)
    addresses = [f"{letter}{i:02}" for letter in "AB" for i in range(1, 17)][1:]
    for address in addresses:
        multi.patterns[address] = frame(address)
        multi.plan.packets[address] = frame(address, changed=True)
    initial = multi.patterns.copy()
    for review, groups, count in [
        (upload.preview, [addresses[:15], addresses[15:]], 260),
        (upload.preview_batch, [addresses], 65),
    ]:
        multi.patterns = initial.copy()
        multi.writes.clear()
        peer.counts.clear()
        for group in groups:
            result = send(review(MANIFEST, group, request=True))
            assert result["confirmed"] == group
            assert pattern_packets(result["backup"]) == [initial[a] for a in group]
        assert multi.writes == addresses
        assert peer.counts[0x30] == peer.counts[0x31] == count
        assert all(multi.patterns[a] == multi.plan.packets[a] for a in addresses)
