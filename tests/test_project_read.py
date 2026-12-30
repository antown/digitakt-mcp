"""Round-trip a synthetic 0088 data layout in memory. No real project files."""

import json
import struct
from unittest.mock import Mock

import pytest
from mcp.client import Client
from test_project_archive import NAME, ROW, check, container, wav
from test_project_payload import BLOCK, PROJECT, envelope, literals, stream

from digitakt import server


def synthetic(bad_index=False):
    image = bytearray(PROJECT)
    image[:8] = bytes.fromhex("beefbace0000000e")
    image[-4:] = bytes.fromhex("bacef00c")
    for j in range(128):
        p = 512 + 25088 * j
        k = 3211776 + 2560 * j
        image[p + 3] = image[k + 3] = 9
        image[p + 25008] = j
    if bad_index:
        image[512 + 25008] = 1
    digest = int(ROW["Hash"])
    for n in (1, 4):
        struct.pack_into(">III", image, 3560518 + n * 16, 10, digest, ROW["FileSize"] + 16)
    sound = 3211776 + 36
    image[sound + 68] = 4
    struct.pack_into(">II", image, sound + 136, digest, ROW["FileSize"] + 16)
    data = stream(*(literals(image[i : i + BLOCK]) for i in range(0, len(image), BLOCK)))
    return container(entries=[("TEST", envelope(data)), (NAME, wav())])


def test_all_128_pairs_and_shared_sample():
    archive = synthetic()
    result = check(archive, decode_project=True)
    parsed = result["project"]
    assert parsed["pattern_kit_pairs"] == 128 and parsed["project_crc_verified"]
    assert parsed["matching_sound_references"] == 1 and not parsed["conflicting_sound_references"]
    assert parsed["sample_links"] == [{"filename": NAME, "candidate_numbers": [1, 4]}]
    assert not parsed["numbers_without_pool_entry"] and not parsed["sample_content_verified"]
    assert not result["compatibility_verified"]
    with pytest.raises(ValueError, match="kit index"):
        check(synthetic(bad_index=True), decode_project=True)


async def test_mcp_archive_audit_is_explicit(monkeypatch, tmp_path):
    path = tmp_path / "test.dtprj"
    data = container()
    path.write_bytes(data)
    monkeypatch.setenv("DIGITAKT_ROOT", str(tmp_path))
    forbidden = Mock(side_effect=AssertionError("unexpected MIDI access"))
    monkeypatch.setattr(server.mido, "open_output", forbidden)
    async with Client(server.app) as client:
        for option in ({"audit": "true"}, {"decode_project": 1}, {"decode_project": True}):
            assert (await client.call_tool("project_samples", {"path": path.name, **option})).is_error
        result = await client.call_tool("project_samples", {"path": path.name, "audit": True})
        assert not result.is_error and json.loads(result.content[0].text)["crc_verified"]
        assert path.read_bytes() == data
    forbidden.assert_not_called()
