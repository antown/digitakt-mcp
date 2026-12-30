"""In-memory Mk1 wire peer. No MIDI backend, filesystem or generated audio."""

import struct
import zlib
from collections import Counter

from .drive_listing import decode_path, encode_path
from .pattern_builder import seven_bit_decode, seven_bit_encode

_HEADER = bytes.fromhex("F0 00 20 3C 10 00")


def _require(condition, reason="Invalid virtual storage request."):
    if not condition:
        raise ValueError(reason)


class VirtualDigitakt:
    """Pass the instance as the frame exchange callable to a storage session."""

    def __init__(self):
        self.counts: Counter[int] = Counter()
        self._ids: dict[str, tuple[bytes, int]] = {}
        self.files: dict[str, bytes] = {}
        self.slots: dict[int, str] = {}
        self.folders: set[str] = set()
        self._handle = 0x12340000
        self.reset_sequence()

    def reset_sequence(self):
        """Start a new session, retaining committed files, RAM and operation counts."""
        self._sequence = 0
        self._mode = None
        self._buffer = bytearray()

    @property
    def incoming(self) -> bool:
        """Compatibility with older fixtures that create this empty directory."""
        return self._has_folder("/incoming")

    @incoming.setter
    def incoming(self, present: bool):
        if present:
            self.folders.add("/incoming")
        else:
            self.folders.discard("/incoming")

    def _metadata(self, path: str) -> tuple[int, int]:
        # Synthetic identifier. Reuse it for unchanged immutable buffers on directory/RAM reads.
        data = self.files[path]
        cached = self._ids.get(path)
        if cached is None or cached[0] is not data:
            self._ids[path] = cached = data, zlib.crc32(data)
        return cached[1], len(data)

    def _record(self, code: int, args: bytes):
        self.counts[code] += 1

    def __call__(self, request: bytes) -> bytes:
        _require(request.startswith(_HEADER) and request.endswith(b"\xf7"))
        packed = request[len(_HEADER) : -1]
        # Check padding in the final mask without re-encoding each full PCM block.
        tail = len(packed) % 8
        _require(len(packed) >= 6 and packed.isascii() and tail != 1)
        if tail:
            _require(not (packed[-tail] & ((1 << (8 - tail)) - 1)))
        raw = seven_bit_decode(packed)
        seq, reserved, code = struct.unpack_from(">HHB", raw)
        _require(seq == self._sequence and reserved == 0)
        _require(seq or code == 1, "Expected identification first")
        self._sequence += 1
        args = raw[5:]
        self._record(code, args)
        payload = self.respond(code, args)
        response = struct.pack(">HHB", 0x5678, seq, code | 0x80) + payload
        return _HEADER + seven_bit_encode(response) + b"\xf7"

    def _has_folder(self, path: str) -> bool:
        # Tests may seed a file directly. Its parents are necessarily present.
        return (
            path == "/" or path in self.folders or any(p.startswith(path + "/") for p in (*self.folders, *self.files))
        )

    def _children(self, path: str):
        _require(self._has_folder(path), "Missing virtual directory")
        prefix = path.rstrip("/") + "/"
        children = {}
        for folder in self.folders:
            if folder.startswith(prefix):
                children[folder[len(prefix) :].partition("/")[0]] = (0, 0, b"D")
        for absolute in self.files:
            if absolute.startswith(prefix):
                name, separator, _ = absolute[len(prefix) :].partition("/")
                children[name] = (0, 0, b"D") if separator else (*self._metadata(absolute), b"F")
        return children

    def _directory(self, path: str) -> bytes:
        return b"".join(
            struct.pack(">IIBc", digest, size, 0, kind) + name.encode("cp1252") + b"\0"
            for name, (digest, size, kind) in sorted(self._children(path).items())
        )

    def _ram(self) -> bytes:
        _require(all(1 <= n <= 127 for n in self.slots))
        loaded = {n: self._metadata(path) for n, path in self.slots.items()}
        data = bytearray(struct.pack(">I", 127))
        for n in range(1, 128):
            data.extend(struct.pack(">IIHB", *loaded.get(n, (0, 0)), n, n in loaded and n <= 8))
        data.extend(struct.pack(">I", 8))
        for n in range(1, 9):
            data.extend(struct.pack(">IIH", *loaded.get(n, (0, 0)), n))
        return bytes(data)

    def _available(self, path: str):
        _require(path != "/", "Cannot replace the +Drive root")
        parent, _, name = path.rpartition("/")
        key = name.casefold().removesuffix(".wav")
        for existing in self._children(parent or "/"):
            _require(existing.casefold().removesuffix(".wav") != key, "Refusing file or directory overwrite")

    def respond(self, code: int, args: bytes) -> bytes:
        """Override in tests to inject a failure at a particular operation."""
        if self._mode is not None:
            _require(code in ((0x31, 0x32) if self._mode == "read" else (0x41, 0x42)))
        if code in (1, 2, 3):
            _require(not args)
            return {1: b"\x0c", 2: b"0089\x001.51A\0", 3: b"\x01\x02\x03\x04"}[code]
        if code == 0x05:
            if args == b"\x02":
                return struct.pack(">BQQ", 1, 67_108_944, 67_108_944)
            _require(args == b"\x01")
            return struct.pack(">BQQ", 1, 500_000_000, 1_000_000_000)
        if code == 0x10:
            return self._directory(decode_path(args))
        if code == 0x11:
            path = decode_path(args)
            self._available(path)
            self.folders.add(path)
            return b"\x01"
        if code == 0x17:
            _require(args == b"\xff" * 4)
            return self._ram()
        if code == 0x19:
            _require(len(args) >= 7 and args[0] == 0)
            path = decode_path(args[1:-4])
            track, number, flag = struct.unpack(">BHB", args[-4:])
            _require(track == 0xFF and 1 <= number <= 127 and flag == 1)
            _require(number not in self.slots and path in self.files)
            self.slots[number] = path
            return b"\x01" + bytes(4)
        if code == 0x23:
            _require(len(args) == 8)
            digest, size = struct.unpack(">II", args)
            for path in self.files:
                if self._metadata(path) == (digest, size):
                    return struct.pack(">BII", 1, size, digest) + encode_path(path)
            return b"\0"
        if code in (0x30, 0x40):
            if code == 0x30:
                path = decode_path(args)
                total = len(self.files[path])
            else:
                _require(len(args) >= 6)
                total = struct.unpack_from(">I", args)[0]
                path = decode_path(args[4:])
                self._available(path)
                _require(64 < total <= 64 * 1024**2 + 64 and total % 2 == 0)
                self._buffer.clear()
            self._mode = "read" if code == 0x30 else "write"
            self._handle += 1
            self._path, self._total, self._offset = path, total, 0
            return struct.pack(">BII", 1, self._handle, total)
        if code in (0x32, 0x42):
            _require(self._mode is not None and len(args) >= 12)
            handle, length, offset = struct.unpack_from(">III", args)
            _require(handle == self._handle and offset == self._offset)
            _require(0 < length <= 8192 and offset + length <= self._total)
            _require(len(args) == (12 if code == 0x32 else 12 + length))
            self._offset += length
            if code == 0x32:
                header = struct.pack(">BIIII", 1, handle, length, offset, self._offset)
                return header + self.files[self._path][offset : self._offset]
            self._buffer.extend(args[12:])
            return b"\x01"
        if code == 0x31:
            _require(self._mode == "read" and args == struct.pack(">I", self._handle))
            self._mode = None
            return struct.pack(">II", self._handle, self._total)
        if code == 0x41:
            _require(self._mode == "write" and args == struct.pack(">II", self._handle, self._total))
            _require(len(self._buffer) == self._total)
            _require(self._buffer[:12] == struct.pack(">BBHII", 0, 0, 0, self._total - 64, 48000))
            self._available(self._path)
            self.files[self._path] = bytes(self._buffer)
            self._buffer.clear()
            self._mode = None
            return b"\x01"
        raise ValueError(f"Unexpected storage opcode {code:#04x}")
