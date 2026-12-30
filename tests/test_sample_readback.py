"""Synthetic, independent fixtures for Mk1 +Drive sample reads. No MIDI ports."""

import struct
from unittest.mock import Mock, call

import pytest

from digitakt.sample_readback import read_pcm

PATH = "/incoming/Kick"
HANDLE = 0x0102FE89
ERRORS = (ValueError, OSError)
BE_PCM = bytes.fromhex("8000 fffe 0000 0102 7fff")
LE_PCM = bytes.fromhex("0080 feff 0000 0201 ff7f")


def fixture_file(pcm=BE_PCM, *, stereo=0, size=None, rate=48000):
    count = len(pcm) if size is None else size
    return struct.pack(">BBHII", 0, stereo, 0, count, rate) + bytes(52) + pcm


def entry_for(data):
    return {"name": "Kick", "kind": "file", "protected": False, "hash": 0x11223344, "size": len(data)}


def reader_for(data):
    reader = Mock(spec_set=["open_sample", "read_block", "close_sample"])
    reader.open_sample.return_value = struct.pack(">BII", 1, HANDLE, len(data))

    def block(handle, length, offset):
        assert handle == HANDLE and 0 < length <= 8192
        end = offset + length
        assert 0 <= offset < end <= len(data)
        return struct.pack(">BIIII", 1, HANDLE, length, offset, end) + data[offset:end]

    reader.read_block.side_effect = block
    reader.close_sample.return_value = struct.pack(">II", HANDLE, len(data))
    return reader


def test_read_pcm_strips_header_and_reverses_each_signed_word():
    data = fixture_file()
    reader = reader_for(data)
    result = read_pcm(reader, PATH, entry_for(data))
    assert isinstance(result, bytes)
    assert result == LE_PCM
    assert reader.method_calls == [
        call.open_sample(b"/incoming/Kick\x00"),
        call.read_block(HANDLE, len(data), 0),
        call.close_sample(HANDLE),
    ]


@pytest.mark.parametrize("total", [8192, 8194, 16384, 16402])
def test_offsets_include_header_and_partial_last_block(total):
    words = range((total - 64) // 2)
    data = fixture_file(struct.pack(f">{len(words)}h", *words))
    reader = reader_for(data)
    assert read_pcm(reader, PATH, entry_for(data)) == struct.pack(f"<{len(words)}h", *words)
    assert reader.read_block.call_args_list == [
        call(HANDLE, min(8192, total - offset), offset) for offset in range(0, total, 8192)
    ]
    reader.close_sample.assert_called_once_with(HANDLE)


@pytest.mark.parametrize(
    "changes", [{"protected": True}, {"name": "Other"}, {"kind": "directory"}, {"size": 64 * 1024**2 + 66}]
)
def test_unsuitable_listing_is_not_opened(changes):
    data = fixture_file()
    reader = reader_for(data)
    with pytest.raises(ERRORS):
        read_pcm(reader, PATH, {**entry_for(data), **changes})
    assert not reader.method_calls


@pytest.mark.parametrize("bad", [b"", b"\x00", b"\x02", b"\x01" + bytes(6), b"\x02" + bytes(8)])
def test_bad_open_or_factory_status_never_reads_data(bad):
    data = fixture_file()
    reader = reader_for(data)
    reader.open_sample.return_value = bad
    with pytest.raises(ERRORS):
        read_pcm(reader, PATH, entry_for(data))
    reader.read_block.assert_not_called()


def test_factory_status_with_valid_handle_and_size_is_not_success():
    data = fixture_file()
    reader = reader_for(data)
    reader.open_sample.return_value = struct.pack(">BII", 2, HANDLE, len(data))
    with pytest.raises(ERRORS):
        read_pcm(reader, PATH, entry_for(data))
    reader.read_block.assert_not_called()


def test_changed_size_between_listing_and_open():
    data = fixture_file()
    reader = reader_for(data)
    with pytest.raises(ERRORS):
        read_pcm(reader, PATH, {**entry_for(data), "size": len(data) + 2})
    reader.read_block.assert_not_called()
    reader.close_sample.assert_called_once_with(HANDLE)


@pytest.mark.parametrize(
    "data",
    [
        fixture_file(stereo=1),
        fixture_file(rate=44100),
        fixture_file(size=8),
        fixture_file(size=12),
        fixture_file(pcm=b"\x01\x02\x03"),
        fixture_file(pcm=b""),
        bytes(62),
    ],
)
def test_invalid_sample_header_or_word_count(data):
    reader = reader_for(data)
    with pytest.raises(ERRORS):
        read_pcm(reader, PATH, entry_for(data))
    if reader.open_sample.called:
        reader.close_sample.assert_called_once_with(HANDLE)


@pytest.mark.parametrize(
    "field,replacement",
    [(0, 0), (0, 2), (1, HANDLE + 1), (2, 18), (3, 0), (4, 16)],
)
def test_rejects_bad_echoes_even_on_final_block(field, replacement):
    data = fixture_file(pcm=bytes(8192 + 16 - 64))
    reader = reader_for(data)
    block = reader.read_block.side_effect

    def corrupted(handle, length, offset):
        reply = block(handle, length, offset)
        if offset == 0:
            return reply
        fields = list(struct.unpack_from(">BIIII", reply))
        fields[field] = replacement
        return struct.pack(">BIIII", *fields) + reply[17:]

    reader.read_block.side_effect = corrupted
    with pytest.raises(ERRORS):
        read_pcm(reader, PATH, entry_for(data))
    reader.close_sample.assert_called_once_with(HANDLE)


@pytest.mark.parametrize("change", [lambda b: b"", lambda b: b[:16], lambda b: b[:-2], lambda b: b + bytes(2)])
def test_bad_block_length_discards_read_and_closes(change):
    data = fixture_file()
    reader = reader_for(data)
    block = reader.read_block.side_effect
    reader.read_block.side_effect = lambda *args: change(block(*args))
    with pytest.raises(ERRORS):
        read_pcm(reader, PATH, entry_for(data))
    reader.close_sample.assert_called_once_with(HANDLE)


def test_timeout_still_closes_handle():
    data = fixture_file()
    reader = reader_for(data)
    reader.read_block.side_effect = TimeoutError("simulated device timeout")
    with pytest.raises(ERRORS):
        read_pcm(reader, PATH, entry_for(data))
    reader.close_sample.assert_called_once_with(HANDLE)


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b"",
        lambda b: b[:-1],
        lambda b: b + b"\x00",
        lambda b: bytes(4) + b[4:],
        lambda b: b[:4] + struct.pack(">I", len(fixture_file()) + 2),
    ],
)
def test_missing_or_changed_close_ack_discards_result(change):
    data = fixture_file()
    reader = reader_for(data)
    reader.close_sample.return_value = change(reader.close_sample.return_value)
    with pytest.raises(ERRORS):
        read_pcm(reader, PATH, entry_for(data))
    reader.close_sample.assert_called_once_with(HANDLE)


def test_single_changed_pcm_bit_is_visible_to_caller():
    data = fixture_file()
    changed = data[:-1] + bytes([data[-1] ^ 1])
    assert read_pcm(reader_for(changed), PATH, entry_for(data)) == LE_PCM[:-2] + b"\xfe\x7f"
