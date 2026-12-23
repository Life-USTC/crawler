"""Bounded WebP encoding for the direct publication image archive."""

import hashlib
import io
import mmap
import struct
import warnings
from dataclasses import dataclass

WEBP = "image/webp"
MAX_INPUT_BYTES = 32 * 1024**2
MAX_STORED_BYTES = 8 * 1024**2
MAX_LOSSLESS_PIXELS = 8_000_000
MAX_PHOTO_PIXELS = 40_000_000
PHOTO_LONG_EDGE = 2560
PHOTO_QUALITY = 85
LOSSLESS_MIN_BYTES = 64 * 1024
LOSSLESS_POLICY = "webp-lossless-v1"
PHOTO_POLICY = "webp-photo-2560-q85-v1"

# The policy retains ICC profiles. PNG chunks that describe other color spaces,
# non-square pixels, additional frames or unfamiliar rendering data are skipped.
_PNG_CHUNKS = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"iCCP", b"pHYs"}
# Full-width RGB samples and the PNG specification's sRGB fallback values.
_APPROVED_PNG_COLOR = {
    b"sBIT": b"\x08\x08\x08",
    b"sRGB": b"\x00",
    b"gAMA": struct.pack(">I", 45455),
    b"cHRM": struct.pack(">8I", 31270, 32900, 64000, 33000, 30000, 60000, 15000, 6000),
}
_FORMAT = {"image/jpeg": "JPEG", "image/png": "PNG"}


@dataclass(frozen=True)
class EncodedImage:
    body: bytes
    mime: str
    metadata: dict[str, str]


def require_webp() -> None:
    try:
        from PIL import features
    except ImportError as exc:
        raise ValueError("Install the image-compression extra to enable WebP encoding") from exc
    if not features.check("webp"):
        raise ValueError("Pillow must be built with WebP support")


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


def _eligible_png(body: bytes | mmap.mmap, *, photo: bool) -> bool:
    if body[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" or body[24:25] not in (
        b"\x01",
        b"\x02",
        b"\x04",
        b"\x08",
    ):
        return False
    approved_rgb = photo and body[24:26] == b"\x08\x02"
    seen = set()
    offset = 8
    for _ in range(8192):
        if offset + 12 > len(body):
            return False
        length, kind = struct.unpack_from(">I4s", body, offset)
        end = offset + 12 + length
        if end > len(body):
            return False
        if kind == b"IEND":
            if length != 0 or end != len(body):
                return False
            # WebP is sRGB by default. Only recognize gamma and chromaticities
            # that are redundant with an explicit, unambiguous PNG sRGB tag.
            if b"sRGB" in seen:
                return b"iCCP" not in seen
            return b"gAMA" not in seen and b"cHRM" not in seen
        if kind == b"pHYs":
            if length != 9 or b"pHYs" in seen or b"IDAT" in seen:
                return False
            x, y, unit = struct.unpack_from(">IIB", body, offset + 8)
            if x != y or x == 0 or unit not in (0, 1):
                return False
        elif kind == b"iCCP" and (kind in seen or b"PLTE" in seen or b"IDAT" in seen):
            return False
        elif kind in _APPROVED_PNG_COLOR:
            if (
                not approved_rgb
                or kind in seen
                or b"PLTE" in seen
                or b"IDAT" in seen
                or length != len(_APPROVED_PNG_COLOR[kind])
                or body[offset + 8 : end - 4] != _APPROVED_PNG_COLOR[kind]
            ):
                return False
        elif kind not in _PNG_CHUNKS and not (photo and kind == b"eXIf"):
            return False
        seen.add(kind)
        offset = end
    return False


def encode_for_archive(
    body: bytes | mmap.mmap,
    mime: str,
    *,
    approved_photo_sha256: str | None = None,
) -> EncodedImage | None:
    """Return a verified smaller representation, or leave the original to the caller."""
    if mime not in _FORMAT or not 0 < len(body) <= MAX_INPUT_BYTES:
        return None
    input_sha = hashlib.sha256(body).hexdigest() if approved_photo_sha256 else None
    photo = input_sha is not None and input_sha == approved_photo_sha256
    if not photo and (mime != "image/png" or len(body) < LOSSLESS_MIN_BYTES):
        return None
    if mime == "image/png" and not _eligible_png(body, photo=photo):
        return None
    if mime == "image/jpeg" and jpeg_end(body) != len(body):
        return None

    from PIL import Image, ImageChops, ImageOps

    try:
        # Bounds apply before loading pixels. Treat malformed metadata as an
        # encoding failure so the caller can use the normal archive fallback.
        with (
            io.BytesIO(body) as source,
            warnings.catch_warnings(action="error", category=UserWarning),
        ):
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source, formats=[_FORMAT[mime]]) as image:
                if image.format != _FORMAT[mime] or getattr(image, "is_animated", False):
                    return None
                width, height = image.size
                max_pixels = MAX_PHOTO_PIXELS if photo else MAX_LOSSLESS_PIXELS
                if width * height > max_pixels or max(width, height) > 16383:
                    return None
                if mime == "image/png":
                    image.verify()
            with Image.open(source, formats=[_FORMAT[mime]]) as image:
                if photo and mime == "image/jpeg":
                    image.draft("RGB", (PHOTO_LONG_EDGE, PHOTO_LONG_EDGE))
                image.load()
                icc = image.info.get("icc_profile") or b""
                if len(icc) > 1024**2 or (icc and image.mode not in ("RGB", "RGBA")):
                    return None
                if photo:
                    if image.mode != "RGB" or image.has_transparency_data:
                        return None
                    orientation = image.getexif().get(274, 1)
                    if orientation not in range(1, 9):
                        return None
                    image.thumbnail((PHOTO_LONG_EDGE, PHOTO_LONG_EDGE), Image.Resampling.LANCZOS)
                    ImageOps.exif_transpose(image, in_place=True)
                else:
                    orientation = 1
                    mode = "RGBA" if image.has_transparency_data else "RGB"
                    if image.mode != mode:
                        image = image.convert(mode)
                stored_size = image.size
                with io.BytesIO() as output:
                    image.save(
                        output,
                        "WEBP",
                        lossless=not photo,
                        exact=True,
                        quality=PHOTO_QUALITY if photo else 60,
                        method=3 if photo else 1,
                        icc_profile=icc,
                    )
                    stored = output.getvalue()
                if not 0 < len(stored) <= MAX_STORED_BYTES or len(stored) >= len(body):
                    return None
                with Image.open(io.BytesIO(stored), formats=["WEBP"]) as decoded:
                    decoded.load()
                    if (
                        decoded.size != stored_size
                        or decoded.is_animated
                        or (image.mode == "RGB" and decoded.mode != "RGB")
                        or (decoded.info.get("icc_profile") or b"") != icc
                    ):
                        return None
                    if not photo and ImageChops.difference(
                        image, decoded.convert(image.mode)
                    ).getbbox(alpha_only=False):
                        return None
    except (
        OSError,
        ValueError,
        SyntaxError,
        struct.error,
        UserWarning,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
    ):
        return None

    return EncodedImage(
        body=stored,
        mime=WEBP,
        metadata={
            "transform": PHOTO_POLICY if photo else LOSSLESS_POLICY,
            "original-sha256": input_sha or hashlib.sha256(body).hexdigest(),
            "original-content-type": mime,
            "original-size": str(len(body)),
            "original-width": str(width),
            "original-height": str(height),
            "original-orientation": str(orientation),
            "stored-sha256": hashlib.sha256(stored).hexdigest(),
            "stored-content-type": WEBP,
            "stored-size": str(len(stored)),
            "stored-width": str(stored_size[0]),
            "stored-height": str(stored_size[1]),
        },
    )
