"""Shared FX tests use only an in-memory send substitute."""

from unittest.mock import Mock

import pytest

from digitakt import midi
from digitakt.shared_fx import run

VALUES = {"reverb_decay": 127, "delay_mix": 16, "delay_time": 0}
ORIGINAL = {"delay_time": 64, "delay_mix": 16, "reverb_decay": 0}
APPLY = ["B8 63 02", "B8 62 09", "B8 06 7F", "B8 26 00", "B8 63 02", "B8 62 00", "B8 06 00", "B8 26 00"]
RESTORE = ["B8 63 02", "B8 62 00", "B8 06 40", "B8 26 00", "B8 63 02", "B8 62 09", "B8 06 00", "B8 26 00"]


@pytest.fixture(autouse=True)
def output(monkeypatch):
    sender = Mock()
    monkeypatch.setattr(midi, "send_controls", sender)
    return sender


@pytest.mark.parametrize("restore", [False, True])
def test_preview_is_exactly_reversible(output, restore):
    report = run(9, "H16", VALUES, ORIGINAL, restore=restore)
    output.assert_not_called()
    assert report["sent"] is False
    assert (report["bank"], report["pattern"], report["channel"]) == ("H", "H16", 9)
    assert report["restore"] is restore
    assert report["changed"] == (["delay_time", "reverb_decay"] if restore else ["reverb_decay", "delay_time"])
    assert report["messages"] == (RESTORE if restore else APPLY)
    assert report["reverse_messages"] == (APPLY if restore else RESTORE)
    assert report["original"] == ORIGINAL and report["values"] == VALUES


@pytest.mark.parametrize("restore", [False, True])
def test_only_changed_nrpn_messages_are_sent_in_one_batch(output, restore):
    result = run(9, "A01", VALUES, ORIGINAL, restore=restore, target_confirmed=True, send=True)
    output.assert_called_once()
    batch = output.call_args.args[0]
    assert all(m.type == "control_change" and m.channel == 8 for m in batch)
    assert [m.hex() for m in batch] == result["messages"] == (RESTORE if restore else APPLY)
    assert result["sent"] is True
    assert result["application_verified"] is False and result["project_saved"] is False


def test_noop_does_not_send(output):
    report = run(16, "C07", ORIGINAL, ORIGINAL, target_confirmed=True, send=True)
    output.assert_not_called()
    assert report["sent"] is False and report["changed"] == report["messages"] == report["reverse_messages"] == []


@pytest.mark.parametrize(
    "override",
    [{"pattern": s} for s in ("A00", "h16", "I01", "D17", "01", "A1", "A01\n", None, 1)]
    + [
        {"channel": 0},
        {"channel": 17},
        {"channel": True},
        {"values": {}, "original": {}},
        {"values": {"pan": 15}, "original": {"pan": 15}},
        {"values": {"delay_time": True}, "original": {"delay_time": 1}},
        {"original": None},
        {"original": {"delay_mix": 16}},
        {"original": {**ORIGINAL, "delay_mix": 16.0}},
        {"original": {**ORIGINAL, "reverb_decay": 128}},
        {"original": {**ORIGINAL, "delay_feedback": 64}},
        {"target_confirmed": False},
        {"target_confirmed": 1},
        {"restore": "false"},
        {"send": 1},
    ],
)
def test_invalid_or_unconfirmed_never_sends(output, override):
    args = {
        "channel": 9,
        "pattern": "A01",
        "values": VALUES,
        "original": ORIGINAL,
        "target_confirmed": True,
        "send": True,
    }
    with pytest.raises(ValueError):
        run(**{**args, **override})
    output.assert_not_called()


@pytest.mark.parametrize("restore", [False, True])
def test_partial_error_warns_without_automatic_retry(output, restore):
    output.side_effect = OSError("port lost")
    with pytest.raises(ValueError, match="Some values may have changed") as error:
        run(9, "A01", VALUES, ORIGINAL, target_confirmed=True, send=True, restore=restore)
    output.assert_called_once()
    assert "A01" in str(error.value) and str(ORIGINAL) in str(error.value)
    assert isinstance(error.value.__cause__, OSError)
