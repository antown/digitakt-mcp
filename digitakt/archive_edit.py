"""Offline PatternKit insertion into a previously audited Transfer 1.0 / Mk1 0088 image."""

from . import pattern_builder as pb
from . import project_payload, project_songs
from .pattern_fx import inspect_shared, patch_shared
from .pattern_upload import is_empty_pattern
from .patterns import decode_pattern, index_of
from .sample_map import pcm_payload, verified_wav
from .transfer import TransferPlan


def _check_samples(raw, report, plan, wav_by_name, numbers):
    """Resolve each used number independently of WAV order or naming, then compare PCM."""
    links, _ = project_payload._references(raw, report["samples"])
    if links["sample_links"] != report["project"]["sample_links"]:
        raise ValueError("The expanded VIEW RAM table differs from the archive audit.")
    samples = {s["number"]: s for s in plan.samples}
    checked = []
    for number in sorted(numbers):
        hits = [link for link in links["sample_links"] if number in link["candidate_numbers"]]
        if len(hits) != 1 or hits[0]["candidate_numbers"] != [number]:
            raise ValueError(f"VIEW RAM {number:03}: expected one unambiguous bundled WAV and sample number.")
        name = hits[0]["filename"]
        if name not in wav_by_name or number not in samples or plan.mapping.get(number) != number:
            raise ValueError(f"VIEW RAM {number:03}: missing WAV or incompatible transfer mapping.")
        sample = samples[number]
        local = verified_wav(plan.audio_dir, sample)
        expected = pcm_payload(local, sample["frames"], sample["file"])
        if pcm_payload(wav_by_name[name], sample["frames"], name) != expected:
            raise ValueError(f"VIEW RAM {number:03}: bundled WAV differs from the transfer PCM.")
        checked.append({"number": number, "file": sample["file"], "archive_file": name})
    return checked


def _check_sound_sources(raw, address):
    # Checking SAMP and its parameter locks cannot establish what an external
    # sound-pool lock will play. Never translate local file identifiers either.
    track_version = pb.PATTERN_TO_TRACK_VERSION[9]
    sound_version = pb.KIT_TO_SOUND_VERSION[9]
    for track in range(pb.NUM_SOUNDS):
        offset = 4 + track * pb.TRACK_SIZEOF[track_version] + pb.TRACK_SOUND_SLOT_LOCKS[track_version]
        if raw[offset : offset + pb.NUM_STEPS] != b"\xff" * pb.NUM_STEPS:
            raise ValueError(f"{address} T{track + 1}: Sound Locks need a separate Sound Pool check.")
        sound = pb.PATTERN_SIZEOF[9] + pb.KIT_TRACK_SOUNDS[9] + track * pb.SOUND_SIZEOF[sound_version]
        start = sound + pb.SOUND_SAMPLE_FILE[sound_version]
        if raw[start : start + len(pb.EMPTY_SAMPLE)] != pb.EMPTY_SAMPLE:
            raise ValueError(f"{address} T{track + 1}: unsupported embedded sample file reference.")


def _regions(index):
    ps, ks = pb.PATTERN_SIZEOF[9], pb.KIT_SIZEOF[9]
    p = project_payload._PATTERN + index * ps
    k = project_payload._KIT + index * ks
    return slice(p, p + ps), slice(k, k + ks)


def edit_project(
    raw: bytes,
    report: dict,
    *,
    plan: TransferPlan,
    wav_by_name: dict[str, bytes],
    patterns: list[str] | None = None,
    shared_fx: dict[str, dict[str, int]] | None = None,
) -> tuple[bytes, dict]:
    """Use one audited archive and one freshly prepared plan. No writes or MIDI.

    The caller supplies the decoded bytes, report and WAVs from that same archive.
    Only the requested PatternKit pairs can change. Preserve the song area exactly
    until a separate 0088 SONG MODE calibration is available.
    """
    project = report.get("project", {})
    if (
        report.get("format_version") != "1.0"
        or report.get("firmware") != "1.51"
        or report.get("crc_verified") is not True
        or project.get("build") != "0088"
        or project.get("project_crc_verified") is not True
        or project.get("pattern_kit_version") != 9
        or project.get("pattern_kit_pairs") != 128
        or project.get("conflicting_sound_references") != 0
    ):
        raise ValueError("Expected an audited Mk1 0088 project with consistent sound references.")
    # Replacing a blank pattern already referenced in a song could change the song.
    project_songs._empty(raw)
    if plan.mapped_by_name or plan.changed:
        raise ValueError("Use the original transfer numbers, without sample remapping.")
    if patterns is None:
        patterns = list(plan.packets)
    if type(patterns) is not list or not 1 <= len(patterns) <= 128:
        raise ValueError("Specify 1–128 pattern addresses or omit the selection.")
    indices = [index_of(a) for a in patterns]
    if len(set(indices)) != len(indices) or set(patterns) - plan.packets.keys():
        raise ValueError("Expected distinct pattern addresses from the transfer plan.")
    if shared_fx is not None and (not isinstance(shared_fx, dict) or not shared_fx or shared_fx.keys() - set(patterns)):
        raise ValueError("Specify shared FX only for selected patterns.")

    image = bytearray(raw)
    used = set()
    changed, matching, edits = [], [], {}
    for address, index in zip(patterns, indices, strict=True):
        packet = plan.packets[address]
        if shared_fx and address in shared_fx:
            packet, edits[address] = patch_shared(packet, shared_fx[address])
            edits[address]["changed"].sort()  # A client may serialize FX keys in a different order.
        target, summary, offsets = decode_pattern(packet)
        if summary["pattern"] != address or target[pb.PATTERN_KIT_INDEX[9]] != index:
            raise ValueError(f"{address}: target PatternKit address mismatch.")
        inspect_shared(target)
        _check_sound_sources(target, address)
        used.update(offsets.values())
        p, k = _regions(index)
        original = raw[p] + raw[k]
        if original == target:
            matching.append(address)
            continue
        if original[pb.PATTERN_KIT_INDEX[9]] != index or not is_empty_pattern(pb.wrap_sysex(original, index), address):
            raise ValueError(f"{address}: destination is occupied or not a recognized blank PatternKit.")
        image[p] = target[: pb.PATTERN_SIZEOF[9]]
        image[k] = target[pb.PATTERN_SIZEOF[9] :]
        if pb.wrap_sysex(image[p] + image[k], index) != packet:
            raise ValueError(f"{address}: inserted PatternKit differs from its transfer packet.")
        changed.append(address)
    checked = _check_samples(raw, report, plan, wav_by_name, used - {0})
    return bytes(image), {
        "manifest_sha256": plan.manifest_sha256,
        "patterns": list(patterns),
        "changed_patterns": changed,
        "matching_patterns": matching,
        "checked_samples": checked,
        "shared_fx": edits,
        "song_mode": {
            "status": "unchanged",
            "supported": False,
            "manifest_rows_not_written": sum(song["rows"] for song in plan.songs),
        },
    }
