import pytest

from digitakt import pattern_builder as pb
from digitakt.pattern_queue import simulate_patterns, transfer_patterns
from digitakt.patterns import index_of


def frame(address, *, changed=False):
    raw = pb._get_v9_blank_template()
    idx = index_of(address)
    raw[pb.PATTERN_KIT_INDEX[9]] = idx
    if changed:
        raw[24980:24984] = b"TEST"
    return pb.wrap_sysex(raw, idx)


class Memory:
    def __init__(self):
        self.baseline = {p: frame(p) for p in ("A01", "H16")}
        self.targets = {p: frame(p, changed=True) for p in ("H16", "A01")}
        self.data = self.baseline.copy()
        self.saved = {}
        self.writes = []

    def write(self, address, packet):
        assert self.saved[address] == self.baseline[address]
        self.writes.append(address)
        self.data[address] = packet

    def run(self, **changes):
        operations = {"read": self.data.__getitem__, "write": self.write, "backup": self.saved.setdefault}
        return transfer_patterns(self.targets, self.baseline, **(operations | changes))


def test_order_backups_and_repeat():
    m = Memory()
    assert m.run() == {"confirmed": 2, "skipped": 0, "backups": 2}
    assert m.saved == m.baseline
    assert m.data == m.targets
    assert m.run() == {"confirmed": 0, "skipped": 2, "backups": 0}
    assert m.writes == ["H16", "A01"]


def test_simulation_recognizes_blank_and_uses_no_external_port():
    m = Memory()
    m.targets["H16"] = m.baseline["H16"]
    assert simulate_patterns(m.targets) == {
        "mode": "simulation",
        "sent": False,
        "device_verified": False,
        "confirmed": 1,
        "skipped": 1,
        "backups": 1,
    }


def test_unapproved_destination_stops_before_backup():
    m = Memory()
    m.data["H16"] = m.targets["A01"]
    with pytest.raises(ValueError, match="H16.*baseline"):
        m.run()
    assert not m.writes and not m.saved


def test_validation_precedes_all_operations():
    m = Memory()
    m.targets["A01"] = m.targets["H16"]
    with pytest.raises(ValueError, match="A01.*target"):
        m.run(read=lambda address: pytest.fail("unexpected read"))
    m.targets["A01"] = frame("A01", changed=True)
    m.baseline["A01"] = b"short"
    with pytest.raises(ValueError, match="A01.*baseline"):
        m.run(read=lambda address: pytest.fail("unexpected read"))
    del m.baseline["A01"]
    with pytest.raises(ValueError, match="A01"):
        m.run(read=lambda address: pytest.fail("unexpected read"))


def test_unverified_backup_or_change_during_backup_stops_before_write():
    m = Memory()
    with pytest.raises(ValueError, match="H16.*backup"):
        m.run(backup=lambda address, before: True)

    def racing_backup(address, before):
        m.data[address] = b"changed"
        return before

    with pytest.raises(ValueError, match="H16.*recheck"):
        m.run(backup=racing_backup)
    assert not m.writes


@pytest.mark.parametrize("failure", ["write", "readback"])
def test_failed_write_or_verification_never_retries_or_advances(failure):
    m = Memory()

    def faulty_write(address, target):
        m.writes.append(address)
        if failure == "write":
            raise TimeoutError("lost reply")
        m.data[address] = target[:-1]

    with pytest.raises(ValueError, match=f"H16.*{failure}"):
        m.run(write=faulty_write)
    assert m.writes == ["H16"]
    assert m.saved == {"H16": m.baseline["H16"]}
    assert m.data["A01"] == m.baseline["A01"]
