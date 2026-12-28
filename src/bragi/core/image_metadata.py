"""Remove metadata from uploaded images, without touching the picture.

A phone photo carries the place it was taken, and bragi serves the
original file to anyone. JPEG, PNG and WebP are rewritten without
their metadata parts. AVIF finds its parts by file offset, so there the
metadata is overwritten in place. All four keep their picture data byte
for byte. TIFF is saved again, only when it contains metadata; Pillow
reads 16-bit colour as 8-bit, so that is lost.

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
# The third and fourth have their bytes swapped; Pillow opens those too.
_TIFF_SIGNATURES = (b"II*\x00", b"MM\x00*", b"II\x00*", b"MM*\x00", b"II+\x00", b"MM\x00+")
# A valid EXIF block without tags.
_EMPTY_EXIF = b"MM\x00*\x00\x00\x00\x08" + b"\x00" * 6
_AVIF_SIGNATURES = (b"ftypavif", b"ftypavis", b"ftypmif1", b"ftypmsf1")
_AFTER_JPEG_SCAN = frozenset(
    bytes([marker])
    for marker in (0xC4, 0xD8, 0xD9, 0xDA, 0xDB, 0xDC, 0xDD, *range(0xE0, 0xF0), 0xFE)
)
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
    elif data[4:12] in _AVIF_SIGNATURES:
        strip = _strip_avif
    elif data[:4] in _TIFF_SIGNATURES:
        strip = _strip_tiff
    else:
        return data
    try:
        with Image.open(io.BytesIO(data)):
            pass
        return strip(data)
    except Exception as exc:  # noqa: BLE001 -- Pillow raises many kinds for broken files
        raise ValueError(f"image can't be read: {exc}") from exc


def _orientation_only(exif: bytes) -> bytes:
    """Reduce an EXIF block to its orientation; empty when upright.

    Takes the block from the file rather than `img.getexif()`, which
    also reads the orientation from XMP. Browsers don't, so writing that
    one as EXIF would rotate a picture that was shown upright.
    """
    parsed = Image.Exif()
    try:
        parsed.load(exif)
        orientation = parsed.get(_ORIENTATION, 1)
    except Exception:  # noqa: BLE001 -- unreadable EXIF is dropped whole
        return b""
    if orientation not in range(2, 9):
        return b""
    # Big-endian TIFF header, one directory with one SHORT entry.
    return struct.pack(">2sHIHHHIHHI", b"MM", 42, 8, 1, _ORIENTATION, 3, 1, orientation, 0, 0)


def _strip_jpeg(data: bytes) -> bytes:
    out = bytearray()
    exif = b""
    pos = 2
    while (pos := data.find(b"\xff", pos)) != -1 and pos + 1 < len(data):
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker in (0xD8, 0xD9):
            # Stop where the first picture ends. Phones append more
            # (previews, HDR maps), each with its own EXIF.
            out += b"\xff\xd9"
            break
        end = pos + 2 + struct.unpack_from(">H", data, pos + 2)[0]
        payload = data[pos + 4 : end]
        if marker == 0xDA:
            # Compressed picture data runs to a marker that can follow it.
            # Any other FF is part of it: escaped, a restart, or stray.
            while (end := data.find(b"\xff", end)) != -1:
                if data[end + 1 : end + 2] in _AFTER_JPEG_SCAN:
                    break
                end += 1
            if end == -1:
                end = len(data)  # truncated upload, browsers show what is there
            out += data[pos:end]
        elif marker == 0xE0 and payload.startswith(b"JFIF\x00") and len(payload) >= 14:
            # The last two bytes are the size of a thumbnail, which follows.
            out += b"\xff\xe0\x00\x10" + payload[:12] + b"\x00\x00"
        elif marker == 0xE1 and payload.startswith(b"Exif\x00") and not exif:
            exif = _orientation_only(payload)
        elif _keep_jpeg_segment(marker, payload):
            out += data[pos:end]
        pos = end
    if exif:
        out[:0] = struct.pack(">BBH", 0xFF, 0xE1, len(exif) + 8) + b"Exif\x00\x00" + exif
    return b"\xff\xd8" + bytes(out)


def _keep_jpeg_segment(marker: int, payload: bytes) -> bool:
    if marker == 0xFE:  # comment
        return False
    if not 0xE0 <= marker <= 0xEF:
        return True
    # Adobe's says how the colours are encoded; without it they come out wrong.
    return (marker == 0xE2 and payload.startswith(b"ICC_PROFILE\x00")) or (
        marker == 0xEE and payload.startswith(b"Adobe")
    )


def _strip_png(data: bytes) -> bytes:
    out = bytearray(_PNG_SIGNATURE)
    exif = b""
    after_header = 0
    pos = len(_PNG_SIGNATURE)
    while pos + 8 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + length
        if kind in _PNG_KEEP:
            out += data[pos:end]
        elif kind == b"eXIf":
            exif = _orientation_only(data[pos + 8 : end - 4])
        if kind == b"IHDR":
            after_header = len(out)
        if kind == b"IEND":
            break
        pos = end
    if exif:
        body = b"eXIf" + exif
        out[after_header:after_header] = (
            struct.pack(">I", len(exif)) + body + struct.pack(">I", zlib.crc32(body))
        )
    return bytes(out)


def _strip_webp(data: bytes) -> bytes:
    out = bytearray(b"WEBP")
    exif = b""
    flags_at = 0
    pos = 12
    size = min(len(data), 8 + struct.unpack_from("<I", data, 4)[0])
    while pos + 8 <= size:
        kind, length = struct.unpack_from("<4sI", data, pos)
        end = pos + 8 + length + length % 2
        if kind == b"VP8X":
            flags_at = len(out) + 8
        if kind in _WEBP_KEEP:
            out += data[pos:end]
        elif kind == b"EXIF" and flags_at and out[flags_at] & 0x08:
            exif = _orientation_only(data[pos + 8 : pos + 8 + length])
        pos = end
    if flags_at:
        # The header says which parts follow: 0x08 EXIF, 0x04 XMP.
        out[flags_at] = out[flags_at] & ~0x0C | (0x08 if exif else 0)
    if exif:
        out += struct.pack("<4sI", b"EXIF", len(exif)) + exif
    return b"RIFF" + struct.pack("<I", len(out)) + bytes(out)


def _strip_avif(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as img:
        # `img.info["exif"]` can be a changed copy; these are the bytes as
        # stored. An AVIF turns its picture with a property of its own, so
        # no orientation has to be kept.
        *_, exif, _, xmp = img._decoder.get_info()  # type: ignore[attr-defined]
    blanks = []
    if exif:
        # Some files put a prefix before the EXIF block; its length is
        # stored elsewhere, so the empty block must start at the same place.
        start = min(at for mark in (b"II*\x00", b"MM\x00*") if (at := exif.find(mark)) != -1)
        blanks.append((exif, exif[:start] + _EMPTY_EXIF.ljust(len(exif) - start, b"\x00")))
    if len(xmp or b"") > 8:  # a shorter one says nothing, and could match picture data
        blanks.append((xmp, b" " * len(xmp)))
    for stored, blank in blanks:
        if len(blank) != len(stored) or stored not in data:
            raise ValueError("its metadata can't be removed")
        data = data.replace(stored, blank)
    # Boxes of other vendors, such as Content Credentials.
    pos = 0
    while pos + 8 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        if size < 8:  # runs to the end, or has a 64-bit size (over 4 GB)
            break
        if kind == b"uuid":
            box = data[pos : pos + size]
            data = data[:pos] + box[:4] + b"free" + bytes(len(box) - 8) + data[pos + size :]
        pos += size
    return data


def _strip_tiff(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as img:
        if all(set(page.getexif()) <= _STRUCTURAL_TAGS for page in ImageSequence.Iterator(img)):
            return data
        icc = img.info.get("icc_profile")
        pages = []
        for page in ImageSequence.Iterator(img):
            page.load()
            pages.append(ImageOps.exif_transpose(page) or page.copy())
    for page in pages:
        # Some encoders copy what they find here into the new file.
        page.info.clear()
    out = io.BytesIO()
    pages[0].save(
        out,
        format="TIFF",
        compression="tiff_lzw",
        save_all=True,
        append_images=pages[1:],
        **({"icc_profile": icc} if icc else {}),
    )
    return out.getvalue()
