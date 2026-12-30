import struct

import pytest

from digitakt import drive_listing as drive


def entry(name: bytes, kind=b"F", protected=0):
    return struct.pack(">IIBc", 1, 2, protected, kind) + name + b"\x00"


def test_wire_records_preserve_order_and_unsigned_values():
    folder = bytes.fromhex("00000000 00000000 01 44 4B69747300")
    sample = bytes.fromhex("fedcba98 81234567 00 46 412042209620e9208000")
    assert drive.decode_directory(folder + sample) == [
        {"name": "Kits", "kind": "directory", "hash": 0, "size": 0, "protected": True},
        {"name": "A B – é €", "kind": "file", "hash": 0xFEDCBA98, "size": 0x81234567, "protected": False},
    ]
    assert drive.decode_directory(b"") == []


def test_names_with_non_ascii_and_repeated_hashes():
    names = [".hidden", "Kick  +  2.wav", "Øresund…", "Hot’s [FX] #1", "Café", "“Take”"]
    result = drive.decode_directory(b"".join(entry(name.encode("cp1252")) for name in names))
    assert [row["name"] for row in result] == names


def test_empty_truncated_and_unframed_records_fail_as_a_whole():
    first, last = entry(b"Samples", b"D"), entry(b"Kick")
    for end in range(1, len(last)):
        with pytest.raises(ValueError):
            drive.decode_directory(first + last[:end])
    for invalid in (b"\x00" + first, b"\x90" + first, first + b"\x00", first + entry(b"")):
        with pytest.raises(ValueError):
            drive.decode_directory(invalid)


@pytest.mark.parametrize(
    "bad",
    [b"\x81", b" ", b" .", b".", b"..", b"   Hide", b"Tail ", b"a:b", b"a\\b", b"a\nb", b"\x7f", b".WAV"],
)
def test_invalid_component(bad):
    with pytest.raises(ValueError):
        drive.decode_directory(entry(bad))
    with pytest.raises(ValueError):
        drive.decode_path(b"/" + bad + b"\x00")


def test_separator_is_valid_only_between_path_components():
    with pytest.raises(ValueError):
        drive.decode_directory(entry(b"a/b"))
    assert drive.decode_path(b"/a/b\x00") == "/a/b"


@pytest.mark.parametrize("data", [entry(b"x", b"d"), entry(b"x", b"?"), entry(b"x", protected=255), "abc", None])
def test_bad_entry_header_or_type(data):
    with pytest.raises(ValueError):
        drive.decode_directory(data)


@pytest.mark.parametrize("alias", ["Étage", "étage", "ÉTAGE.WAV"])
def test_duplicates_across_entry_types_or_spelling(alias):
    with pytest.raises(ValueError, match="duplicate"):
        drive.decode_directory(entry(b"\xc9tage", b"D") + entry(alias.encode("cp1252")))


def test_component_and_directory_limits():
    name = b"x" * drive.MAX_NAME_BYTES
    assert drive.decode_directory(entry(name))[0]["name"] == name.decode()
    with pytest.raises(ValueError):
        drive.decode_directory(entry(name + b"x"))
    with pytest.raises(ValueError):
        drive.decode_directory(bytes(drive.MAX_PAYLOAD_BYTES + 1))
    entries = b"".join(entry(str(i).encode()) for i in range(drive.MAX_ENTRIES))
    assert len(drive.decode_directory(entries)) == drive.MAX_ENTRIES
    with pytest.raises(ValueError, match="entries"):
        drive.decode_directory(entries + entry(b"extra"))


def test_canonical_paths_include_exactly_one_final_nul():
    assert drive.encode_path("/") == b"/\x00"
    assert drive.decode_path(b"/\x00") == "/"
    data = b"/incoming/Caf\xe9 \x96 \x80.wav\x00"
    assert drive.encode_path("/incoming/Cafe\u0301 – €.wav") == data
    assert drive.decode_path(data) == "/incoming/Café – €.wav"
    assert drive.encode_path(drive.decode_path(data)) == data


@pytest.mark.parametrize(
    "bad",
    ["", None, b"/", "C:/file", "+Drive:/", "/../Kit", "/Kit/./Hit", "//", "/a//b", "/a/", "/bad\x00", "/🥁"],
)
def test_reject_ambiguous_or_unencodable_path(bad):
    with pytest.raises(ValueError):
        drive.encode_path(bad)


@pytest.mark.parametrize("bad", [None, "/", b"", b"\x00", b"/", b"/x\x00\x00", b"/x\x00y", b"/x\x00/y\x00"])
def test_decode_requires_one_complete_path(bad):
    with pytest.raises(ValueError):
        drive.decode_path(bad)


def test_path_size_limit_includes_terminator():
    path = ("/" + "a" * 255) * 3 + "/" + "b" * 254
    assert len(drive.encode_path(path)) == drive.MAX_PATH_BYTES
    with pytest.raises(ValueError):
        drive.encode_path(path + "b")
    with pytest.raises(ValueError):
        drive.decode_path(path.encode() + b"b\x00")
