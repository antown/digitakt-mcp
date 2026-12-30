"""Single-file Mk1 upload with a fresh inventory, explicit confirmation and PCM readback."""

import hashlib
import io
import secrets
import struct
import time
import wave
from dataclasses import dataclass, replace
from threading import Lock

import rtmidi

from . import inventory, midi, storage_wire
from .drive_listing import encode_path
from .drive_target import destination_path
from .ram_map import wav_stem
from .sample_map import DEVICE_SAMPLE_HEADER, RATE, pcm_payload
from .sample_readback import local_pcm, verify
from .storage_wire import BLOCK, Reader
from .transfer import prepare
from .upload_codec import load_args, sample_data, sample_path, write_blocks

DIAGNOSTIC = "127 MCP TEST.wav"
TTL = 300


@dataclass(frozen=True)
class Source:
    manifest: str | None
    number: int
    name: str
    wav_sha256: str
    manifest_sha256: str | None
    destination: str

    @property
    def path(self):
        return sample_path(self.name, self.destination)


def _diagnostic():
    """A fixed, low-level PCM byte test, 100 ms. No studio audio or disk output."""
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "NONE"))
        wav.writeframes(struct.pack("<4800h", *((i % 31) - 15 for i in range(4800))))
    return stream.getvalue()


def source(manifest: str | None, number: int, diagnostic: bool, destination: str):
    if (manifest is not None) == diagnostic or type(number) is not int:
        raise ValueError("Choose a local manifest or the explicit diagnostic test.")
    if diagnostic:
        if number != 127:
            raise ValueError("The diagnostic test uses only VIEW RAM 127.")
        wav = _diagnostic()
        item = Source(None, 127, DIAGNOSTIC, hashlib.sha256(wav).hexdigest(), None, destination)
        pcm = pcm_payload(wav, 4800, DIAGNOSTIC)
    else:
        plan = prepare(manifest)
        pcm = local_pcm(plan, number)
        row = plan.samples[number - 1]
        item = Source(manifest, number, row["file"], row["sha256"], plan.manifest_sha256, destination)
    load_args(item.path, number, item.destination)
    return item, pcm


def describe(item: Source, pcm) -> dict:
    length = DEVICE_SAMPLE_HEADER + len(pcm)
    return {
        "sent": False,
        "number": item.number,
        "file": item.name,
        "destination": item.destination,
        "path": item.path,
        "frames": len(pcm) // 2,
        "device_bytes": length,
        "blocks": (length + BLOCK - 1) // BLOCK,
        "wav_sha256": item.wav_sha256,
        "manifest_sha256": item.manifest_sha256,
    }


def _capacity(reply: bytes) -> int:
    if len(reply) != 17 or reply[0] != 1:
        raise ValueError("Missing or malformed storage statistics.")
    free, total = struct.unpack_from(">QQ", reply, 1)
    if total == 0 or free > total:
        raise ValueError("Invalid storage capacity.")
    return free


@dataclass(frozen=True)
class State:
    device: bytes
    version: str
    snapshot: bytes
    destination: str
    missing: tuple[str, ...]
    listing: tuple
    drive_free: int
    ram_free: int
    blockers: tuple[str, ...]


def capture(reader: Reader, destination: str | None = None) -> State:
    destination = destination_path(destination)
    """Gather only read-only evidence. This protocol does not identify the active project."""
    device = reader.device_id()
    if len(device) != 4 or device in (bytes(4), b"\xff" * 4):
        raise ValueError("Cannot bind this preview to a Digitakt.")
    version = inventory.firmware(reader)
    snapshot = reader.ram()
    inventory._decode_ram(snapshot)
    free = _capacity(reader.storage())
    ram = _capacity(reader.storage(ram=True))
    blockers = []
    if version != "1.51A":
        blockers.append("untested_firmware")
    listing, missing, conflict = inventory.destination_listing(reader, destination)
    if conflict:
        blockers.append("destination_unavailable")
    if snapshot != reader.ram():
        raise ValueError("Project changed during preflight.")
    catalog = tuple(sorted((e["name"], e["kind"], e["hash"], e["size"], e["protected"]) for e in listing))
    return State(device, version, snapshot, destination, missing, catalog, free, ram, tuple(blockers))


def inspect(reader: Reader, item: Source, size: int) -> State:
    state = capture(reader, item.destination)
    occupied, empty, tracks = inventory._decode_ram(state.snapshot)
    blockers = list(state.blockers)
    if item.number not in empty:
        blockers.append("number_in_use")
    if item.manifest is None:
        if item.number != 127 or item.name != DIAGNOSTIC:
            blockers.append("invalid_diagnostic")
        if any(track["number"] == 127 for track in tracks.values()):
            blockers.append("diagnostic_number_assigned_to_track")
    elif occupied:
        blockers.append("view_ram_not_empty")
    if state.drive_free < size + DEVICE_SAMPLE_HEADER:
        blockers.append("insufficient_drive_space")
    if state.ram_free < size:
        blockers.append("insufficient_ram")
    if any(wav_stem(e[0]).casefold() == item.path.split("/")[-1].casefold() for e in state.listing):
        blockers.append("file_exists")
    return replace(state, blockers=tuple(blockers))


@dataclass(frozen=True)
class Pending:
    item: Source
    state: State
    expires: float
    token: str


_pending: Pending | None = None
_gate = Lock()


def preview(manifest: str | None, number: int, diagnostic: bool, request: bool, *, destination=None) -> dict:
    global _pending
    item, pcm = source(manifest, number, diagnostic, destination_path(destination))
    report = describe(item, pcm)
    report["requested"] = request
    if request is not True:
        return report
    with _gate:
        _pending = None
        with storage_wire.open_reader() as reader:
            state = inspect(reader, item, len(pcm))
        report.update(
            firmware=state.version,
            drive_free=state.drive_free,
            ram_free=state.ram_free,
            occupied_before=len(inventory._decode_ram(state.snapshot)[0]),
            create_folders=list(state.missing),
            blockers=state.blockers,
            project_verified=False,
        )
        if not state.blockers:
            token = secrets.token_urlsafe(24)
            _pending = Pending(item, state, time.monotonic() + TTL, token)
            report.update(confirmation_id=token, expires_in_seconds=TTL)
    return report


class _Writer(Reader):
    """Only invoked after the two-phase MCP gate. Never erase, replace or assign a track."""

    guard_traffic = True

    def _checked(self, code, args):
        if code not in (0x11, 0x40, 0x42, 0x41, 0x19):
            raise ValueError("Unsupported sample operation.")
        reply = self._transact(code, args, storage_wire._frame)
        if reply[:1] != b"\x01":
            raise ValueError(f"Device did not acknowledge operation {code:#x}.")
        return reply

    def create_folder(self, path):
        self._checked(0x11, encode_path(destination_path(path)))

    def put(self, item, data):
        opened = self._checked(0x40, struct.pack(">I", len(data)) + encode_path(item.path))
        if len(opened) not in (5, 9) or (len(opened) == 9 and int.from_bytes(opened[5:], "big") not in (0, len(data))):
            raise ValueError(f"Unexpected writer response length or size ({len(opened)}, {opened[5:9].hex()}).")
        handle = struct.unpack_from(">I", opened, 1)[0]
        for block in write_blocks(handle, data):
            self._checked(0x42, block)
        # A writer close commits the upload. Never issue it after a failed block.
        self._checked(0x41, struct.pack(">II", handle, len(data)))

    def assign(self, item):
        self._checked(0x19, load_args(item.path, item.number, item.destination))
        self._settle()

    def _settle(self):
        time.sleep(1)


def _transfer(writer: _Writer, pending: Pending, pcm) -> dict:
    item = pending.item
    if time.monotonic() >= pending.expires:
        raise ValueError("Preview expired.")
    state = inspect(writer, item, len(pcm))
    if state.blockers or state != pending.state:
        raise ValueError(f"Device, RAM, space or {item.destination} changed since preview. No write sent.")
    if time.monotonic() >= pending.expires:
        raise ValueError("Preview expired.")
    result, _ = store_one(writer, item, pcm, state)
    return result


def store_one(writer: _Writer, item: Source, pcm, state: State, *, reuse=False, drive_only=False) -> tuple[dict, bytes]:
    """Execute one checked step and return the exact new RAM snapshot for the next step."""
    data = sample_data(pcm)
    if (
        state.blockers
        or item.destination != state.destination
        or (drive_only and reuse)
        or (not drive_only and item.number not in inventory._decode_ram(state.snapshot)[1])
    ):
        raise ValueError("Unsafe sample destination.")
    matches = [e for e in state.listing if wav_stem(e[0]).casefold() == item.path.split("/")[-1].casefold()]
    if bool(matches) != reuse or (reuse and matches[0][0] != item.path.split("/")[-1]):
        raise ValueError(f"Unexpected {item.destination} destination.")
    if capture(writer, item.destination) != state:
        raise ValueError(f"Device, VIEW RAM, space or {item.destination} changed before sample step.")
    stage = f"create {item.destination}"
    try:
        for index, folder in enumerate(state.missing):
            stage = f"create {folder}"
            writer.create_folder(folder)
            after = capture(writer, item.destination)
            if (
                after.missing != state.missing[index + 1 :]
                or after.blockers
                or after.listing
                or after.snapshot != state.snapshot
                or after.device != state.device
                or after.version != state.version
                or after.drive_free < len(data)
                or (not drive_only and after.ram_free < len(pcm))
            ):
                raise ValueError(f"Could not verify newly created {folder}.")
        if not reuse:
            stage = "write file"
            writer.put(item, data)
        stage = "read +Drive PCM"
        check = verify(writer, item.path, None, pcm)
        if not check["content_verified"]:
            raise ValueError("PCM on +Drive differs from the WAV.")
        stage = "confirm unchanged project"
        if writer.device_id() != state.device or writer.ram() != state.snapshot:
            raise ValueError("Device or VIEW RAM changed before assignment.")
        if drive_only:
            return {"sent": True, "file_check": check, "project_saved": False}, state.snapshot
        stage = "assign VIEW RAM"
        writer.assign(item)
        stage = "verify VIEW RAM"
        after = writer.ram()
        loaded, _, tracks = inventory._decode_ram(after)
        previous, _, original = inventory._decode_ram(state.snapshot)
        target = next((s for s in loaded if s["number"] == item.number), None)
        if (
            target is None
            or target["size"] != len(data)
            or target["hash"] != check["device_hash"]
            or [s for s in loaded if s["number"] != item.number] != previous
            or any(track["number"] != original[key]["number"] for key, track in tracks.items())
        ):
            raise ValueError("Unexpected VIEW RAM assignment or track change.")
        # A hash/size lookup may legitimately resolve another path. Check its audio too.
        assigned = verify(writer, None, item.number, pcm)
        if (
            not assigned["content_verified"]
            or assigned["device_hash"] != check["device_hash"]
            or writer.ram() != after
            or writer.device_id() != state.device
        ):
            raise ValueError("Assigned sample differs from the verified +Drive file.")
    except Exception as exc:
        raise ValueError(
            f"Stopped at {stage} for {item.path}. Changes may remain. Inspect before retrying. {exc}"
        ) from exc
    return {
        **describe(item, pcm),
        "sent": True,
        "created_folders": list(state.missing),
        "assignment": assigned,
        "project_saved": False,
        "preserved_samples": len(previous),
    }, after


def upload(confirmation_id: str, number: int, project_confirmed: bool, send: bool) -> dict:
    """Consume one live preview. Never retry a write, even on a timeout."""
    global _pending
    with _gate:
        pending = _pending
        if not pending or pending.token != confirmation_id or pending.item.number != number:
            raise ValueError("No matching live preview in this session.")
        if time.monotonic() >= pending.expires:
            _pending = None
            raise ValueError("Preview expired.")
        if send is not True:
            return {"sent": False, "number": number, "path": pending.item.path, "destination": pending.item.destination}
        if project_confirmed is not True:
            raise ValueError("Confirm the project and stopped sequencer on the device first.")
        _pending = None
        item, pcm = source(pending.item.manifest, number, pending.item.manifest is None, pending.item.destination)
        if item != pending.item:
            raise ValueError("Local WAV or manifest changed after preview.")
        with writer_session(120 + 0.3 * (len(pcm) // BLOCK + 1)) as writer:
            return _transfer(writer, pending, pcm)


def writer_session(timeout):
    # Mido's device enumeration can collapse duplicate output names.
    output = rtmidi.MidiOut()
    try:
        midi.unique(output.get_ports())
    finally:
        output.delete()
    return storage_wire._session(_Writer, timeout)
