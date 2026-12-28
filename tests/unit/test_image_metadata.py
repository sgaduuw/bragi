"""Uploaded images lose their metadata, and nothing else."""

from __future__ import annotations

import io
import struct
import zlib

import pytest
from PIL import Image, ImageChops, ImageCms, ImageOps

from bragi.core.image_metadata import strip_metadata

SECRET = b"secret-place"
ICC = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def _exif(orientation: int = 6) -> Image.Exif:
    exif = Image.Exif()
    exif[0x0112] = orientation
    exif[0x010F] = SECRET.decode()
    gps = exif.get_ifd(0x8825)
    gps[1] = "N"
    gps[2] = (52.0, 1.0, 2.0)
    return exif


def _picture() -> Image.Image:
    # Asymmetric, so a wrong or lost rotation changes the pixels.
    img = Image.linear_gradient("L").resize((60, 40)).convert("RGB")
    img.paste((255, 0, 0), (0, 0, 20, 10))
    return img


def _encode(fmt: str, **kwargs: object) -> bytes:
    out = io.BytesIO()
    xmp = b"<x:xmpmeta>" + SECRET + b"</x:xmpmeta>"
    if fmt == "PNG":
        from PIL.PngImagePlugin import PngInfo

        info = PngInfo()
        info.add_itxt("XML:com.adobe.xmp", xmp.decode())
        info.add_text("Comment", SECRET.decode())
        kwargs["pnginfo"] = info
    else:
        kwargs["xmp"] = xmp
    _picture().save(out, fmt, exif=_exif().tobytes(), icc_profile=ICC, **kwargs)
    return out.getvalue()


def _shown(data: bytes) -> Image.Image:
    with Image.open(io.BytesIO(data)) as img:
        return (ImageOps.exif_transpose(img) or img).convert("RGB")


def _assert_no_metadata(data: bytes) -> None:
    assert SECRET not in data
    with Image.open(io.BytesIO(data)) as img:
        exif = img.getexif()
        assert not exif.get_ifd(0x8825)
        assert not exif.get_ifd(0x8769)
        assert 0x010F not in exif
        assert not img.info.get("xmp")


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "AVIF", "TIFF"])
def test_metadata_is_removed_and_the_picture_kept(fmt: str) -> None:
    data = _encode(fmt)
    with Image.open(io.BytesIO(data)) as img:
        assert img.getexif().get_ifd(0x8825), "fixture has no GPS"
    assert SECRET in data

    clean = strip_metadata(data)

    _assert_no_metadata(clean)
    with Image.open(io.BytesIO(clean)) as img:
        assert img.format == fmt
        assert img.info.get("icc_profile") == ICC
    before, after = _shown(data), _shown(clean)
    assert after.size == before.size == (40, 60)
    worst = max(high for _, high in ImageChops.difference(before, after).getextrema())
    # AVIF is the one format that is encoded again.
    assert worst <= (40 if fmt == "AVIF" else 0)
    assert strip_metadata(clean) == clean


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "AVIF", "TIFF", "GIF", "BMP"])
def test_a_clean_image_is_left_byte_identical(fmt: str) -> None:
    out = io.BytesIO()
    _picture().save(out, fmt)
    assert strip_metadata(out.getvalue()) == out.getvalue()


def test_progressive_jpeg_keeps_all_its_scans() -> None:
    data = _encode("JPEG", progressive=True)
    clean = strip_metadata(data)
    _assert_no_metadata(clean)
    assert ImageChops.difference(_shown(data), _shown(clean)).getbbox() is None


def test_pictures_embedded_after_a_jpeg_are_dropped() -> None:
    """Phones append a second JPEG (MPO), with its own EXIF."""
    out = io.BytesIO()
    _picture().save(out, "MPO", save_all=True, append_images=[_picture()], exif=_exif().tobytes())
    data = out.getvalue() + _encode("JPEG")
    with Image.open(io.BytesIO(data)) as img:
        assert img.format == "MPO"

    clean = strip_metadata(data)

    _assert_no_metadata(clean)
    assert clean.count(b"\xff\xd8\xff") == 1
    with Image.open(io.BytesIO(clean)) as img:
        assert img.format == "JPEG"


def test_animation_survives() -> None:
    frames = [Image.new("RGB", (30, 20), c) for c in ("red", "green", "blue")]
    for fmt in ("WEBP", "AVIF", "PNG"):
        out = io.BytesIO()
        frames[0].save(
            out, fmt, save_all=True, append_images=frames[1:], duration=120, exif=_exif(1)
        )
        assert SECRET in out.getvalue()
        clean = strip_metadata(out.getvalue())
        _assert_no_metadata(clean)
        with Image.open(io.BytesIO(clean)) as img:
            assert img.n_frames == 3, fmt
            img.seek(1)
            img.load()
            assert img.info["duration"] == 120, fmt


def test_unknown_png_chunks_are_dropped() -> None:
    out = io.BytesIO()
    _picture().save(out, "PNG")
    data = out.getvalue()
    body = b"caBX" + SECRET
    chunk = struct.pack(">I", len(SECRET)) + body + struct.pack(">I", zlib.crc32(body))
    assert strip_metadata(data[:33] + chunk + data[33:]) == data


@pytest.mark.parametrize("data", [b"", b"plain text", b"%PDF-1.7 whatever", b"PAR1abc"])
def test_other_files_are_untouched(data: bytes) -> None:
    assert strip_metadata(data) == data


@pytest.mark.parametrize(
    "data",
    [
        b"\xff\xd8\xff\xe1 not really",
        b"\x89PNG\r\n\x1a\n rubbish",
        b"RIFF\x10\x00\x00\x00WEBPrubbish",
        b"II*\x00rubbish",
    ],
)
def test_an_unreadable_image_is_refused(data: bytes) -> None:
    """Storing it unchanged could publish metadata we failed to find."""
    with pytest.raises(ValueError):
        strip_metadata(data)
