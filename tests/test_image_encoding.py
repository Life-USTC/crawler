import hashlib
import io
from unittest.mock import Mock

import pytest

from ustc_crawler.sync import image_encoding as encoding

Image = pytest.importorskip("PIL.Image")


def _save(image, format, **options):
    with io.BytesIO() as file:
        image.save(file, format, **options)
        return file.getvalue()


def test_lossless_webp_preserves_transparency_and_all_color_channels():
    source = Image.new("RGBA", (320, 256), (32, 70, 125, 0))
    source.paste((212, 172, 43, 128), (50, 70, 150, 200))
    source.paste((250, 220, 80, 255), (170, 60, 280, 210))
    original = _save(source, "PNG", compress_level=0)

    encoded = encoding.encode_for_archive(original, "image/png")
    assert encoded.mime == "image/webp"
    assert encoded.metadata == {
        "transform": encoding.LOSSLESS_POLICY,
        "original-sha256": hashlib.sha256(original).hexdigest(),
        "original-content-type": "image/png",
        "original-size": str(len(original)),
        "original-width": "320",
        "original-height": "256",
        "original-orientation": "1",
        "stored-sha256": hashlib.sha256(encoded.body).hexdigest(),
        "stored-content-type": "image/webp",
        "stored-size": str(len(encoded.body)),
        "stored-width": "320",
        "stored-height": "256",
    }
    assert len(encoded.body) < len(original)
    with Image.open(io.BytesIO(encoded.body)) as decoded:
        assert decoded.tobytes() == source.tobytes()


@pytest.mark.parametrize(("format", "mime"), [("JPEG", "image/jpeg"), ("PNG", "image/png")])
def test_approved_photo_rotates_and_resizes_the_exact_source(format, mime):
    source = Image.new("RGB", (3000, 1200), (240, 60, 40))
    source.paste((40, 60, 240), (1500, 0, 3000, 1200))
    exif = Image.Exif()
    exif[274] = 6
    original = _save(source, format, quality=95, compress_level=0, exif=exif)
    sha = hashlib.sha256(original).hexdigest()

    assert encoding.encode_for_archive(original, mime, approved_photo_sha256="a" * 64) is None
    encoded = encoding.encode_for_archive(original, mime, approved_photo_sha256=sha)
    assert encoded.metadata["transform"] == encoding.PHOTO_POLICY
    assert encoded.metadata["original-width"] == "3000"
    assert encoded.metadata["original-height"] == "1200"
    assert encoded.metadata["original-orientation"] == "6"
    assert encoded.metadata["stored-width"] == "1024"
    assert encoded.metadata["stored-height"] == "2560"
    assert len(encoded.body) < len(original)
    with Image.open(io.BytesIO(encoded.body)) as decoded:
        assert decoded.size == (1024, 2560)
        assert 274 not in decoded.getexif()
        assert decoded.getpixel((512, 100))[0] > 200
        assert decoded.getpixel((512, 2400))[2] > 200


def test_approved_photo_preserves_the_icc_profile():
    cms = pytest.importorskip("PIL.ImageCms")
    profile = cms.ImageCmsProfile(cms.createProfile("sRGB")).tobytes()
    original = _save(
        Image.new("RGB", (1000, 500), "purple"), "PNG", compress_level=0, icc_profile=profile
    )
    result = encoding.encode_for_archive(
        original, "image/png", approved_photo_sha256=hashlib.sha256(original).hexdigest()
    )
    with Image.open(io.BytesIO(result.body)) as image:
        assert image.info["icc_profile"] == profile


@pytest.mark.parametrize(
    "kind", ["animation", "transparency", "high_bit_depth", "corrupt", "trailing"]
)
def test_photo_approval_keeps_ineligible_images_unchanged(kind):
    image = Image.new("RGB", (320, 256), "orange")
    options = {"compress_level": 0}
    if kind == "animation":
        options.update(save_all=True, append_images=[Image.new("RGB", image.size, "black")])
    if kind == "transparency":
        image = Image.new("RGBA", image.size, (22, 30, 2, 42))
    if kind == "high_bit_depth":
        image = Image.new("I;16", image.size, 4096)
    original = _save(image, "PNG", **options)
    if kind == "corrupt":
        # Keep the PNG framing but corrupt the first byte of compressed image data.
        offset = original.index(b"IDAT") + 4
        original = original[:offset] + bytes([original[offset] ^ 1]) + original[offset + 1 :]
    if kind == "trailing":
        original += b"unexpected trailer"
    sha = hashlib.sha256(original).hexdigest()
    assert encoding.encode_for_archive(original, "image/png", approved_photo_sha256=sha) is None


def test_encoder_discards_large_or_inexact_output(monkeypatch):
    original = _save(Image.new("RGB", (300, 200), "red"), "PNG", compress_level=0)
    different = _save(Image.new("RGB", (300, 200), "blue"), "WEBP", lossless=True)
    for candidate in (different, b"invalid webp", b"x" * len(original)):
        monkeypatch.setattr(Image.Image, "save", lambda _self, fp, *_a, **_kw: fp.write(candidate))
        assert encoding.encode_for_archive(original, "image/png") is None


def test_encoder_checks_input_limits_before_decoding_pixels(monkeypatch):
    original = _save(Image.new("RGB", (320, 256), "orange"), "PNG", compress_level=0)
    load = Mock(side_effect=AssertionError("over-limit image must not be decoded"))
    monkeypatch.setattr("PIL.PngImagePlugin.PngImageFile.load", load)
    monkeypatch.setattr(encoding, "MAX_LOSSLESS_PIXELS", 320 * 256 - 1)
    assert encoding.encode_for_archive(original, "image/png") is None
    load.assert_not_called()
