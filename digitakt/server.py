"""Single stdio server for the original Digitakt as MIDI clock master."""

import asyncio
import csv
import hashlib
import json
import time
from typing import Annotated, Literal

import mido
from anyio import from_thread, move_on_after
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import NoBackChannelError
from mcp.types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult, ToolAnnotations
from pydantic import BaseModel, Field

from . import (
    archive_files,
    direct,
    inventory,
    midi,
    midi_io,
    nrpn,
    pattern_progress,
    pattern_upload,
    project_payload,
    project_songs,
    sample_batch,
    sample_readback,
    sample_replace,
    sample_upload,
    saved_project,
    shared_fx,
    song_upload,
)
from .drive_target import QUESTION, destination_path
from .fx import inspect_sends, plan_effects
from .midi import CC, PORT, unique
from .pattern_builder import parse_dtprj_file
from .pattern_fx import inspect_shared, patch_shared
from .pattern_queue import simulate_patterns
from .patterns import decode_pattern, index_of
from .project_archive import audit_archive
from .projects import local_file, pattern_packets, stored_patterns
from .samples import references
from .songs import plan_mutes
from .storage import parse_ram, sample_queue, simulate_samples
from .storage_wire import open_reader
from .transfer import prepare

app = MCPServer(
    "digitakt",
    instructions=(
        "Digitakt Mk1 is clock master. Verify channel and original values before sending. "
        "Use explicit bank/pattern addresses. Ask the user for the +Drive destination before sample uploads. "
        "Use only their choice for this transfer, including resume. Never infer a folder or silently use a default. "
        "SONG MODE writes create a separate saved project. Ask before writing to a free project number. "
        "Verify the first pattern alone, then prefer preview_pattern_batch for approved post-pilot addresses. "
        "Preview archive builds and obtain permission for the new local output before writing."
    ),
)
LISTENS = ToolAnnotations(read_only_hint=True, open_world_hint=True)
READS = ToolAnnotations(read_only_hint=True, open_world_hint=False)
SETS = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True)
Channel = Annotated[int, Field(strict=True, ge=1, le=16)]
Value = Annotated[int, Field(strict=True, ge=0, le=127)]
Confirm = Annotated[bool, Field(strict=True)]
ProjectNumber = Annotated[int, Field(strict=True, ge=1, le=128)]


@app.tool(annotations=READS, structured_output=False)
def list_controls() -> str:
    """Named controls as [CC, min, max]. Equal CCs are aliases. Source E/F/G depend on the machine."""
    return json.dumps({k: [n, 0, 127] for k, n in CC.items()})


@app.tool(annotations=LISTENS, structured_output=False)
def identify() -> str:
    """Send only Universal MIDI Identity Request. A timeout does not imply a missing device."""
    return json.dumps({"reply": midi.request_identity()})


@app.tool(annotations=LISTENS, structured_output=False)
def ports() -> str:
    """Count matching MIDI endpoints without sending anything."""
    return json.dumps(
        {
            "port": PORT,
            "inputs": mido.get_input_names().count(PORT),  # ty: ignore[missing-attribute]
            "outputs": mido.get_output_names().count(PORT),  # ty: ignore[missing-attribute]
        }
    )


@app.tool(annotations=LISTENS, structured_output=False)
async def observe(seconds: Annotated[int, Field(strict=True, ge=1, le=30)] = 5) -> str:
    """Observe incoming Clock, raw CC changes and decoded NRPN. CC names are possible meanings only.
    Auto channel does not identify a track. A single physical move can produce multiple CC messages.
    """
    name = unique(mido.get_input_names())
    state = {}
    decoded = {}
    decoder = nrpn.Decoder()
    ticks = 0
    first = last = 0.0
    with midi.input_port(name) as src:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            msg = src.poll()
            if msg is None:
                await asyncio.sleep(0.002)
                continue
            event = decoder.feed(msg)
            if event:
                decoded[event["channel"], event["msb"], event["lsb"]] = event
            if msg.type == "clock":
                last = time.monotonic()
                if not ticks:
                    first = last
                ticks += 1
            elif msg.type == "control_change":
                ch, cc, v = msg.channel + 1, msg.control, msg.value
                item = state.setdefault(
                    (ch, cc),
                    {
                        "channel": ch,
                        "cc": cc,
                        "first": v,
                        "min": v,
                        "max": v,
                        "count": 0,
                        "possible_names": nrpn.CC_HINTS.get(cc, ()),
                    },
                )
                item["value"] = v
                item["count"] += 1
                item["min"] = min(item["min"], v)
                item["max"] = max(item["max"], v)
    bpm = round(60 * (ticks - 1) / (24 * (last - first)), 1) if ticks >= 24 and last > first else None
    return json.dumps(
        {
            "ticks": ticks,
            "average_bpm": bpm,
            "observed_cc": list(state.values()),
            "observed_nrpn": list(decoded.values()),
        }
    )


@app.tool(annotations=READS, structured_output=False)
def list_nrpn(scope: Literal["track", "fx"] | None = None) -> str:
    """List named Mk1 parameters by scope, NRPN address, and corresponding CC. Fine CC only for LFO depth."""
    return json.dumps(
        {
            p.name: {"scope": p.scope, "nrpn": [p.msb, p.lsb], "cc": p.cc, "fine_cc": p.fine_cc}
            for p in nrpn.PARAMETERS
            if scope is None or scope == p.scope
        }
    )


@app.tool(annotations=SETS, structured_output=False)
def control_nrpn(
    name: str, scope: Literal["track", "fx"], channel: Channel, value: Value, fine: Value = 0, send: Confirm = False
) -> str:
    """Preview one NRPN sequence, with raw 7-bit value and optional LFO depth fine byte.
    Verify track channel or FX CONTROL CH (must be enabled). Record original value before requesting send=true.
    Transmission does not confirm application. No clock or transport.
    """
    batch = nrpn.encode(name, scope, channel, value, fine)
    if send is True:
        midi.send_controls(batch)
    return json.dumps({"sent": send, "messages": [m.hex() for m in batch]})


@app.tool(annotations=SETS, structured_output=False)
def set_parameters(channel: Channel, values: dict[str, Value], send: Confirm = False) -> str:
    """Preview a batch of named CCs for one verified channel. Note original values before send=true.
    Validation precedes sending. A transmission error can leave some controls changed.
    """
    batch = midi.messages(channel, values)
    if send is True:
        midi.send_controls(batch)
    return json.dumps({"sent": send, "messages": [msg.hex() for msg in batch]})


@app.tool(annotations=SETS, structured_output=False)
def control(name: str, channel: Channel, value: Value, send: Confirm = False) -> str:
    """Preview one named control. Send only on explicit request after recording the original value."""
    result = json.loads(set_parameters(channel, {name: value}, send))
    return json.dumps({"sent": result["sent"], "hex": result["messages"][0]})


@app.tool(annotations=LISTENS, structured_output=False)
def read_pattern(pattern: str, request: Confirm = False) -> str:
    """Preview an explicit Mk1 address A01–H16. With request=true, query one stored pattern via SysEx.
    No project selection, transport or write. Check the active project and stop the sequencer first.
    """
    index = index_of(pattern)
    if request is not True:
        return json.dumps({"bank": pattern[0], "pattern": pattern, "requested": False})
    with midi.EXCHANGE:
        source = unique(mido.get_input_names())
        dest = unique(mido.get_output_names())
        with midi.input_port(source) as src, mido.open_output(dest, autoreset=False) as dst:
            packet = midi_io.read_packet(index + 1, src, dst)
    raw, summary, _ = decode_pattern(packet)
    return json.dumps(
        {**summary, "shared_fx": inspect_shared(raw), "packet_sha256": hashlib.sha256(packet).hexdigest()}
    )


@app.tool(annotations=READS, structured_output=False)
def inspect_pattern(path: str, pattern: str) -> str:
    """Inspect one A01–H16 pattern from a local Mk1 v9 .syx under DIGITAKT_ROOT. No MIDI.
    Stored trigs and SAMP numbers do not account for mutes, conditions or sample names.
    """
    index_of(pattern)
    for item in stored_patterns(path):
        if item["pattern"] == pattern:
            return json.dumps(item)
    raise ToolError(f"{pattern} is absent from this file.")


@app.tool(annotations=READS, structured_output=False)
def sample_usage(path: str) -> str:
    """Map stored SAMP numbers to tracks and lock steps in one local .syx file under DIGITAKT_ROOT.
    Not a project inventory. Never infer unused RAM numbers from this subset.
    """
    return json.dumps(references(stored_patterns(path)))


@app.tool(annotations=READS, structured_output=False)
def project_samples(path: str, audit: Confirm = False, decode_project: Confirm = False) -> str:
    """List metadata and sample files from a local Transfer .dtprj manifest under DIGITAKT_ROOT.
    audit=true checks ZIP integrity and WAV headers. decode_project=true includes the audit and
    reads the 1.51/0088 Mk1 project layout. Sample links are candidates, not current device state.
    No extraction to disk, editing, import or MIDI. Manifest order does not establish VIEW RAM numbers.
    """
    source = local_file(path, ".dtprj")
    if audit or decode_project:
        try:
            return json.dumps(audit_archive(source, decode_project=decode_project), separators=(",", ":"))
        except (OSError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
    info = parse_dtprj_file(str(source))
    return json.dumps({key: info[key] for key in ("firmware", "product_type", "samples")})


@app.tool(annotations=LISTENS, structured_output=False)
def read_saved_songs(
    project: Annotated[str, Field(strict=True, min_length=1, max_length=32)],
    song: Annotated[int, Field(strict=True, ge=1, le=16)] | None = None,
    request: Confirm = False,
    manifest: str | None = None,
    project_number: ProjectNumber | None = None,
    track: ProjectNumber | None = None,
) -> str:
    """Read SONG MODE from one named, already saved Mk1 project on +Drive. Preview unless request=true.
    Stop the sequencer. No selection, save, playback, writing or WAV transfer. Unsaved edits are excluded.
    Omit song for all 16 row counts, or give one song number for row details. Add a manifest to compare
    with the same numbered Act or set track to compare one TRACK NO. Supply project_number for duplicate names.
    Stored row BPM only. Global tempo, swing, labels and sound are excluded.
    """
    try:
        saved_project._key(project)
        if track is not None and manifest is None:
            raise ValueError("TRACK NO comparison requires a manifest and song number.")
        report = {"requested": request, "sent": False, "source": "saved_project", "song": song}
        if manifest is not None:
            if song is None:
                raise ValueError("Select one song to compare with the corresponding Act.")
            plan = prepare(manifest)
            guide = direct._guide(plan, song) if track is None else song_upload.track_guide(plan, track)
            report.update(manifest_sha256=plan.manifest_sha256, expected_rows=len(guide["rows"]))
        if not request:
            return json.dumps(report)
        with sample_upload._gate, saved_project.open_reader() as reader:
            if project_number is None:
                number = saved_project.resolve(reader, project)
                payload = saved_project.read_saved(reader, project)
            else:
                number = project_number
                payload = saved_project.read_saved(reader, project, number=number)
        raw = project_payload.decode_saved(payload, number)
        result = project_songs.describe_songs(raw, song)
        if manifest is not None:
            if prepare(manifest).manifest_sha256 != plan.manifest_sha256:
                raise ValueError("Source set changed during comparison.")
            result["comparison"] = project_songs.compare_guide(result, guide)
        return json.dumps(
            {
                **report,
                **result,
                "project_number": number,
                "build": "0089",
                "project_crc_verified": True,
                "project_saved": False,
                "playback_verified": False,
                "includes_unsaved_edits": False,
            },
            separators=(",", ":"),
        )
    except (OSError, ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc


Listing = Annotated[str, Field(strict=True, max_length=262144)]
SampleNumber = Annotated[int, Field(strict=True, ge=1, le=127)]


@app.tool(annotations=LISTENS, structured_output=False)
def list_drive(path: str = "/", request: Confirm = False, resolve_names: Confirm = False) -> str:
    """Preview an absolute +Drive directory. Set request=true to list it via read-only Mk1 SysEx.

    With resolve_names=true, look up one candidate path per file by device hash and size
    (at most 127 files). The candidate may be in another directory. No audio or writes.
    """
    try:
        path = inventory.directory_path(path)
        if request is not True:
            return json.dumps({"requested": False, "path": path, "resolve_names": resolve_names})
        with open_reader() as reader:
            version = inventory.firmware(reader)
            entries = inventory.drive(reader, path, resolve_names)
        return json.dumps({"requested": True, "firmware": version, "path": path, "entries": entries})
    except (OSError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=LISTENS, structured_output=False)
def read_view_ram(request: Confirm = False, manifest: str | None = None, destination: str | None = None) -> str:
    """Set request=true to read current Mk1 VIEW RAM twice and resolve names by device hash and size.

    Optional local Transfer.sha256 under DIGITAKT_ROOT checks name matches.
    Supply destination to also check files in the chosen +Drive folder.
    No audio or writes. Free numbers do not establish project identity, protection or permission.
    """
    try:
        if destination is not None:
            destination = destination_path(destination)
        if request is not True:
            return json.dumps({"requested": False, "manifest": manifest, "destination": destination})
        plan = prepare(manifest) if manifest is not None else None
        with open_reader() as reader:
            version = inventory.firmware(reader)
            result = inventory.read_ram(reader)
            if plan is not None:
                result["comparison"] = inventory.compare_plan(reader, plan, result, destination)
        return json.dumps({"requested": True, "firmware": version, **result}, separators=(",", ":"))
    except (OSError, ValueError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=LISTENS, structured_output=False)
def verify_sample(
    path: str | None = None,
    ram_number: SampleNumber | None = None,
    manifest: str | None = None,
    number: SampleNumber | None = None,
    request: Confirm = False,
) -> str:
    """Read one unprotected Mk1 sample by absolute +Drive path OR occupied VIEW RAM number.

    With request=true return a PCM digest, no audio. To compare every PCM byte, supply both
    a local Transfer.sha256 and its planned sample number. No playback, saving or device writes.
    """
    try:
        if (path is None) == (ram_number is None):
            raise ValueError("Specify either path or ram_number.")
        if path is not None:
            path = inventory.directory_path(path)
            if path == "/":
                raise ValueError("Expected a +Drive file.")
        if (manifest is None) != (number is None):
            raise ValueError("Provide manifest and number together.")
        if request is not True:
            return json.dumps({"requested": False, "path": path, "ram_number": ram_number, "number": number})
        plan = prepare(manifest) if manifest is not None else None
        expected = sample_readback.local_pcm(plan, number) if plan is not None else None
        with open_reader(timeout=120) as reader:
            version = inventory.firmware(reader)
            result = sample_readback.verify(reader, path, ram_number, expected)
        if plan is not None:
            result.update(number=number, manifest_sha256=plan.manifest_sha256)
        return json.dumps({"requested": True, "firmware": version, **result})
    except (OSError, ValueError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


class FolderChoice(BaseModel):
    destination: str = Field(title="Папка на +Drive", min_length=1, max_length=1023)


Destination = Annotated[
    str,
    Field(
        strict=True,
        min_length=1,
        max_length=1023,
        description="User's +Drive folder for this transfer. Ask first. Omit to ask interactively. No default.",
    ),
]


async def _choose_destination(ctx: Context, destination: str | None) -> str | InputRequiredResult | None:
    if destination is not None:
        return destination_path(destination)
    if ctx.input_responses is not None:
        response = ctx.input_responses.get("folder")
        if not isinstance(response, ElicitResult) or response.action != "accept" or not response.content:
            raise ToolError("Выбор папки отменён. Ничего не отправлено.")
        return destination_path(FolderChoice.model_validate(response.content).destination)

    caps = ctx.session.client_capabilities
    elicitation = caps.elicitation if caps else None
    if elicitation is None or (elicitation.form is None and elicitation.url is not None):
        return None
    if (ctx.protocol_version or "") >= "2026-07-28":
        form = ElicitRequestFormParams(message=QUESTION, requested_schema=FolderChoice.model_json_schema())
        return InputRequiredResult(input_requests={"folder": ElicitRequest(params=form)})
    try:
        answer = await ctx.elicit(message=QUESTION, schema=FolderChoice)
    except NoBackChannelError:
        return None
    if answer.action != "accept" or not answer.data:
        raise ToolError("Выбор папки отменён. Ничего не отправлено.")
    return destination_path(answer.data.destination)


def _ask_folder() -> str:
    return json.dumps(
        {
            "sent": False,
            "requested": False,
            "needs_destination": True,
            "question": QUESTION,
            "next": "Ask the user and repeat this preview with their destination. Do not select one for them.",
        },
        ensure_ascii=False,
    )


@app.tool(annotations=LISTENS, structured_output=False)
async def preview_sample_upload(
    ctx: Context,
    number: SampleNumber,
    manifest: str | None = None,
    diagnostic: Confirm = False,
    request: Confirm = False,
    destination: Destination | None = None,
) -> str | InputRequiredResult:
    """Preview ONE sample at its planned VIEW RAM number. No writes. Choose a verified local Transfer.sha256
    or diagnostic=true with number=127 for a 100 ms technical test. request=true reads device state.
    An eligible live preview returns a single-use ID, valid for five minutes in this server only.
    Empty VIEW RAM cannot prove project identity or write protection. Ask the user before writing.
    """
    try:
        destination = await _choose_destination(ctx, destination)
        if isinstance(destination, InputRequiredResult):
            return destination
        if destination is None:
            return _ask_folder()
        return json.dumps(sample_upload.preview(manifest, number, diagnostic, request, destination=destination))
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=WRITES, structured_output=False)
def upload_sample(
    confirmation_id: Annotated[str, Field(strict=True, min_length=32, max_length=32)],
    number: SampleNumber,
    project_confirmed: Confirm = False,
    send: Confirm = False,
) -> str:
    """Write ONE new +Drive file and assign VIEW RAM. Set WAVs require a dedicated empty project.
    Only the explicit 127 MCP TEST diagnostic allows a populated project, with unused number 127.
    Requires a live preview and explicit user approval of that file, project and number. Confirm project on
    device and stop sequencer first. Both flags must be true. Never retry automatically. Partial changes may
    remain on failure. No delete, project save, track selection, program change, transport or pattern write.
    """
    try:
        return json.dumps(sample_upload.upload(confirmation_id, number, project_confirmed, send))
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=LISTENS, structured_output=False)
async def preview_sample_batch(
    ctx: Context,
    manifest: str,
    destination: Destination | None = None,
    request: Confirm = False,
    simulate: Confirm = False,
    resume: Confirm = False,
    limit: SampleNumber = 127,
    drive_only: Confirm = False,
) -> str | InputRequiredResult:
    """Validate a batch locally. simulate=true runs real protocol frames against one virtual Mk1, without ports.
    request=true instead reads the device, checks the entire set and previews up to limit steps.
    Set drive_only=true for +Drive files only and no RAM assignments, even with a populated project.
    Only resume=true may reuse existing matching audio. No writes. Verify a dedicated project before assigning RAM.
    """
    try:
        destination = await _choose_destination(ctx, destination)
        if isinstance(destination, InputRequiredResult):
            return destination
        if destination is None:
            return _ask_folder()
        return json.dumps(
            sample_batch.preview(
                manifest,
                request=request,
                simulate=simulate,
                resume=resume,
                limit=limit,
                drive_only=drive_only,
                destination=destination,
            )
        )
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=WRITES, structured_output=False)
def upload_sample_batch(
    confirmation_id: Annotated[str, Field(strict=True, min_length=32, max_length=32)],
    project_confirmed: Confirm = False,
    send: Confirm = False,
    drive_only: Confirm = False,
) -> str:
    """Execute a reviewed batch in order. Match drive_only to preview. True writes +Drive files only.
    Obtain explicit user approval for the set and destination. Use a dedicated project for RAM assignments.
    Confirm a stopped sequencer. Both project_confirmed and send must be true. Never auto-retry a partial upload. No save or transport.
    """
    try:
        return json.dumps(
            sample_batch.upload(confirmation_id, project_confirmed=project_confirmed, send=send, drive_only=drive_only)
        )
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


Token = Annotated[str, Field(strict=True, min_length=32, max_length=32)]
SharedSettings = dict[str, dict[str, Value]]


ArchiveSelection = Annotated[list[str], Field(min_length=1, max_length=128)]
LOCAL_COPY = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)


def _archive_result(source, output, manifest, patterns, shared_fx, preview_sha256=None):
    try:
        return json.dumps(archive_files.assemble(
            source, output, manifest=manifest, patterns=patterns, shared_fx=shared_fx, preview_sha256=preview_sha256
        ), separators=(",", ":"))
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=READS, structured_output=False)
def preview_project_archive(
    source: str,
    output: str,
    manifest: str | None = None,
    patterns: ArchiveSelection | None = None,
    shared_fx: SharedSettings | None = None,
) -> str:
    """Rebuild a local Mk1 Transfer 1.0 / OS 1.51 build 0088 .dtprj in memory. No writes or MIDI.
    Supply relative paths under DIGITAKT_ROOT and a new output name. Without a manifest this repacks only.
    A Transfer.sha256 adds selected patterns (all if omitted) with optional shared FX to known blank addresses.
    This needs empty song records and matching bundled PCM. WAVs, assignments and SONG MODE stay unchanged.
    Show the output and edits for approval. Import through Elektron Transfer remains unverified.
    """
    return _archive_result(source, output, manifest, patterns, shared_fx)


@app.tool(annotations=LOCAL_COPY, structured_output=False)
def build_project_archive(
    source: str,
    output: str,
    preview_sha256: Annotated[str, Field(strict=True, pattern=r"^[a-f0-9]{64}$")],
    manifest: str | None = None,
    patterns: ArchiveSelection | None = None,
    shared_fx: SharedSettings | None = None,
    write: Confirm = False,
) -> str:
    """After approval repeat exactly the preview arguments, add its preview_sha256 and write=true.
    Create a verified new local .dtprj only. Never overwrite, import or use MIDI. WAVs and songs stay unchanged.
    """
    if write is not True:
        raise ToolError("Writing a new local archive requires explicit approval and write=true.")
    return _archive_result(source, output, manifest, patterns, shared_fx, preview_sha256)


@app.tool(annotations=LISTENS, structured_output=False)
def preview_song_upload(
    project: Annotated[str, Field(strict=True, min_length=1, max_length=32)],
    manifest: str | None = None,
    target_number: ProjectNumber | None = None,
    project_number: ProjectNumber | None = None,
    track: ProjectNumber | None = None,
    act: Channel | None = None,
    copy_name: str | None = None,
    shared_fx: SharedSettings | None = None,
    diagnostic: Confirm = False,
    request: Confirm = False,
) -> str:
    """Preview experimental Mk1 SONG MODE import into a separate saved project. Offline by default.
    Use a saved source name and optionally its number. Choose one TRACK NO as SONG 1, an Act as its
    matching SONG, or all Acts. For two test rows on a disposable empty source use diagnostic without a set.
    With explicit read approval and exclusive access, request=true lists free numbers if target_number is omitted.
    Supply a free target_number to verify kits. Optional copy_name is a distinct 1–15 character uppercase name,
    otherwise the copy retains the source name. shared_fx must match any earlier FX changes. No USB writes.
    """
    try:
        return json.dumps(song_upload.preview(
            project, manifest, target_number=target_number, project_number=project_number, track=track,
            act=act, copy_name=copy_name, shared_fx=shared_fx, diagnostic=diagnostic, request=request,
        ))
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=WRITES, structured_output=False)
def upload_songs(confirmation_id: Token, project_confirmed: Confirm = False, send: Confirm = False) -> str:
    """Create one experimental saved +Drive project copy with SONG MODE and verify both projects.
    Require explicit user approval of saved source, free target number, stopped sequencer and exclusive USB access.
    Both flags must be true. Never auto-retry, overwrite, select, play, delete or save the active project.
    """
    try:
        return json.dumps(song_upload.upload(confirmation_id, project_confirmed=project_confirmed, send=send))
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


def _pattern_notifications(ctx, last_stage):
    """Use the SDK worker thread. Count events monotonically across unequal stages."""
    count = 0
    connected = True

    async def notify(event):
        nonlocal connected
        final = event["stage"] == last_stage and event["done"] == event["total"]
        with move_on_after(0.5) as scope:
            await ctx.report_progress(count, count if final else None, pattern_progress.format_event(event))
        if scope.cancel_called:
            connected = False

    def emit(event):
        nonlocal count
        if connected:
            count += 1
            from_thread.run(notify, event)

    return pattern_progress.listen(emit)


def preview_pattern_upload(
    manifest: str,
    patterns: Annotated[list[str], Field(min_length=1, max_length=16)],
    shared_fx: SharedSettings | None = None,
    request: Confirm = False,
    template_a01_sha256: Annotated[str, Field(strict=True, pattern=r"^[a-f0-9]{64}$")] | None = None,
) -> str:
    """Preview 1–16 adjacent addresses in one bank of a dedicated Mk1 project.
    Transfer the first manifest pattern alone before later addresses. Optional shared_fx uses stored values.
    request=true verifies all assigned PCM, unchanged patterns and an idle link with CLOCK SEND.
    For pilot A01 alone, template_a01_sha256 can pin the complete original SysEx packet of the
    recognized unnamed template variant. Use only a separately reviewed copy with explicit approval.
    Check the project and stopped sequencer yourself. Do not select or edit patterns during the exchange.
    """
    try:
        return json.dumps(
            pattern_upload.preview(
                manifest, patterns, shared_fx=shared_fx, request=request, template_a01_sha256=template_a01_sha256
            )
        )
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(
    name="preview_pattern_upload",
    description=preview_pattern_upload.__doc__,
    annotations=LISTENS,
    structured_output=False,
)
def _preview_pattern_upload(
    ctx: Context,
    manifest: str,
    patterns: Annotated[list[str], Field(min_length=1, max_length=16)],
    shared_fx: SharedSettings | None = None,
    request: Confirm = False,
    template_a01_sha256: Annotated[str, Field(strict=True, pattern=r"^[a-f0-9]{64}$")] | None = None,
) -> str:
    with _pattern_notifications(ctx, "pcm"):
        return preview_pattern_upload(manifest, patterns, shared_fx, request, template_a01_sha256)


@app.tool(annotations=LISTENS, structured_output=False)
def preview_pattern_batch(
    ctx: Context,
    manifest: str,
    patterns: Annotated[list[str], Field(min_length=1, max_length=127)],
    shared_fx: SharedSettings | None = None,
    request: Confirm = False,
) -> str:
    """Fast post-pilot transfer of one or more banks. Explicit ascending addresses, adjacent within each bank.
    Exclude the verified pilot. Use request=true for read-only device checks of addresses, VIEW RAM and +Drive.
    No PCM is verified until upload_patterns verifies every sample once before the first write in one session.
    Get approval of all listed addresses. Never run other transfers or edit the instrument during a batch.
    """
    try:
        with _pattern_notifications(ctx, "preview"):
            return json.dumps(pattern_upload.preview_batch(manifest, patterns, shared_fx=shared_fx, request=request))
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


def upload_patterns(confirmation_id: Token, project_confirmed: Confirm = False, send: Confirm = False) -> str:
    """After explicit user approval, consume a preview of empty pattern destinations in a dedicated project.
    Accepts a strict preview or a post-pilot batch. Confirm the project, stopped sequencer and every bank and range.
    Verify all PCM in this session before the first write.
    Back up original packets under work/digitakt-backups. Read back before advancing. No SAVE, retry or transport.
    """
    try:
        return json.dumps(pattern_upload.upload(confirmation_id, project_confirmed=project_confirmed, send=send))
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(name="upload_patterns", description=upload_patterns.__doc__, annotations=WRITES, structured_output=False)
def _upload_patterns(
    ctx: Context, confirmation_id: Token, project_confirmed: Confirm = False, send: Confirm = False
) -> str:
    with _pattern_notifications(ctx, "final"):
        return upload_patterns(confirmation_id, project_confirmed, send)


@app.tool(annotations=LISTENS, structured_output=False)
async def preview_sample_change(
    ctx: Context,
    manifest: str,
    number: SampleNumber,
    wav: str,
    restore: Confirm = False,
    request: Confirm = False,
    destination: Destination | None = None,
) -> str | InputRequiredResult:
    """Plan a single alternate WAV under DIGITAKT_ROOT for an occupied VIEW RAM number in a complete set.
    The change affects every reference to that number. restore=true plans return to the original audio.
    request=true verifies the actual assignments and PCM. This does not identify the active project.
    """
    try:
        destination = await _choose_destination(ctx, destination)
        if isinstance(destination, InputRequiredResult):
            return destination
        if destination is None:
            return _ask_folder()
        return json.dumps(
            sample_replace.preview(manifest, number, wav, restore=restore, request=request, destination=destination)
        )
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=WRITES, structured_output=False)
def change_sample(confirmation_id: Token, project_confirmed: Confirm = False, send: Confirm = False) -> str:
    """Experimental. Reassign one occupied VIEW RAM number after explicit approval and a live preview.
    Confirm the dedicated project and stopped sequencer. Keep both +Drive files. No delete, unload or save.
    If rejected, stop and inspect before any other operation.
    """
    try:
        return json.dumps(sample_replace.upload(confirmation_id, project_confirmed=project_confirmed, send=send))
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=LISTENS, structured_output=False)
def check_transfer(
    manifest: str,
    destination: Destination | None = None,
    request: Confirm = False,
    simulate: Confirm = False,
    shared_fx: SharedSettings | None = None,
    act: Annotated[int, Field(strict=True, ge=1, le=16)] | None = None,
) -> str:
    """Plan the direct transfer. Optional act provides final SONG EDIT row mute states for manual entry.
    simulate=true rehearses resuming PCM uploads, backups and pattern readback in one virtual Mk1.
    request=true instead reads assigned PCM and all planned patterns on a stopped Mk1. No device writes.
    Full comparisons may take several minutes. No verification of song playback or project saving.
    """
    try:
        return json.dumps(
            direct.check(
                manifest, request=request, simulate=simulate, shared_fx=shared_fx, act=act, destination=destination
            ),
            separators=(",", ":"),
        )
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=READS, structured_output=False)
def prepare_transfer(
    manifest: str,
    destination: Destination | None = None,
    view_ram: Annotated[list[dict], Field(max_length=127)] | None = None,
    ram_listing: Listing | None = None,
    readback: str | None = None,
    simulate: Confirm = False,
    shared_fx: dict[str, dict[str, Value]] | None = None,
) -> str:
    """Validate a local set under DIGITAKT_ROOT. No device I/O, writes, or transport.

    Pass the relative path to Transfer.sha256. Optionally supply observed VIEW RAM as
    [{number, file}, ...] or complete Elektroid ram:ls text, not both. Names cannot verify audio.
    Simulate new-project WAV assignments, pattern backups and readback in memory, or compare a
    local .syx export. Providing an existing inventory skips the simulated WAV upload.
    Optional shared_fx edits only affect in-memory packets for comparison and simulation.
    Example {"A01":{"delay_feedback":25}}. Use stored 0/1 for pingpong and pre/post switches.
    """
    if view_ram is not None and ram_listing is not None:
        raise ToolError("Supply either view_ram or ram_listing.")
    try:
        plan = prepare(manifest, parse_ram(ram_listing) if ram_listing is not None else view_ram)
        report = plan.report()
        if shared_fx is not None:
            if not shared_fx or shared_fx.keys() - plan.packets.keys():
                raise ValueError("Expected shared FX for one or more patterns in this set.")
            edits = {}
            for address, values in shared_fx.items():
                plan.packets[address], edits[address] = patch_shared(plan.packets[address], values)
            report["shared_fx_edits"] = edits
        if readback is not None:
            report["export_comparison"] = plan.compare_export(readback)
        if simulate:
            if not plan.mapped_by_name:
                report["sample_simulation"] = simulate_samples(plan.samples, plan.audio_dir, destination=destination)
            report["pattern_simulation"] = simulate_patterns(plan.packets)
        return json.dumps(report, separators=(",", ":"))
    except (OSError, ValueError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=READS, structured_output=False)
async def plan_sample_upload(
    ctx: Context, manifest: str, ram_listing: Listing, incoming_listing: Listing, destination: Destination | None = None
) -> str | InputRequiredResult:
    """Preview WAV assignments for a dedicated Mk1 project, using saved Elektroid listings only.

    Provide full RAM and chosen folder listings. incoming_listing means the chosen folder. Requires a
    verified local set. Does not launch Elektroid, access any port, upload or alter anything.
    """
    try:
        destination = await _choose_destination(ctx, destination)
        if isinstance(destination, InputRequiredResult):
            return destination
        if destination is None:
            return _ask_folder()
        plan = prepare(manifest)
        queue = sample_queue(plan.samples, ram_listing, incoming_listing, destination=destination)
        return json.dumps(
            {
                "sent": False,
                "device_verified": False,
                "manifest_sha256": plan.manifest_sha256,
                "queue": queue,
                "destination": destination,
            },
            separators=(",", ":"),
        )
    except (OSError, ValueError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=READS, structured_output=False)
def inspect_pattern_fx(path: str, pattern: str) -> str:
    """Inspect stored DEL/REV sends and per-step locks on T1–T8 in a local Mk1 v9 PatternKit.

    Specify bank and pattern (e.g. A01). Also read shared DELAY/REVERB values. No MIDI.
    """
    target = index_of(pattern)
    for packet in pattern_packets(path):
        if packet[9] == target:
            raw, summary, _ = decode_pattern(packet)
            return json.dumps(
                {"pattern": pattern, **inspect_sends(raw, summary), "shared_fx": inspect_shared(raw)},
                separators=(",", ":"),
            )
    raise ToolError(f"{pattern} is absent from this file.")


@app.tool(annotations=READS, structured_output=False)
def preview_fx(channel: Channel, values: dict[str, Value], original: dict[str, Value] | None = None) -> str:
    """Prepare a set of shared DELAY/REVERB NRPN values for an explicit FX CONTROL CH.

    Accepts raw 0–127 values for names listed by list_nrpn(scope="fx"). Pass the known
    original values for the same keys to preview restoration in reverse order. No send or save.
    """
    return json.dumps(plan_effects(channel, values, original), separators=(",", ":"))


@app.tool(annotations=SETS, structured_output=False)
def apply_fx(
    pattern: str,
    channel: Channel,
    values: dict[str, Value],
    original: dict[str, Value],
    restore: Confirm = False,
    target_confirmed: Confirm = False,
    send: Confirm = False,
) -> str:
    """Preview or apply shared DELAY/REVERB via NRPN to the manually selected pattern.
    Record originals. Verify the active pattern, FX CONTROL CH and GLOBAL FX/MIX off before confirming.
    Requires approval to send. restore=true uses original values in reverse order. No selection, save or audio check.
    """
    try:
        return json.dumps(
            shared_fx.run(
                channel, pattern, values, original, restore=restore, target_confirmed=target_confirmed, send=send
            )
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@app.tool(annotations=READS, structured_output=False)
def song_row_mute_plan(csv_text: Annotated[str, Field(strict=True, min_length=1, max_length=65536)]) -> str:
    """Plan Digitakt Mk1 SONG EDIT TRIG toggles offline. No files or MIDI.

    Paste CSV text with ROW,PTN,LEN,BPM,ROW MUTE. Tracks are T1-T8 and MIDI A-H,
    e.g. T1/B/H. Empty means none muted. Add CURRENT MUTE for actual per-row
    button presses. A repeat comparison applies only if that earlier row was copied.
    """
    try:
        return json.dumps(plan_mutes(csv_text), separators=(",", ":"))
    except (ValueError, csv.Error) as exc:
        raise ToolError(str(exc)) from exc


def main() -> None:
    app.run()


if __name__ == "__main__":
    main()
