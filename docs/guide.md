# Digitakt MCP operating guide

[Home](../README.md) · [Руководство на русском](../README.ru.md)

Use a local client with stdio support. Start with a dedicated folder in `DIGITAKT_ROOT` and grant the client access only to the files you want to use. File arguments below are relative to that folder. Paths, names and tool results are visible to your MCP client.

## Tool index

| Task | Tools |
| --- | --- |
| MIDI endpoints and incoming data | `ports`, `identify`, `observe` |
| Named controls | `list_controls`, `list_nrpn`, `control`, `control_nrpn`, `set_parameters` |
| Patterns and effects | `inspect_pattern`, `sample_usage`, `read_pattern`, `inspect_pattern_fx`, `preview_fx`, `apply_fx` |
| Transfer exports | `project_samples`, `preview_project_archive`, `build_project_archive` |
| Sample inventory | `list_drive`, `read_view_ram`, `verify_sample` |
| Set planning | `prepare_transfer`, `check_transfer`, `plan_sample_upload` |
| Single WAV | `preview_sample_upload`, `upload_sample` |
| Multiple WAVs | `preview_sample_batch`, `upload_sample_batch` |
| Replacement and restoration | `preview_sample_change`, `change_sample` |
| Pattern writes | `preview_pattern_upload`, `preview_pattern_batch`, `upload_patterns` |
| Song Mode | `song_row_mute_plan`, `read_saved_songs`, `preview_song_upload`, `upload_songs` |

## No device required

In a client, select the named tool and pass the JSON below. The file names refer to your own exports. These examples do not open MIDI ports.

**Inspect a pattern** · `inspect_pattern` reads one pattern from a local SysEx file. For bank A, pattern A01, use the following arguments. Repeat with `inspect_pattern_fx` to see shared FX and per-step sends.

```json
{"path": "Exports/Bank A.syx", "pattern": "A01"}
```

**Check a project** · `project_samples` can audit a Transfer ZIP, validate WAV headers and decode the known Mk1 0088 project structure. The manifest order does not determine VIEW RAM numbers.

```json
{"path": "Exports/Source.dtprj", "audit": true, "decode_project": true}
```

**Rehearse a set** · `check_transfer` can simulate a transfer, including resumption and comparison. Leave `request` off.

```json
{"manifest": "Set/Transfer.sha256", "simulate": true, "act": 1}
```

### Set layout

A transfer manifest is a checksum list for a folder of authored samples and patterns. A single .dtprj or a directory of loose WAVs cannot serve as this manifest. For a minimal generated example, see [the diagnostic fixture](../digitakt/diagnostic_kit.py).

```text
Set/
  Transfer.sha256
  Mastered/
    001 Kick.wav
  Digitakt/
    ViewRAM.csv
    Index.csv
    Bank A/
      A01.syx
    Act 1.csv
```

* Use SHA-256, two spaces and the relative path on each checksum line. Include the WAVs, CSVs and SysEx files.
* `ViewRAM.csv` has the columns `VIEW RAM,File,Frames,Duration s,SHA256`. Number mono 48 kHz PCM16 WAVs consecutively from 001. The Mk1 plan allows up to 127 samples within the memory budget.
* `Index.csv` uses `Song,BANK,PTN,NAME,LEN,BPM,Lock lanes,File,SHA256`. Each file contains a single v9 PatternKit. The address, length, tempo, name and lock count must match. Use ascending addresses. For bank A, pattern A01, the file column is `Bank A/A01.syx`.
* `Act 1.csv` and subsequent acts use `ROW,TRACK NO,TRACK ROW,BANK,PTN,PLAY ONCE,LEN,BPM,ROW MUTE,MUTED TRIG`. Use a separate row for each pass. See the [row validator](../digitakt/set_songs.py) for exact checks.
* If present, per-track `Full/AudioSteps.csv` tables are checked against the triggers, sample selections and FX sends. See [the transfer planner](../digitakt/transfer.py) for details.

## Offline project archives

Experimental. Start from a copy of an existing Transfer 1.0 export with the recognized Mk1 OS 1.51 build 0088 header. Rebuilding does not import the project or prove it will load on the instrument.

1. Call `preview_project_archive` with `source` and a new `output` filename. A plain repack preserves the payload. Add a manifest to insert patterns from a set. Omitting `patterns` when a manifest is present selects the entire set.
2. Check the names, changed addresses and preserved data. Review any warnings. The output folder must already exist and support hard links. Use forward slashes and avoid symlinks.
3. With approval, call `build_project_archive` with identical arguments, the returned `preview_sha256` and `write: true`. The server rebuilds and checks the result before creating a new file. A changed input or an occupied output requires another preview.

For example, to prepare bank A, pattern A01 with a shared effect change, pass this to the preview tool.

```json
{
  "source": "Exports/Source.dtprj",
  "output": "Exports/Live.dtprj",
  "manifest": "Set/Transfer.sha256",
  "patterns": ["A01"],
  "shared_fx": {"A01": {"delay_feedback": 25}}
}
```

Pattern edits require an empty song area, an empty or identical target PatternKit and unambiguous bundled PCM matching every referenced sample number. Sound Pool locks and unsupported embedded file references stop the build. All original WAVs, sample assignments and SONG MODE records are preserved. Rows from the manifest are **not** inserted into the archive. Keep the original until the new archive has been checked independently in Elektron Transfer and on hardware.

## Working with the instrument

### Before opening a port

1. Obtain permission for MIDI access. The hardware profile expects the original Digitakt to be clock master. Close other MIDI utilities and leave the sequencer stopped for storage operations.
2. Run `ports` to look for one input and output named `Elektron Digitakt`. `identify` actively sends an identity request. A timeout alone cannot determine whether a device is present. Use `observe` to check incoming clock and control messages.
3. Confirm the active project on the machine. Preserve a backup and record original values. Verify each track channel and FX CONTROL CH. For live FX edits, select the intended pattern manually and check GLOBAL FX/MIX is off. A pattern name in `apply_fx` is a label, not a selection command.

Live control tools preview by default. Only enable `send` after reviewing the target channel, values and restoration plan. A successful send cannot confirm the audible result.

### Direct transfers

* Agree on the exact +Drive folder before a new sample transfer. The assistant must ask if one was not specified. Keep that folder through resumption. Choosing a folder does not authorize a write. Files on +Drive can survive a project reload.
* Inspect +Drive and VIEW RAM first. Preview one file with `preview_sample_batch` using `limit: 1`. A device preview requires `request: true`. Review the path, sample number and blockers. Use a dedicated test project for the first transfer.
* Device uploads require a fresh `confirmation_id` from the hardware preview, explicit approval, `project_confirmed: true` and `send: true`. Keep the same server process. The code expires after five minutes. Recheck before continuing with `resume: true`.
* Preview the first pattern by itself and compare the readback. For the remaining addresses, use `preview_pattern_batch` with an explicit ascending list and contiguous addresses inside each bank. Confirm the plan before `upload_patterns`. The server checks PCM once per continuous batch, backs up the targets and compares each response. Keep `work/digitakt-backups` under the configured root.
* Run `check_transfer` with `request: true` to compare audio and patterns. Save the active project manually only after review. Verify again after loading. If communication fails, stop and inspect the device and the backups before retrying.

### Song Mode

Read an already saved project with `read_saved_songs`. The USB writer targets Mk1 OS 1.51A build 0089. For a song upload, use a saved source with an empty song area and the required patterns. Confirm a separate free destination number and review the proposed rows before approving `upload_songs`. Keep the source. The tool does not overwrite the source or switch projects.

A set bit in ROW MUTE means **muted**. `0000` leaves all tracks open. Check older transfers made before version 0.16.1 for inverted mutes. Listen to transitions and confirm the final stop. A correct byte comparison alone cannot establish playback.

## Release checks

With the locked development dependencies installed, run the following in a fresh checkout.

```sh
uv run --locked ruff check
uv run --locked python -m pytest
uv build
uv run --locked python scripts/check_release.py --tag hw-v0.17.0b1
```

The [workflow](../.github/workflows/hardware-clock.yml) tests the package, checks archive contents and licenses, then installs the wheel and lists tools over stdio in an isolated environment. A matching version tag creates a draft for review. The workflow never publishes the draft automatically.
