"""Uploaded images lose their metadata, and nothing else."""

from __future__ import annotations

import io
import struct
import zlib
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageCms, ImageOps
from PIL.TiffImagePlugin import AppendingTiffWriter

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
        assert not img.info.get("xmp", b"").strip()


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
    assert ImageChops.difference(before, after).getbbox() is None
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


def _plain(fmt: str, img: Image.Image | None = None, **kwargs: object) -> bytes:
    out = io.BytesIO()
    (img or _picture()).save(out, fmt, **kwargs)
    return out.getvalue()


def _broken_avif() -> bytes:
    """Opens, but its picture can't be decoded."""
    return _encode("AVIF")[:-10] + b"\0" * 10


def test_avif_keeps_its_picture_data_and_hdr_colours() -> None:
    data = _encode("AVIF")
    at = data.index(b"nclx") + 4
    data = data[:at] + struct.pack(">HHH", 9, 16, 9) + data[at + 6 :]
    clean = strip_metadata(data)
    _assert_no_metadata(clean)
    assert len(clean) == len(data)
    assert clean[at : at + 6] == data[at : at + 6]


def test_a_broken_avif_is_cleaned_too() -> None:
    assert SECRET not in strip_metadata(_broken_avif())


def test_tiff_with_metadata_on_a_later_page(tmp_path: Path) -> None:
    file = tmp_path / "a.tif"
    with AppendingTiffWriter(str(file), True) as writer:
        _picture().save(writer, "TIFF")
        writer.newFrame()
        _picture().save(writer, "TIFF", exif=_exif().tobytes())
        writer.newFrame()
    data = file.read_bytes()
    assert SECRET in data
    clean = strip_metadata(data)
    assert SECRET not in clean
    with Image.open(io.BytesIO(clean)) as img:
        assert img.n_frames == 2


def test_tiff_with_the_other_byte_order_mark() -> None:
    data = b"II\x00*" + _encode("TIFF")[4:]
    with Image.open(io.BytesIO(data)) as img:
        assert img.format == "TIFF"
    assert SECRET not in strip_metadata(data)


def test_jfif_thumbnail_is_dropped() -> None:
    data = _plain("JPEG")
    assert data[2:4] == b"\xff\xe0"
    payload = b"JFIF\0\1\1\0\0\1\0\1\2\2" + SECRET
    with_thumbnail = b"\xff\xd8\xff\xe0" + struct.pack(">H", len(payload) + 2) + payload + data[20:]
    assert SECRET not in strip_metadata(with_thumbnail)


def test_a_second_jpeg_after_an_unfinished_one_is_dropped() -> None:
    assert SECRET not in strip_metadata(_plain("JPEG")[:-2] + _encode("JPEG"))


@pytest.mark.parametrize("fmt", ["JPEG", "WEBP", "AVIF"])
def test_orientation_only_in_xmp_does_not_start_rotating_the_picture(fmt: str) -> None:
    """Browsers ignore it there, but obey it as EXIF."""
    data = _plain(fmt, xmp=b'<x:xmpmeta tiff:Orientation="6"/>')
    with Image.open(io.BytesIO(data)) as img:
        assert img.getexif().get(0x0112) == 6 and "exif" not in img.info
    with Image.open(io.BytesIO(strip_metadata(data))) as img:
        assert "exif" not in img.info
        assert img.size == (60, 40)


def test_stray_bytes_between_jpeg_segments_are_skipped() -> None:
    data = _plain("JPEG")
    assert strip_metadata(data[:20] + b"\0\0" + data[20:]) == data


def test_a_png_cut_off_after_its_picture_is_accepted() -> None:
    clean = strip_metadata(_plain("PNG")[:-9])
    with Image.open(io.BytesIO(clean)) as img:
        img.load()


@pytest.mark.parametrize(
    "data",
    [
        _plain("JPEG", Image.new("CMYK", (60, 40), (200, 10, 30, 0))),
        _plain("JPEG", Image.effect_noise((200, 200), 90), restart_marker_blocks=1),
        _plain("PNG", _picture().quantize(8), transparency=0),
        _plain("WEBP", Image.new("RGBA", (60, 40), (200, 10, 30, 90)), quality=50),
        _plain("AVIF", Image.new("RGBA", (60, 40), (200, 10, 30, 90))),
    ],
    ids=["cmyk", "restart-markers", "png-transparency", "webp-alpha", "avif-alpha"],
)
def test_parts_the_picture_needs_are_kept(data: bytes) -> None:
    assert strip_metadata(data) == data


def test_webp_header_no_longer_announces_metadata() -> None:
    data = _encode("WEBP")
    assert data[12:16] == b"VP8X" and data[20] & 0x0C == 0x0C
    assert strip_metadata(data)[20] & 0x0C == 0x08  # the orientation
    upright = _plain("WEBP", exif=_exif(1).tobytes(), xmp=b"<x/>")
    assert strip_metadata(upright)[20] & 0x0C == 0


def test_any_decoder_failure_is_a_value_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pillow raises RuntimeError and TypeError for some broken files."""

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("Failed to decode")

    data = _encode("TIFF")
    monkeypatch.setattr("bragi.core.image_metadata.Image.open", fail)
    with pytest.raises(ValueError):
        strip_metadata(data)


def test_the_first_exif_block_in_a_jpeg_decides_the_orientation() -> None:
    data = _plain("JPEG", exif=_exif(6).tobytes())
    other = _plain("JPEG", exif=_exif(3).tobytes())
    at = other.index(b"\xff\xe1")
    second = other[at : at + 2 + struct.unpack_from(">H", other, at + 2)[0]]
    end = data.index(b"\xff\xe1")
    end += 2 + struct.unpack_from(">H", data, end + 2)[0]
    with Image.open(io.BytesIO(strip_metadata(data[:end] + second + data[end:]))) as img:
        assert dict(img.getexif()) == {0x0112: 6}


def test_a_fill_byte_inside_jpeg_picture_data_loses_nothing() -> None:
    data = _plain("JPEG", Image.effect_noise((200, 200), 90))
    at = data.index(b"\xff\x00", data.index(b"\xff\xda") + 10)
    odd = data[:at] + b"\xff" + data[at:]
    assert strip_metadata(odd) == odd


def test_avif_extension_boxes_are_blanked() -> None:
    payload = bytes(16) + SECRET
    data = _plain("AVIF") + struct.pack(">I", len(payload) + 8) + b"uuid" + payload
    clean = strip_metadata(data)
    assert SECRET not in clean and len(clean) == len(data)
    assert ImageChops.difference(_shown(clean), _shown(data)).getbbox() is None


def test_webp_exif_that_the_header_does_not_announce_stays_off() -> None:
    data = bytearray(_plain("WEBP", exif=_exif(6).tobytes(), icc_profile=ICC))
    data[20] &= ~0x08
    clean = strip_metadata(bytes(data))
    assert clean[20] & 0x08 == 0
    assert b"EXIF" not in clean
