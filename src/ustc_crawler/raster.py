"""Identify supported raster formats independently of upstream labels."""

import mmap
import zlib


def unwrap_origin_image(body: bytes | mmap.mmap, limit: int) -> bytes | mmap.mmap:
    """Some origins send gzip bytes without Content-Encoding, even for identity requests."""
    if body[:2] != b"\x1f\x8b":
        return body
    # Bound the allocation independently of the large-image streaming limit.
    limit = min(limit, 10 * 1024**2)
    if limit <= 0 or len(body) > limit:
        return b""
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        raw = decoder.decompress(body, limit + 1)
    except zlib.error:
        return b""
    if not decoder.eof or decoder.unused_data or len(raw) > limit:
        return b""
    return raw


def jpeg_end(body: bytes | mmap.mmap) -> int | None:
    """Return the end offset of the main JPEG frame."""
    if body[:2] != b"\xff\xd8":
        return None
    size = len(body)
    pos = 2
    in_scan = saw_frame = saw_scan = False
    while pos < size:
        if in_scan:
            pos = body.find(b"\xff", pos)
            if pos < 0:
                return None
        if body[pos] != 0xFF:
            return None
        while pos < size and body[pos] == 0xFF:
            pos += 1
        if pos == size:
            return None
        marker = body[pos]
        pos += 1
        # Byte stuffing and restart markers are part of the entropy scan.
        if in_scan and (marker == 0 or 0xD0 <= marker <= 0xD7):
            continue
        if marker == 0xD9:
            return pos if saw_scan else None
        if marker < 0xC0 or 0xD0 <= marker <= 0xD8 or pos + 2 > size:
            return None
        length = (body[pos] << 8) | body[pos + 1]
        if length < 2 or pos + length > size:
            return None
        if marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if length < 11 or length != 8 + 3 * body[pos + 7]:
                return None
            saw_frame = True
        in_scan = marker == 0xDA
        if in_scan:
            if not saw_frame or length < 8 or length != 6 + 2 * body[pos + 2]:
                return None
            saw_scan = True
        pos += length
    return None


def detect_raster_type(body: bytes | mmap.mmap) -> str | None:
    if body[:3] == b"\xff\xd8\xff":
        if jpeg_end(body) is None:
            return None
        return "image/jpeg"
    signatures = {
        b"\x89PNG\r\n\x1a\n": "png",
        b"GIF87a": "gif",
        b"GIF89a": "gif",
        b"BM": "bmp",
        b"II*\0": "tiff",
        b"MM\0*": "tiff",
        b"II+\0\x08\0\0\0": "tiff",
        b"MM\0+\0\x08\0\0": "tiff",
    }
    for prefix, name in signatures.items():
        if body[: len(prefix)] == prefix:
            return "image/" + name
    if body[:4] == b"RIFF" and body[8:14] == b"WEBPVP":
        return "image/webp"
    if body[4:8] == b"ftyp":
        end = int.from_bytes(body[:4], "big")
        offset = 8
        if end == 1:
            end = int.from_bytes(body[8:16], "big")
            offset = 16
        if offset + 8 <= end <= len(body) and any(
            body[i : i + 4] in (b"avif", b"avis")
            for i in range(offset, end - 3, 4)
            if i != offset + 4
        ):
            return "image/avif"
    return None
