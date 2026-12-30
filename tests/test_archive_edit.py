"""Use only synthetic 0088 data, plan WAVs and PatternKit v9 frames."""

import json
import struct

import pytest
from test_project_songs import blank_project, calibration, flipped
from test_transfer import MANIFEST, SYX, digest, kit, refresh  # noqa: F401

from digitakt import pattern_builder as pb
from digitakt import project_payload
from digitakt.archive_edit import edit_project
from digitakt.pattern_fx import patch_shared
from digitakt.patterns import decode_pattern
from digitakt.transfer import prepare


def make_inputs(kit):  # noqa: F811
    """Make a project with exact blank v9 kits and two existing, independently numbered WAVs."""
    image = bytearray(blank_project())
    blank = pb._get_v9_blank_template()
    for index in range(128):
        blank[25008] = index
        p, k = 512 + 25088 * index, 3211776 + 2560 * index
        image[p : p + 25088] = blank[:25088]
        image[k : k + 2560] = blank[25088:]
    # Unlike a minimal test_transfer packet, this target uses no sound pool locks.
    raw = bytearray(
        pb.create_pattern_from_template(
            {
                "name": "TEST",
                "length": 64,
                "tracks": [
                    *({"track": i, "sample_slot": 0} for i in range(1, 8)),
                    {"track": 8, "sample_slot": 1, "trigs": [64], "sample_locks": {"64": 2}},
                    {"track": 9, "trigs": [1]},
                ],
            }
        )
    )
    struct.pack_into(">HH", raw, 24998, 120 * 120, 64)
    path = kit / SYX
    old = digest(path)
    path.write_bytes(pb.wrap_sysex(raw))
    index = kit / "Digitakt/Index.csv"
    index.write_text(index.read_text().replace(old, digest(path)))
    refresh(kit)
    samples, waves = [], {}
    for number in (2, 1):
        name = f"Samples/Example/Source {3 - number}.wav"
        waves[name] = (kit / "Mastered" / f"{number:03} Test.wav").read_bytes()
        samples.append({"filename": name, "hash": str(99 + number), "size": 160, "frames": 48})
        struct.pack_into(">IIII", image, 3560518 + number * 16, 1, 99 + number, 176, 0)
    return bytes(image), samples, waves


def report_for(raw, samples):
    links, _ = project_payload._references(raw, samples)
    return {
        "crc_verified": True,
        "firmware": "1.51",
        "format_version": "1.0",
        "samples": samples,
        "project": {
            "build": "0088",
            "project_crc_verified": True,
            "pattern_kit_version": 9,
            "pattern_kit_pairs": 128,
            "conflicting_sound_references": 0,
            **links,
        },
    }


@pytest.fixture
def inputs(kit):  # noqa: F811
    raw, samples, waves = make_inputs(kit)
    return raw, report_for(raw, samples), {"plan": prepare(MANIFEST), "wav_by_name": waves}


def test_pattern_and_fx_preserve_every_other_byte(inputs):
    raw, report, options = inputs
    before = options["plan"].packets["A01"]
    fx = {"reverb_mix": 73, "delay_pingpong": 1}
    expected, _ = patch_shared(before, fx)
    result, edits = edit_project(raw, report, **options, shared_fx={"A01": fx})
    assert edits["changed_patterns"] == edits["patterns"] == ["A01"]
    assert edits["matching_patterns"] == []
    assert [s["number"] for s in edits["checked_samples"]] == [1, 2]
    assert edits["song_mode"] == {"status": "unchanged", "supported": False, "manifest_rows_not_written": 1}
    assert edits["shared_fx"]["A01"]["after"]["reverb_mix"] == 73
    json.dumps(edits)
    assert result[:512] == raw[:512]
    assert result[25600:3211776] == raw[25600:3211776]
    assert result[3214336:] == raw[3214336:]
    assert pb.wrap_sysex(result[512:25600] + result[3211776:3214336]) == expected
    assert options["plan"].packets["A01"] == before
    repeated, again = edit_project(result, report, **options, shared_fx={"A01": fx})
    assert repeated == result and again["matching_patterns"] == ["A01"] and not again["changed_patterns"]
    with pytest.raises(ValueError, match="occupied"):
        edit_project(result, report, **options)


def test_selected_last_address_and_occupied_destination(inputs):
    raw, report, options = inputs
    packets = options["plan"].packets
    target, _, _ = decode_pattern(packets["A01"])
    target[25008] = 127
    packets["H16"] = pb.wrap_sysex(target, 127)
    edited, details = edit_project(raw, report, **options, patterns=["H16"])
    assert details["changed_patterns"] == ["H16"]
    assert edited[3186688:3211776] + edited[3536896:3539456] == target
    assert edited[:3186688] == raw[:3186688]
    assert edited[3211776:3536896] == raw[3211776:3536896]
    assert edited[3539456:] == raw[3539456:]
    with pytest.raises(ValueError, match="H16: destination"):
        edit_project(flipped(edited, 3536900), report, **options)


@pytest.mark.parametrize("selection", ("A01", [], ["A01", "A01"], ["A02"], ["I01"], [True]))
def test_reject_invalid_selection(inputs, selection):
    raw, report, options = inputs
    with pytest.raises(ValueError):
        edit_project(raw, report, **options, patterns=selection)


def test_reject_fx_outside_selection_or_with_bad_values(inputs):
    raw, report, options = inputs
    for fx in ({}, {"A02": {"reverb_mix": 40}}, {"A01": {"unknown": 1}}, {"A01": {"delay_pingpong": 2}}):
        with pytest.raises(ValueError):
            edit_project(raw, report, **options, shared_fx=fx)


@pytest.mark.parametrize(
    "field,value",
    [
        ("project_crc_verified", False),
        ("pattern_kit_version", 8),
        ("conflicting_sound_references", 1),
        ("build", "0089"),
    ],
)
def test_refuse_other_formats_or_conflicts(inputs, field, value):
    raw, report, options = inputs
    report["project"][field] = value
    with pytest.raises(ValueError, match="audited"):
        edit_project(raw, report, **options)


def test_refuse_nonempty_song_and_unknown_layout(inputs):
    raw, report, options = inputs
    for image in (raw[:-1], flipped(raw, 0), calibration(raw), flipped(raw, 3566080 - 3072 + 5)):
        with pytest.raises(ValueError):
            edit_project(image, report, **options)


@pytest.mark.parametrize(
    "pos,error",
    [
        (25008, "address"),
        (4 + 832, "Sound Locks"),
        (25088 + 36 + 132, "embedded sample"),
    ],
)
def test_reject_unknown_dependencies(inputs, pos, error):
    raw, report, options = inputs
    packets = options["plan"].packets
    target, _, _ = decode_pattern(packets["A01"])
    target[pos] ^= 1
    packets["A01"] = pb.wrap_sysex(target)
    with pytest.raises(ValueError, match=error):
        edit_project(raw, report, **options)


def test_missing_or_ambiguous_sample_lock_references(inputs):
    raw, report, options = inputs
    first, second = report["samples"]
    for samples in ([second], [second, first, dict(first, filename="Samples/Other.wav")]):
        with pytest.raises(ValueError, match="VIEW RAM 002"):
            edit_project(raw, report_for(raw, samples), **options)
    image = bytearray(raw)
    row = 3560518 + 2 * 16
    image[row + 16 : row + 32] = image[row : row + 16]
    duplicate = bytes(image)
    with pytest.raises(ValueError, match="VIEW RAM 002"):
        edit_project(duplicate, report_for(duplicate, report["samples"]), **options)
    with pytest.raises(ValueError, match="audit"):
        edit_project(duplicate, report, **options)


def test_changed_pcm_on_sample_lock_or_local_source(inputs):
    raw, report, options = inputs
    name = report["samples"][0]["filename"]
    wav = options["wav_by_name"].pop(name)
    with pytest.raises(ValueError, match="missing WAV"):
        edit_project(raw, report, **options)
    options["wav_by_name"][name] = flipped(wav, -1)
    with pytest.raises(ValueError, match="VIEW RAM 002.*PCM"):
        edit_project(raw, report, **options)
    options["wav_by_name"][name] = wav
    (options["plan"].audio_dir / "002 Test.wav").write_bytes(flipped(wav, -1))
    with pytest.raises(ValueError, match="SHA256"):
        edit_project(raw, report, **options)
