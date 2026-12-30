![Digitakt MCP](docs/cover.svg)

**Connect your AI assistant to an Elektron Digitakt over USB MIDI.** Inspect a pattern, check which samples it uses, or prepare a live set. The Digitakt keeps the clock.

[Install](#install) · [First request](#first-request) · [Transfer guide](docs/guide.md) · [Hardware tests](#hardware-tests) · [На русском](README.ru.md)

> **Beta · Tested on Digitakt Mk1, OS 1.51A.** Independent project. Other devices, including Digitakt II, are unverified.

## First request

Try this in a connected MCP client. You can leave the sampler unplugged.

> Preview a filter cutoff of 64 on MIDI channel 2. Show the MIDI bytes and send nothing.

The client calls `control` with `send: false`. You should see the following result.

```json
{"sent": false, "hex": "B1 4A 40"}
```

| Ask your assistant | What happens |
| --- | --- |
| “Which steps on T3 change the sample in bank A, pattern A01?” | Reads a local PatternKit dump and lists sample locks. |
| “Compare delay and reverb between two patterns.” | Reads shared FX, track sends and step changes from local files. |
| “Will this set fit? Rehearse the transfer offline.” | Checks the set manifest and simulates sample assignment, pattern backups and readback. |
| “Check the WAV assigned to sample 001 Kick in VIEW RAM.” | Reads the assigned sample from +Drive and compares its audio with your WAV. |
| “Prepare SONG 1 in a separate project.” | Previews the source, destination and rows. Writing needs separate approval. |

## Install

Use Python 3.11 or later and [uv](https://docs.astral.sh/uv/). Choose one installation method.

**From a release** · Download the `.whl` file and run this command in the download folder.

```sh
uv tool install --python 3.13 ./digitakt_mk1_mcp-0.17.0b1-py3-none-any.whl
```

**From source** · In the repository root, run `uv sync --locked --no-dev --python 3.13`. Use the absolute path to `.venv/bin/digitakt` as the command below. On Windows the path ends in `.venv\Scripts\digitakt.exe`.

### Connect a client

Choose a client that can launch a local MCP server over **stdio**. For a client that uses `mcpServers`, add this entry. Replace the example folder with an existing directory for your music files.

```json
{
  "mcpServers": {
    "digitakt": {
      "command": "digitakt",
      "env": { "DIGITAKT_ROOT": "/absolute/path/to/your/set-folder" }
    }
  }
}
```

For other clients use the same command, no arguments and the same environment variable. If the client cannot find `digitakt`, use the executable's full path. Omit `DIGITAKT_ROOT` to disable local file tools. Restart the client and ask it to call `list_controls`.

<details>
<summary><strong>Try a full rehearsal with no hardware or music files</strong></summary>

Run these commands in a source checkout after the source installation above. They create a temporary practice set with two diagnostic WAVs and two patterns. The server simulates a transfer, resumes it, then compares the result.

```sh
mkdir -p work/digitakt-transfer
DIGITAKT_ROOT="$PWD" .venv/bin/python -m digitakt.operator_cli rehearse --diagnostic --first 1
```

Look for `"mode": "simulation"` and `"samples_and_patterns_equal": true`. The rehearsal uses a virtual device. It cannot verify playback.

</details>

## Hardware tests

| Feature | Evidence |
| --- | --- |
| Samples and patterns | On Mk1, WAVs and 32 patterns were read back after writing. Single sample replacement and restoration were tested separately. |
| SONG MODE | A separate saved project on Mk1 was verified with 32 rows. Version 0.16.1 corrected inverted ROW MUTE bits. Check the song by ear before a show. |
| Faster pattern batches | Tested on a virtual Mk1. Real transfer times still need measurement. |
| [Offline .dtprj builds](docs/guide.md#offline-project-archives) | Synthetic round trips for OS 1.51 build 0088. Requires an existing export with matching samples. Import through Elektron Transfer remains unverified. |

### Before writing

Keep a backup, confirm the active project on the machine and stop the sequencer. Agree on a +Drive folder before a sample upload. Confirm the exact addresses and any changes before authorizing a write. The server never starts playback or sends MIDI clock.

[Read the operating guide](docs/guide.md) for all 36 tools, supported files and recovery steps.

## Contributing

Run `uv sync --locked`, then `uv run --locked ruff check` and `uv run --locked python -m pytest`. Use synthetic fixtures. Keep your own projects, samples and device captures out of pull requests. [Build and verify a release](docs/guide.md#release-checks).

Derived from [Jamie Dubs' Digitakt + Digitone MCP](https://github.com/jamiew/digitakt-digitone-mcp/tree/e616143). Includes Digitakt Pattern Builder and uses format research from [elk-herd](https://forge.glyphic.com/mark/elk-herd).

[MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
