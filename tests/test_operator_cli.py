"""No ports. The terminal must never treat the review step as approval."""

import json
import sys
from unittest.mock import Mock

import pytest
from test_sample_upload import device, writes  # noqa: F401

from digitakt import operator_cli as cli


@pytest.fixture
def root(tmp_path, monkeypatch):
    folder = tmp_path.resolve() / cli._DIAGNOSTIC_PARENT
    folder.mkdir(parents=True)
    monkeypatch.setenv("DIGITAKT_ROOT", str(tmp_path.resolve()))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    return folder


def test_rehearsal_offline_and_live_review_without_write(root, device, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cli.sample_batch, "_pending", None)
    assert cli.main(["--diagnostic", "rehearse"]) == 0
    assert cli.main(["--diagnostic", "patterns", "--patterns", "A01"]) == 0
    assert not device.calls and not list(root.iterdir())
    first = ["--diagnostic", "samples", "--live", "--destination", "/incoming"]
    assert cli.main(first) == 0
    monkeypatch.setattr("builtins.input", lambda _: "SEND")
    assert cli.main(first + ["--confirm"]) == 1
    assert not writes(device)

    def accept(_):
        return "SEND " + cli.sample_batch._pending.digest[:12]

    monkeypatch.setattr("builtins.input", accept)
    assert cli.main(first + ["--confirm"]) == 0
    assert device.slots == {1: "/incoming/001 MCP DIAG A"}
    assert cli.main(first + ["--resume", "--confirm"]) == 0
    assert device.slots[2] == "/incoming/002 MCP DIAG B"
    assert writes(device).count(0x40) == 2 and not list(root.iterdir())


def test_rehearse_shifted_pair_offline(root, device, capsys):  # noqa: F811
    assert cli.main(["--diagnostic", "--first", "2", "rehearse"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["pattern_batches"] == [["A02"], ["A03"]]
    assert report["matching_samples"] == report["matching_patterns"] == report["verified_backups"] == 2
    assert report["samples_and_patterns_equal"] and not report["sent"] and not report["requested"]
    assert not device.calls and not list(root.iterdir())


@pytest.mark.parametrize("first", ["1", "2"])
def test_first_forbidden_with_manifest(root, monkeypatch, first):
    stage = Mock(side_effect=AssertionError)
    monkeypatch.setattr(cli, "_stage", stage)
    with pytest.raises(SystemExit):
        cli.main(["--manifest", "Set/Transfer.sha256", "--first", first, "rehearse"])
    stage.assert_not_called()
    assert not list(root.iterdir())


@pytest.mark.parametrize(
    "flags",
    [
        ["--first", "0", "rehearse"],
        ["--first", "16", "rehearse"],
        ["--first", "True", "rehearse"],
        ["plan", "--live"],
        ["compare"],
        ["samples", "--confirm"],
        ["samples", "--live", "--confirm"],
        ["change", "--number", "2"],
        ["patterns", "--resume"],
        ["restore", "--number", "1", "--wav", "other.wav"],
    ],
)
def test_bad_flags_never_reach_device(root, monkeypatch, flags):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    stage = Mock(side_effect=AssertionError)
    monkeypatch.setattr(cli, "_stage", stage)
    with pytest.raises(SystemExit):
        cli.main(["--diagnostic", *flags])
    stage.assert_not_called()


def test_terminal_prompts_once_when_destination_missing(root, device, monkeypatch, capsys):  # noqa: F811
    prompts = []

    def choose(message):
        prompts.append(message)
        return "/Live/Kit A"

    monkeypatch.setattr("builtins.input", choose)
    assert cli.main(["--diagnostic", "samples", "--live"]) == 0
    assert len(prompts) == 1 and "+Drive" in prompts[0]
    report = json.loads(capsys.readouterr().out)
    assert report["destination"] == "/Live/Kit A"
    assert not writes(device)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    device.calls.clear()
    with pytest.raises(SystemExit):
        cli.main(["--diagnostic", "samples", "--live"])
    assert not device.calls
