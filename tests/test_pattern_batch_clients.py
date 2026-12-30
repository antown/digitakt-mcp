"""Client-facing pattern progress, always on the synthetic test bank."""

import json

import pytest
from mcp.client import Client
from test_pattern_batch import multi  # noqa: F401
from test_pattern_upload import bank  # noqa: F401
from test_transfer import MANIFEST, kit  # noqa: F401

from digitakt import operator_cli as cli
from digitakt import server


async def test_batch_tools_and_progress(multi):  # noqa: F811
    events = []

    async def record(progress, total, message):
        events.append((progress, total, message))

    async with Client(server.app) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert "ctx" not in tools["preview_pattern_batch"].input_schema["properties"]
        assert tools["preview_pattern_batch"].annotations.read_only_hint
        assert tools["upload_patterns"].annotations.destructive_hint
        args = {"manifest": MANIFEST, "patterns": ["A02", "B01"]}
        for bad in [{"request": 1}, {"patterns": ["A02"] * 128}, {"patterns": ["A01"]}]:
            assert (await client.call_tool("preview_pattern_batch", args | bad)).is_error
        offline = await client.call_tool("preview_pattern_batch", args, progress_callback=record)
        assert not offline.is_error and not events and multi.peer.counts == {1: 1}
        live = await client.call_tool("preview_pattern_batch", args | {"request": True}, progress_callback=record)
        assert not live.is_error, live
        report = json.loads(live.content[0].text)
        assert report["banks"] == ["A", "B"] and report["checked_assignments"] == 2
        assert report["verified_samples"] == multi.peer.counts[0x30] == 0
        assert any("банк B, паттерн B01" in line for _, _, line in events)
        events.clear()
        approve = {"confirmation_id": report["confirmation_id"], "project_confirmed": True, "send": True}
        result = await client.call_tool("upload_patterns", approve, progress_callback=record)
        assert not result.is_error, result
        assert json.loads(result.content[0].text)["confirmed"] == ["A02", "B01"]
        assert [x for x, _, _ in events] == list(range(1, len(events) + 1))
        assert events[-1][1] == len(events)
        assert any("сэмпл 001 Test" in line for _, _, line in events)
        assert any("до конца этапа" in line for _, _, line in events)
        assert any("обратное чтение" in line and "паттерн B01" in line for _, _, line in events)
        assert "Итоговая сверка" in events[-1][2]
        assert multi.peer.counts[0x30] == 2


def test_cli_batch_single_confirmation_progress_on_stderr(multi, monkeypatch, capsys):  # noqa: F811
    args = ["--manifest", MANIFEST, "patterns", "--patterns", "A02", "B01", "--batch"]
    assert cli.main(args) == 0
    captured = capsys.readouterr()
    assert not captured.err and not json.loads(captured.out)["requested"]
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda question: "SEND " + multi.plan.manifest_sha256[:12])
    assert cli.main(args + ["--live", "--confirm"]) == 0
    captured = capsys.readouterr()
    assert "confirmation_id" not in captured.out
    assert "банк A, паттерн A02" in captured.err and "банк B, паттерн B01" in captured.err
    assert "до конца этапа" in captured.err and "Итоговая сверка" in captured.err
    assert multi.writes == ["A02", "B01"] and multi.peer.counts[0x30] == 2


@pytest.mark.parametrize(
    "extra", [["plan"], ["patterns"], ["patterns", "--patterns", "A01", "--template-a01-sha256", "a" * 64]]
)
def test_cli_rejects_bad_batch_combinations(multi, extra):  # noqa: F811
    with pytest.raises(SystemExit):
        cli.main(["--manifest", MANIFEST, "--batch", *extra])
    assert multi.peer.counts == {1: 1}
