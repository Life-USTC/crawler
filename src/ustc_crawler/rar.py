"""Bounded structural checks for single-volume RAR attachments.

Walk only block headers and skip packed data by length. Never extract members,
read comments, invoke an archiver or allocate based on the unpacked size.
"""

import mmap
from pathlib import Path
from struct import unpack_from
from zlib import crc32

_RAR4 = b"Rar!\x1a\x07\x00"
_RAR5 = b"Rar!\x1a\x07\x01\x00"
_MAX_BLOCKS = 8192 + 2  # main header, file/service headers, end marker


def _rar4(data: memoryview) -> bool:
    offset = len(_RAR4)
    has_file = False
    for index in range(_MAX_BLOCKS):
        if offset + 7 > len(data):
            return False
        checksum, kind, flags, size = unpack_from("<HBHH", data, offset)
        end = offset + size
        if size < 7 or end > len(data) or crc32(data[offset + 2 : end]) & 0xFFFF != checksum:
            return False
        if index == 0:
            # Do not accept a volume or encrypted headers.
            if kind != 0x73 or size < 13 or flags & 0x8081:
                return False
            offset = end
            continue
        if kind == 0x7B:
            return has_file and not flags & 0x8001 and end == len(data)
        # File and service blocks share the packed length and name fields.
        if kind not in (0x74, 0x7A) or size < 32 or not flags & 0x8000 or flags & 0x03:
            return False
        packed, unpacked = unpack_from("<II", data, offset + 7)
        (name_size,) = unpack_from("<H", data, offset + 26)
        large = bool(flags & 0x100)
        if not name_size or 32 + (8 if large else 0) + name_size > size:
            return False
        if large:
            high_packed, high_unpacked = unpack_from("<II", data, offset + 32)
            if high_packed:
                return False
            unpacked |= high_unpacked << 32
        offset = end + packed
        if kind == 0x74 and flags & 0xE0 != 0xE0 and unpacked:
            if not packed:
                return False
            has_file = True
    return False


class _Header:
    def __init__(self, data: memoryview):
        self.data = data
        self.pos = 0

    def vint(self, limit: int = 10) -> int:
        value = 0
        for shift in range(0, 7 * limit, 7):
            byte = self.data[self.pos]
            self.pos += 1
            value |= (byte & 0x7F) << shift
            if byte < 128:
                if value.bit_length() > 64:
                    break
                return value
        raise ValueError("invalid RAR variable-length integer")


def _rar5(data: memoryview) -> bool:
    # https://www.rarlab.com/technote.htm
    offset = len(_RAR5)
    has_file = False
    for index in range(_MAX_BLOCKS):
        if offset + 5 > len(data):
            return False
        (checksum,) = unpack_from("<I", data, offset)
        start = offset + 4
        length = _Header(data[start:])
        size = length.vint(3)
        end = start + length.pos + size
        if end > len(data) or crc32(data[start:end]) != checksum:
            return False
        header = _Header(data[start + length.pos : end])
        kind, flags = header.vint(), header.vint()
        if flags & 0x18:  # split data
            return False
        extra = header.vint() if flags & 1 else 0
        packed = header.vint() if flags & 2 else 0
        offset = end + packed
        if header.pos + extra > size or offset > len(data):
            return False
        header.data = header.data[: size - extra]
        if index == 0:
            if kind != 1 or packed or header.vint() & 3:
                return False
        elif kind == 5:
            return has_file and not packed and header.vint() == 0 and end == len(data)
        elif kind in (2, 3):
            attributes, unpacked = header.vint(), header.vint()
            header.vint()  # OS attributes
            if attributes & 2:
                header.pos += 4  # mtime
            if attributes & 4:
                header.pos += 4  # member CRC
            header.vint()  # compression information
            header.vint()  # host OS
            name_size = header.vint()
            if not name_size or header.pos + name_size > len(header.data):
                return False
            if kind == 2 and not attributes & 1 and unpacked:
                if not packed:
                    return False
                has_file = True
        else:
            return False
    return False


def valid_rar(body: bytes) -> bool:
    if body.startswith(_RAR4):
        return _rar4(memoryview(body))
    if body.startswith(_RAR5):
        try:
            return _rar5(memoryview(body))
        except (IndexError, ValueError):
            return False
    return False


def valid_rar_file(path: str | Path) -> bool:
    """Run the same bounded header walk against a disk-backed object."""

    try:
        with Path(path).open("rb") as handle:
            if handle.seek(0, 2) == 0:
                return False
            handle.seek(0)
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                view = memoryview(mapped)
                try:
                    if view[: len(_RAR4)] == _RAR4:
                        return _rar4(view)
                    if view[: len(_RAR5)] == _RAR5:
                        try:
                            return _rar5(view)
                        except (IndexError, ValueError):
                            return False
                finally:
                    view.release()
    except (OSError, ValueError):
        return False
    return False
