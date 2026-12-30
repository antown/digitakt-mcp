"""Single-attempt Mk1 transfers. Public SONG upload requires a prechecked free number.

Protocol reference: https://github.com/dagargo/elektroid/blob/3.4/src/connectors/elektron.c
See elektron_open_datum, elektron_upload_data_list_prefix and elektron_close_datum.
"""

import struct
import zlib

from . import project_payload
from . import saved_project as sp
from . import storage_wire as wire


class ProjectWriter(sp.ProjectReader):
    """Keep the inherited read allowlist intact. Only _send can issue 57/58/59."""

    _attempted = False

    def upload(self, number: int, payload: bytes) -> None:
        """Caller checks permission, device and empty destination, then reads back to verify.

        A lost or invalid close ACK leaves commit status unknown. Never retry a write.
        """
        self._send(number, payload)

    def repair_row_mutes(self, number, name, backup, payload, *, inactive_project_confirmed=False):
        """Local maintenance only, never exposed by the MCP copy tool.

        Caller has explicit approval for this inactive address, has verified the backup
        on disk, and must read back the whole image. Only SONG 1 mute bytes may differ.
        """
        if inactive_project_confirmed is not True:
            raise ValueError("Confirm the exact inactive project before repairing row mutes.")
        old = project_payload.decode_saved(backup, number)
        new = project_payload.decode_saved(payload, number)
        if old[8:24].split(b"\0", 1)[0] != name.encode("cp1252"):
            raise ValueError("Project name does not match the backup.")
        first = 3_566_080
        count = int.from_bytes(old[first + 2891 : first + 2893], "big")
        if not 1 <= count <= 99 or new == old:
            raise ValueError("No row mutes to repair.")
        check = bytearray(old)
        for i in range(count):
            pos = first + 27 + 29 * i
            check[pos : pos + 2] = new[pos : pos + 2]
        if check != new:
            raise ValueError("Only SONG 1 row mutes may change.")
        if sp.read_saved(self, name, number=number) != backup:
            raise ValueError("Destination changed after backup.")
        self._send(number, payload)

    def _send(self, number: int, payload: bytes) -> None:
        if self._attempted:
            raise ValueError("Only one project write attempt per session.")
        if not self.guard_traffic:
            raise ValueError("Expected a guarded project writer.")
        project_payload.decode_saved(payload, number)  # checks build, address, length, CRC and LZ4
        path = f"/projects/{number}".encode("ascii") + b"\0"
        size = struct.pack(">I", len(payload))
        self._attempted = True
        opened = self._transact(0x57, size + path, wire._frame)
        if len(opened) != 5 or opened[0] != 1:
            raise ValueError(f"Invalid project write-open acknowledgement ({len(opened)} bytes).")
        job = opened[1:]
        for index, offset in enumerate(range(0, len(payload), wire.BLOCK)):
            block = payload[offset : offset + wire.BLOCK]
            head = job + struct.pack(">III", index, zlib.crc32(block, 0xFFFFFFFF), len(block))
            ack = self._transact(0x58, head + block, wire._frame)
            if ack != b"\x01" + job + struct.pack(">II", index, offset + len(block)):
                raise ValueError(f"Invalid project block {index} acknowledgement ({len(ack)} bytes).")

        # Close commits the write. Never send it in a finally block or after an error.
        closed = self._transact(0x59, job + size, wire._frame)
        if closed != b"\x01" + job + size:
            raise ValueError("Project commit unconfirmed. Read back before any further write.")


def open_writer(*, timeout=120):
    return wire._session(ProjectWriter, timeout)
