"""Record full request arguments only in synthetic test sessions."""

from digitakt.virtual_storage import VirtualDigitakt


class FakeDigitakt(VirtualDigitakt):
    def __init__(self):
        super().__init__()
        self.calls: list[tuple[int, bytes]] = []

    def _record(self, code: int, args: bytes):
        super()._record(code, args)
        self.calls.append((code, args))
