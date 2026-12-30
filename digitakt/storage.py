"""Offline Elektroid listing checks and argv previews for a new Digitakt Mk1 project."""

import re
import unicodedata
from pathlib import Path

from .drive_listing import decode_path, encode_path
from .drive_target import destination_path
from .ram_map import match_ram
from .sample_map import MAX_SAMPLES, pcm_payload, verified_wav

_SIZE = r"(?:0B|[1-9][0-9]*(?:\.[0-9]+)?(?:Ki|Mi|Gi)?B)"
_RAM = re.compile(rf"F\s+({_SIZE}|\?B)\s+(?:([1-9][0-9]{{0,2}})\s+)?([0-9]{{3}})(?:\s+(.+))?")
_DRIVE = re.compile(rf"([FD])\s+({_SIZE})\s+[a-fA-F0-9]{{8}}\s+(.+)")


def _lines(text: str) -> list[str]:
    if not isinstance(text, str) or len(text) > 1024**2:
        raise ValueError("Expected at most 1 MiB of Elektroid text.")
    text = text.replace("\r\n", "\n")
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]", text):
        raise ValueError("Unexpected control characters in Elektroid listing.")
    return [s.strip() for s in text.split("\n") if s.strip()]


def _path(name: str) -> str:
    name = re.sub(r"^(?:[0-9]+|\+Drive):(?=/)", "", name)
    if any(not p or p != p.strip() or p in (".", "..") for p in name.removeprefix("/").split("/")):
        raise ValueError("Invalid sample path in Elektroid listing.")
    if any(c in name for c in "\\:\t"):
        raise ValueError("Unexpected sample path in Elektroid listing.")
    return name


def _inventory(text: str) -> dict[int, str]:
    lines = _lines(text)
    if len(lines) != MAX_SAMPLES:
        raise ValueError("Expected all 127 VIEW RAM entries in order.")
    paths = {}
    indexed = None
    for number, line in enumerate(lines, 1):
        match = _RAM.fullmatch(line)
        if not match:
            raise ValueError(f"Malformed VIEW RAM entry {number:03}.")
        size, raw, padded, name = match.groups()
        if indexed is None:
            indexed = raw is not None
        if padded != f"{number:03}" or raw != (str(number) if indexed else None):
            raise ValueError(f"Unexpected VIEW RAM address at {number:03}.")
        # Elektroid 3.4 uses ?B for both an empty entry and a failed path lookup.
        if size == "?B":
            raise ValueError(f"VIEW RAM {number:03}: ?B cannot prove that the number is free.")
        if not name and size == "0B":
            continue
        if not name or size == "0B":
            raise ValueError(f"Ambiguous VIEW RAM entry {number:03}.")
        name = re.sub(r"(?:^|\s+)\[\s*used\s*\]$", "", name)
        paths[number] = _path(name)
    return paths


def parse_ram(text: str) -> list[dict]:
    """Convert a complete ram:ls listing to observed rows for match_ram."""
    return [{"number": n, "file": path.rsplit("/", 1)[-1]} for n, path in _inventory(text).items()]


def _key(filename: str) -> str:
    value = unicodedata.normalize("NFC", filename).casefold()
    return value.removesuffix(".wav")


def _listed_names(text: str, destination: str) -> set[str]:
    names = set()
    for line in _lines(text):
        match = _DRIVE.fullmatch(line)
        if not match:
            raise ValueError(f"Malformed sample:ls entry for {destination}.")
        name = _path(match[3])
        if "/" in name:
            parent, name = name.rsplit("/", 1)
            if "/" + parent.removeprefix("/") != destination:
                raise ValueError(f"Expected sample:ls for {destination} only.")
        key = _key(name)
        if not key or key in names:
            raise ValueError(f"Ambiguous {destination} listing.")
        names.add(key)
    return names


def sample_queue(samples: list[dict], ram_listing: str, incoming_listing: str, *, destination: str) -> list[dict]:
    """Plan WAV uploads only for evidenced empty RAM. No device index is selected here.

    The caller must supply successful, complete listings and check each readback
    before the next write. An empty listing means a successful empty ls of the chosen folder.
    Elektroid's ram:ul has a fixed destination. Never suggest it for a different path.
    """
    destination = destination_path(destination)
    if _inventory(ram_listing):
        raise ValueError("Expected a new project with empty VIEW RAM. No existing sample may be replaced.")
    existing = _listed_names(incoming_listing, destination)
    if not isinstance(samples, list) or not all(isinstance(s, dict) for s in samples):
        raise ValueError("Expected validated sample rows.")
    # Reuse the WAV name, number, frame and digest validation of the remapper.
    match_ram(samples, [{"number": s.get("number"), "file": s.get("file")} for s in samples])
    queue = []
    for number, sample in enumerate(samples, 1):
        name = sample["file"]
        if sample["number"] != number:
            raise ValueError(f"Expected consecutive VIEW RAM {number:03}.")
        stem = _path(name[:-4])
        if _key(name) in existing:
            raise ValueError(f"{destination} already contains {stem}. Content cannot be inferred from its name.")
        upload_argv = None
        if destination == "/incoming":
            upload_argv = ["elektroid-cli", "elektron:ram:ul", name, f"{{device}}:/{number}"]
        queue.append(
            {
                "number": number,
                "file": name,
                "expected_path": decode_path(encode_path(f"{destination}/{stem}")),
                "content_verified": False,
                "upload_argv": upload_argv,
                "verify_argv": ["elektroid-cli", "elektron:ram:ls", "{device}:/"],
            }
        )
    return queue


def verify_sample_step(queue: list[dict], number: int, ram_listing: str) -> None:
    """Check all assigned paths after one planned upload. Does not verify audio."""
    if type(number) is not int or not 1 <= number <= len(queue):
        raise ValueError("Unexpected sample step.")
    expected = {step["number"]: step["expected_path"] for step in queue[:number]}
    if _inventory(ram_listing) != expected:
        raise ValueError(f"Stop after {number:03}: unexpected VIEW RAM assignment.")


def transfer_samples(samples: list[dict], audio_dir: Path, *, destination: str, ram, incoming, upload, download) -> int:
    """Run a new-project queue with caller-owned operations. No hardware adapter.

    ram() and incoming() return successful complete listings. upload(step, wav)
    consumes the checked bytes, download(number) returns the assigned sample's WAV.
    Never overwrite, retry or continue on a mismatched path or PCM readback.
    """
    destination = destination_path(destination)
    queue = sample_queue(samples, ram(), incoming(), destination=destination)
    for sample, step in zip(samples, queue, strict=True):
        number, name, frames = step["number"], step["file"], sample["frames"]
        try:
            wav = verified_wav(audio_dir, sample)
            if _key(name) in _listed_names(incoming(), destination):
                raise ValueError("destination appeared after planning")
            if number == 1:
                if _inventory(ram()):
                    raise ValueError("VIEW RAM is no longer empty")
            else:
                verify_sample_step(queue, number - 1, ram())
            if upload(step.copy(), wav) is False:
                raise ValueError("upload rejected")
            verify_sample_step(queue, number, ram())
            result = download(number)
            if not isinstance(result, bytes) or pcm_payload(result, frames, name) != pcm_payload(wav, frames, name):
                raise ValueError("PCM readback mismatch")
        except Exception as exc:
            raise ValueError(f"Stopped at {number:03} ({name}): {exc or type(exc).__name__}") from exc
    return len(queue)


def simulate_samples(samples: list[dict], audio_dir: Path, *, destination: str | None = None) -> dict:
    """Rehearse just the upload flow against explicit, virtual empty memory."""
    destination = "/Simulation" if destination is None else destination_path(destination)
    memory = {}

    def ram():
        return "\n".join(
            f"F {len(memory[n][1])}B {n:03} {memory[n][0]}" if n in memory else f"F 0B {n:03}"
            for n in range(1, MAX_SAMPLES + 1)
        )

    def incoming():
        return "\n".join(f"F {len(data)}B 00000000 {path}" for path, data in memory.values())

    def upload(step, data):
        memory[step["number"]] = (step["expected_path"], data)

    count = transfer_samples(
        samples,
        audio_dir,
        destination=destination,
        ram=ram,
        incoming=incoming,
        upload=upload,
        download=lambda n: memory[n][1],
    )
    return {
        "mode": "simulation",
        "destination": destination,
        "sent": False,
        "device_verified": False,
        "confirmed": count,
    }
