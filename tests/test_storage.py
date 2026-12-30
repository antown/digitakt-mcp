import pytest

from digitakt.storage import parse_ram, sample_queue, transfer_samples, verify_sample_step

SAMPLES = [
    {"number": 1, "file": "001 Kick.wav", "frames": 1000, "sha256": "a" * 64},
    {"number": 2, "file": "002 Big Hit.wav", "frames": 300, "sha256": "b" * 64},
]


def listing(paths=None, indexed=False):
    rows = []
    for n in range(1, 128):
        prefix = f"{n:4} " if indexed else ""
        path = (paths or {}).get(n)
        size = "1.25KiB" if path else "0B"
        rows.append(f"F {size:>10} {prefix}{n:03} {path or '':30}")
    return "\r\n".join(rows) + "\r\n"


@pytest.mark.parametrize("indexed", [False, True])
def test_complete_readback(indexed):
    text = listing({1: "/Kit A/001 Kick  [ used ]", 2: "3:/incoming/002 Big Hit", 127: "/factory/Bass"}, indexed)
    assert parse_ram(text) == [
        {"number": 1, "file": "001 Kick"},
        {"number": 2, "file": "002 Big Hit"},
        {"number": 127, "file": "Bass"},
    ]
    assert parse_ram(listing(indexed=indexed)) == []
    with pytest.raises(ValueError, match="empty VIEW RAM"):
        sample_queue(SAMPLES, listing({127: "/other/Unrelated"}, indexed), "", destination="/incoming")
    with pytest.raises(ValueError, match="empty VIEW RAM"):
        sample_queue(SAMPLES, listing({1: "/incoming/001 Kick"}, indexed), "", destination="/incoming")


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "F 0B 001",
        "warning\n" + listing(),
        listing().replace("002", "001"),
        listing().replace("127", "128"),
        listing(indexed=True).replace("  2 002", "  3 002"),
        listing().replace("0B 001", "0B 1 001"),
        listing().replace("0B 001", "0B 001 [ used ]"),
        listing().replace("0B 001", "1KiB 001"),
        listing().replace("0B 001", "0B 001 /incoming/001 Kick"),
        listing().replace("0B 001", "0B 001 \x00"),
        listing({1: "/incoming/../test"}),
    ],
)
def test_invalid_inventory(bad):
    with pytest.raises(ValueError):
        parse_ram(bad)


def test_unknown_size_is_not_empty():
    with pytest.raises(ValueError, match="cannot prove"):
        sample_queue(SAMPLES, listing(indexed=True).replace("0B", "?B"), "", destination="/incoming")


@pytest.mark.parametrize(
    "entry",
    [
        "F 1.01MiB 12345678 001 Kick",
        "F 40B abcdef89 /incoming/001 KICK.WAV",
        "F 2KiB F0123456 1:/incoming/002 Big Hit.wav",
        "D 0B 00000000 002 Big Hit",
        "F 1KiB 12345678 /other/001 Kick",
        "operation not supported",
        "F 0B no-hash sample",
    ],
)
def test_incoming_conflict_or_unknown_listing(entry):
    with pytest.raises(ValueError, match="incoming"):
        sample_queue(SAMPLES, listing(), entry, destination="/incoming")


def test_preview_and_step_checks():
    plan = sample_queue(
        SAMPLES, listing(), "F   60.7KiB 01234567 Other\nD 0B 00000000 Subfolder", destination="/incoming"
    )
    assert [step["number"] for step in plan] == [1, 2]
    assert plan[1]["upload_argv"] == ["elektroid-cli", "elektron:ram:ul", "002 Big Hit.wav", "{device}:/2"]
    assert plan[1]["verify_argv"] == ["elektroid-cli", "elektron:ram:ls", "{device}:/"]
    assert not plan[1]["content_verified"]
    verify_sample_step(plan, 1, listing({1: "/incoming/001 Kick"}))
    both = listing({1: "/incoming/001 Kick", 2: "/incoming/002 Big Hit [ used ]"})
    verify_sample_step(plan, 2, both)
    for bad in (listing(), both, listing({2: "/incoming/001 Kick"}), listing({1: "/other/001 Kick"})):
        with pytest.raises(ValueError, match="Stop"):
            verify_sample_step(plan, 1, bad)
    with pytest.raises(ValueError, match="step"):
        verify_sample_step(plan, 0, listing())


def test_validate_plan_before_preview():
    assert sample_queue(SAMPLES, listing(), "", destination="/incoming")[0]["expected_path"] == "/incoming/001 Kick"
    for bad in ([], list(reversed(SAMPLES)), [dict(SAMPLES[0], file="../001 Kick.wav")], [{}]):
        with pytest.raises(ValueError):
            sample_queue(bad, listing(), "", destination="/incoming")


@pytest.mark.parametrize("prefix", ["", "/", "2:/", "+Drive:/"])
def test_nested_folder_listing_and_readback(prefix):
    entry = f"F 100B 4321abcd {prefix}My Kit/Drums/Unrelated"
    plan = sample_queue(SAMPLES, listing(), entry, destination="/My Kit/Drums")
    assert [s["expected_path"] for s in plan] == ["/My Kit/Drums/001 Kick", "/My Kit/Drums/002 Big Hit"]
    assert all(s["upload_argv"] is None for s in plan)
    verify_sample_step(plan, 1, listing({1: "/My Kit/Drums/001 Kick"}))
    with pytest.raises(ValueError, match="unexpected VIEW RAM"):
        verify_sample_step(plan, 1, listing({1: "/incoming/001 Kick"}))


@pytest.mark.parametrize(
    "entry",
    [
        "F 40B abcdef89 /My Kit/Drums/001 KICK.WAV",
        "D 0B 00000000 /My Kit/Drums/002 Big Hit",
        "F 40B abcdef89 /My Kit/Drums/Duplicate\nF 40B abcdef89 Duplicate.wav",
        "F 40B abcdef89 /My Kit/Drums2/Other",
        "F 40B abcdef89 /My Kit/Other",
        "F 40B abcdef89 /incoming/Other",
    ],
)
def test_listing_must_match_user_choice(entry):
    with pytest.raises(ValueError, match="/My Kit/Drums"):
        sample_queue(SAMPLES, listing(), entry, destination="/My Kit/Drums")


def test_no_implicit_destination(tmp_path):
    with pytest.raises(TypeError, match="destination"):
        sample_queue(SAMPLES, listing(), "")

    def forbidden(*args):
        raise AssertionError("Invalid destination reached a transfer callback")

    with pytest.raises(ValueError):
        transfer_samples(
            SAMPLES,
            tmp_path,
            destination="/Kit/../Other",
            ram=forbidden,
            incoming=forbidden,
            upload=forbidden,
            download=forbidden,
        )
