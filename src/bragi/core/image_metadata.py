"""Remove metadata from uploaded images, without touching the picture.

A phone photo carries the place it was taken, and bragi serves the
original file to anyone. JPEG, PNG and WebP are rewritten without
their metadata parts, so the picture data stays byte for byte the
same. AVIF and TIFF store metadata by file offset; those are encoded
again, and only when they contain any.

Kept: the colour profile, and the orientation, which is written back
as an EXIF block with that single tag. Turning the pixels instead
would mean encoding a JPEG again.
"""

from __future__ import annotations

import io
import struct
import zlib
from collections.abc import Callable

from PIL import Image, ImageOps, ImageSequence

_ORIENTATION = 0x0112

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_TIFF_SIGNATURES = (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")
_AVIF_SIGNATURES = (b"ftypavif", b"ftypavis", b"ftypmif1", b"ftypmsf1")
# Chunks that affect how the picture looks. Everything else goes, also
# types invented later; unknown ones may hold anything.
_PNG_KEEP = frozenset(
    b"IHDR PLTE IDAT IEND tRNS gAMA cHRM sRGB iCCP cICP mDCV cLLI sBIT bKGD pHYs "
    b"acTL fcTL fdAT".split()
)
_WEBP_KEEP = frozenset({b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF", b"ICCP"})
# Tags a TIFF needs to describe its pixels, plus orientation and the
# colour profile. Pillow reports them as "EXIF" too.
_STRUCTURAL_TAGS = frozenset(
    {254, 255, 256, 257, 258, 259, 262, 266, 273, _ORIENTATION, 277, 278, 279, 280, 281}
    | {282, 283, 284, 296, 301, 317, 318, 319, 320, 322, 323, 324, 325, 338, 339, 347}
    | {529, 530, 531, 532, 34675}
)


def strip_metadata(data: bytes) -> bytes:
    """Return `data` without EXIF, GPS, XMP, IPTC, comments and thumbnails.

    Files that are not one of the five formats come back unchanged. So
    do GIF and BMP: they have no EXIF.
    # ponytail: a GIF can hold XMP or a comment; parse its blocks if
    # that ever matters.

    Raises ValueError for an image that can't be read, because it could
    not be cleaned either.
    """
    strip: Callable[[bytes], bytes]
    if data.startswith(b"\xff\xd8\xff"):
        strip = _strip_jpeg
    elif data.startswith(_PNG_SIGNATURE):
        strip = _strip_png
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        strip = _strip_webp
    elif data[:4] in _TIFF_SIGNATURES or data[4:12] in _AVIF_SIGNATURES:
        strip = _reencode
    else:
        return data
    try:
        return strip(data)
    except (OSError, SyntaxError, struct.error, IndexError, Image.DecompressionBombError) as exc:
        raise ValueError(f"image can't be read: {exc}") from exc


def _orientation_exif(data: bytes) -> bytes:
    """An EXIF block with only the orientation; empty when upright."""
    with Image.open(io.BytesIO(data)) as img:
        orientation = img.getexif().get(_ORIENTATION, 1)
    if orientation not in range(2, 9):
        return b""
    # Big-endian TIFF header, one directory with one SHORT entry.
    return struct.pack(">2sHIHHHIHHI", b"MM", 42, 8, 1, _ORIENTATION, 3, 1, orientation, 0, 0)


def _strip_jpeg(data: bytes) -> bytes:
    out = bytearray(b"\xff\xd8")
    if exif := _orientation_exif(data):
        out += struct.pack(">BBH", 0xFF, 0xE1, len(exif) + 8) + b"Exif\x00\x00" + exif
    pos = 2
    while pos < len(data):
        if data[pos] != 0xFF:
            raise ValueError("image can't be read: broken JPEG")
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker == 0xD9:
            # Stop at the end of the first picture. Phones append more
            # (previews, HDR maps), each with its own EXIF.
            return bytes(out + b"\xff\xd9")
        end = pos + 2 + struct.unpack_from(">H", data, pos + 2)[0]
        segment = data[pos:end]
        if marker == 0xDA:
            # Compressed picture data runs to the next real marker;
            # FF00 is an escaped FF and FFD0 to FFD7 are part of it.
            while (end := data.find(b"\xff", end)) != -1:
                if end + 1 < len(data) and not (
                    data[end + 1] == 0 or 0xD0 <= data[end + 1] <= 0xD7
                ):
                    break
                end += 2
            if end == -1:
                end = len(data)
            segment = data[pos:end]
        if _keep_jpeg_segment(marker, segment[4:]):
            out += segment
        pos = end
    return bytes(out)  # truncated upload, browsers show what is there


def _keep_jpeg_segment(marker: int, payload: bytes) -> bool:
    if marker == 0xFE:  # comment
        return False
    if not 0xE0 <= marker <= 0xEF:
        return True
    return (
        (marker == 0xE0 and payload.startswith(b"JFIF\x00"))
        or (marker == 0xE2 and payload.startswith(b"ICC_PROFILE\x00"))
        # Says how the colours are encoded; without it they come out wrong.
        or (marker == 0xEE and payload.startswith(b"Adobe"))
    )


def _strip_png(data: bytes) -> bytes:
    out = bytearray(_PNG_SIGNATURE)
    exif = _orientation_exif(data)
    pos = len(_PNG_SIGNATURE)
    while pos < len(data):
        length, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + length
        if kind in _PNG_KEEP:
            out += data[pos:end]
        if kind == b"IHDR" and exif:
            body = b"eXIf" + exif
            out += struct.pack(">I", len(exif)) + body + struct.pack(">I", zlib.crc32(body))
        if kind == b"IEND":
            break
        pos = end
    return bytes(out)


def _strip_webp(data: bytes) -> bytes:
    exif = _orientation_exif(data)
    out = bytearray(b"WEBP")
    pos = 12
    size = min(len(data), 8 + struct.unpack_from("<I", data, 4)[0])
    while pos < size:
        kind, length = struct.unpack_from("<4sI", data, pos)
        end = pos + 8 + length + length % 2
        if kind == b"VP8X":
            # The header says which parts follow: 0x08 EXIF, 0x04 XMP.
            flags = data[pos + 8] & ~0x0C | (0x08 if exif else 0)
            out += data[pos : pos + 8] + bytes([flags]) + data[pos + 9 : end]
        elif kind in _WEBP_KEEP:
            out += data[pos:end]
        pos = end
    if exif:
        out += struct.pack("<4sI", b"EXIF", len(exif)) + exif
    return b"RIFF" + struct.pack("<I", len(out)) + bytes(out)


def _reencode(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as img:
        if not set(img.getexif()) - _STRUCTURAL_TAGS and not img.info.get("xmp"):
            return data
        fmt = img.format or ""
        icc = img.info.get("icc_profile")
        frames = []
        durations = []
        for frame in ImageSequence.Iterator(img):
            frame.load()
            durations.append(frame.info.get("duration", 0))
            frames.append(ImageOps.exif_transpose(frame) or frame.copy())
    for frame in frames:
        # Some encoders copy what they find here into the new file.
        frame.info.clear()
    out = io.BytesIO()
    options: dict[str, object] = {"icc_profile": icc} if icc else {}
    if fmt == "AVIF":
        options["quality"] = 90
    else:
        options["compression"] = "tiff_lzw"
    if len(frames) > 1:
        options.update(save_all=True, append_images=frames[1:])
        if fmt == "AVIF":
            options["duration"] = durations
    frames[0].save(out, format=fmt, **options)
    return out.getvalue()
