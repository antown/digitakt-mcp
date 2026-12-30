"""Pure wire vectors for Mk1 sample upload planning. No device or files."""

import struct

import pytest

from digitakt.upload_codec import load_args, sample_data, sample_path, write_blocks


def test_full_header_and_signed_samples_from_a_pcm_slice():
    pcm = bytes.fromhex("0080 feff 0000 0201 ff7f")
    source = memoryview(b"xx" + pcm + b"yy")[2:-2]
    # 10 PCM bytes, 48 kHz, loop start 0 and inclusive end 4, loop off.
    header = bytes.fromhex("00000000 0000000a 0000bb80 00000000 00000004 7f") + bytes(43)
    encoded = sample_data(source)
    assert isinstance(encoded, bytes)
    assert encoded == header + bytes.fromhex("8000 fffe 0000 0102 7fff")
    assert source.tobytes() == pcm
    assert sample_data(b"\x34\x12")[16:] == bytes(4) + b"\x7f" + bytes(43) + b"\x12\x34"


def test_invalid_pcm_sizes():
    for pcm in (b"", b"\x00\x01\x02", bytes(64 * 1024**2 + 2)):
        with pytest.raises(ValueError):
            sample_data(pcm)


def test_numbered_sample_paths_and_ram_load_arguments():
    assert sample_path("001 Kick.wav", "/incoming") == "/incoming/001 Kick"
    assert load_args("/incoming/001 Kick", 1, "/incoming") == b"\x00/incoming/001 Kick\x00\xff\x00\x01\x01"
    path = sample_path("127 Café – 2.wav", "/incoming")
    assert path == "/incoming/127 Café – 2"
    assert load_args(path, 127, "/incoming") == b"\x00/incoming/127 Caf\xe9 \x96 2\x00\xff\x00\x7f\x01"


@pytest.mark.parametrize(
    "filename",
    [
        "000 Zero.wav",
        "128 End.wav",
        "1 Hit.wav",
        "001 .wav",
        "001 Hit.aif",
        "../001 Hit.wav",
        "001 a/b.wav",
        "001 a\\b.wav",
        "001 x\x00y.wav",
        "001 🥁.wav",
    ],
)
def test_reject_unsafe_or_unaddressable_filename(filename):
    with pytest.raises(ValueError):
        sample_path(filename, "/incoming")


@pytest.mark.parametrize(
    "path,number",
    [
        ("/incoming/001 A", True),
        ("/incoming/001 A", 2),
        ("/incoming/128 B", 128),
        ("/other/001 A", 1),
        ("/incoming/dir/001 A", 1),
        ("/incoming/001 A\x00", 1),
    ],
)
def test_load_rejects_mismatched_address_or_directory(path, number):
    with pytest.raises(ValueError):
        load_args(path, number, "/incoming")


@pytest.mark.parametrize("tail", [0, 2, 1026])
def test_write_chunks_use_byte_offsets_including_header_and_no_padding(tail):
    size = 2 * 8192 + tail
    frames = (size - 64) // 2
    data = sample_data(struct.pack(f"<{frames}h", *range(frames)))
    assert len(data) == size
    chunks = list(write_blocks(0x8123FE45, data))
    expected = [
        bytes.fromhex("8123fe45 00002000 00000000") + data[:8192],
        bytes.fromhex("8123fe45 00002000 00002000") + data[8192:16384],
    ]
    if tail:
        expected.append(struct.pack(">III", 0x8123FE45, tail, 16384) + data[16384:])
    assert chunks == expected


@pytest.mark.parametrize("handle", [-1, 2**32, True])
def test_write_requires_unsigned_wire_handle(handle):
    with pytest.raises(ValueError):
        list(write_blocks(handle, sample_data(b"\x01\x00")))
