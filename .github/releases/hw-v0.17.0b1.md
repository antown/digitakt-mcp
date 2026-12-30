**Digitakt MCP** is a local server for assistants that support MCP over stdio. The Digitakt keeps the clock. Tested on the original Digitakt Mk1 with OS 1.51A.

### Install

Download the wheel below. With [uv](https://docs.astral.sh/uv/) installed, run the following command in your downloads folder.

```sh
uv tool install --python 3.13 ./digitakt_mk1_mcp-0.17.0b1-py3-none-any.whl
```

[Connect your client](https://github.com/antown/digitakt-mcp#connect-a-client) · [Operating guide](https://github.com/antown/digitakt-mcp/blob/main/docs/guide.md) · [На русском](https://github.com/antown/digitakt-mcp/blob/main/README.ru.md)

### In this beta

- Use 36 tools to inspect patterns and effects, preview MIDI controls and rehearse a set without hardware.
- Transfer WAVs to a chosen +Drive folder, check audio against VIEW RAM assignments and verify each pattern after writing.
- Create Song Mode rows in a separate saved project on Mk1 OS 1.51A. Check older transfers for inverted ROW MUTE settings.
- Experiment with rebuilding a copy of a supported .dtprj export using its existing samples. The offline builder preserves WAVs and Song Mode.

### Before using hardware

Keep a backup, confirm the active project and stop the sequencer before storage operations. Faster batches have been tested on a virtual device. Import of rebuilt archives through Elektron Transfer still needs hardware verification. Digitakt II is untested.
