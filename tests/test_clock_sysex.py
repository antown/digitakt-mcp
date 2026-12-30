from unittest.mock import Mock

import pytest

from digitakt.midi import _Input


def stream(*items):
    port = Mock()
    port.get_message.side_effect = [(list(raw), 0.0) for raw in items] + [None]
    return _Input(port)


def test_wire_clock_inside_frame():
    source = stream([248], [240, 0, 248, 32, 60, 127, 248, 247], [248])
    assert [m.bytes() for m in source.iter_pending()] == [[248]] * 3 + [[240, 0, 32, 60, 127, 247], [248]]


@pytest.mark.parametrize("status", [128, 144, 192, 240, 247, 250, 251, 252, 255])
def test_never_repair_other_unexpected_bytes(status):
    source = stream([240, 0, 248, status, 1, 247])
    with pytest.raises(ValueError):
        source.poll()
    assert source.poll() is None
