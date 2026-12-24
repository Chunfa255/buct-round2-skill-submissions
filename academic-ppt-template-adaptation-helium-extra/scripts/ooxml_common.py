#!/usr/bin/env python3
"""Shared OOXML constants, namespace helpers, image header inspection, and text metrics.

Pure Python 3.9+ standard library only (zero third-party pip dependencies).
"""

from __future__ import annotations

import colorsys
import hashlib
import io
import math
import os
import posixpath
import re
import struct
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

EMU_PER_INCH = 914400
EMU_PER_PT = 12700

PPTX_MAIN_CT = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
POTX_MAIN_CT = "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml"
CHARTEX_REL_TYPE = "http://schemas.microsoft.com/office/2014/relationships/chartEx"
CHARTEX_CONTENT_TYPE = "application/vnd.ms-office.chartex+xml"

NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "a14": "http://schemas.microsoft.com/office/drawing/2010/main",
    "a16": "http://schemas.microsoft.com/office/drawing/2014/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "p14": "http://schemas.microsoft.com/office/powerpoint/2010/main",
    "p15": "http://schemas.microsoft.com/office/powerpoint/2012/main",
    "p159": "http://schemas.microsoft.com/office/powerpoint/2015/09/main",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "c14": "http://schemas.microsoft.com/office/drawing/2007/8/2/chart",
    "c15": "http://schemas.microsoft.com/office/drawing/2012/chart",
    "c16": "http://schemas.microsoft.com/office/drawing/2014/chart",
    "c16r2": "http://schemas.microsoft.com/office/drawing/2015/06/chart",
    "cx": "http://schemas.microsoft.com/office/drawing/2014/chartex",
    "dgm": "http://schemas.openxmlformats.org/drawingml/2006/diagram",
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "asvg": "http://schemas.microsoft.com/office/drawing/2016/SVG/main",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
    "ct": "http://schemas.openxmlformats.org/package/2006/content-types",
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
}

for _prefix, _uri in NS.items():
    # LibreOffice requires a default namespace in [Content_Types].xml.
    ET.register_namespace("" if _prefix == "ct" else _prefix, _uri)

REL_TYPES = {
    "slide": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide",
    "slideLayout": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout",
    "slideMaster": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster",
    "theme": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme",
    "notesSlide": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide",
    "notesMaster": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesMaster",
    "image": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image",
    "chart": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart",
    "chartEx": CHARTEX_REL_TYPE,
    "package": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/package",
    "oleObject": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject",
    "officeDocument": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
}

CONTENT_TYPES = {
    "presentation": PPTX_MAIN_CT,
    "template": POTX_MAIN_CT,
    "slide": "application/vnd.openxmlformats-officedocument.presentationml.slide+xml",
    "slideLayout": "application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml",
    "slideMaster": "application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml",
    "notesSlide": "application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml",
    "notesMaster": "application/vnd.openxmlformats-officedocument.presentationml.notesMaster+xml",
    "theme": "application/vnd.openxmlformats-officedocument.theme+xml",
    "chart": "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
    "chartEx": CHARTEX_CONTENT_TYPE,
    "chartStyle": "application/vnd.ms-office.chartstyle+xml",
    "chartColorStyle": "application/vnd.ms-office.chartcolorstyle+xml",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

EXTRA_EXT_CONTENT_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls": "application/vnd.ms-excel",
    "bin": "application/vnd.openxmlformats-officedocument.oleObject",
}

IMAGE_EXT_CONTENT_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "svg": "image/svg+xml",
    "webp": "image/webp",
}

DEFAULT_CLR_MAP = {
    "bg1": "lt1",
    "tx1": "dk1",
    "bg2": "lt2",
    "tx2": "dk2",
    "accent1": "accent1",
    "accent2": "accent2",
    "accent3": "accent3",
    "accent4": "accent4",
    "accent5": "accent5",
    "accent6": "accent6",
    "hlink": "hlink",
    "folHlink": "folHlink",
}

PLACEHOLDER_LEAK_RE = re.compile(
    r"(?:\bTODO\b|\bTBD\b|\blorem\s+ipsum\b|click\s+to\s+add\b|单击此处添加|示例文本|请在此输入)",
    re.IGNORECASE,
)

# Max decompressed scanline buffer for PNG decompression-bomb guard (128 MiB)
_MAX_PNG_RAW_BYTES = 128 * 1024 * 1024


def qn(prefix: str, tag: str) -> str:
    return f"{{{NS[prefix]}}}{tag}"


def rels_path_for(part_path: str) -> str:
    """Return the .rels zip path for a given OOXML part path (e.g. ppt/slides/slide1.xml)."""
    clean = part_path.lstrip("/")
    if not clean:
        return "_rels/.rels"
    dirname, basename = posixpath.split(clean)
    if dirname:
        return posixpath.join(dirname, "_rels", f"{basename}.rels")
    return posixpath.join("_rels", f"{basename}.rels")


def resolve_target(source_part: str, target: str) -> str:
    """Resolve a relative OOXML relationship Target against source_part."""
    if target.startswith("/"):
        return target.lstrip("/")
    base_dir = posixpath.dirname(source_part.lstrip("/"))
    return posixpath.normpath(posixpath.join(base_dir, target))


def parse_rels_bytes(data: bytes) -> List[Dict[str, str]]:
    """Parse a .rels XML blob into a list of relationship dicts."""
    root = ET.fromstring(data)
    out: List[Dict[str, str]] = []
    for rel in root:
        if rel.tag.endswith("Relationship"):
            out.append(
                {
                    "id": rel.attrib.get("Id", ""),
                    "type": rel.attrib.get("Type", ""),
                    "target": rel.attrib.get("Target", ""),
                    "target_mode": rel.attrib.get("TargetMode", ""),
                }
            )
    return out


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def emu_to_in(emu: int) -> float:
    return round(emu / EMU_PER_INCH, 3)


def emu_to_pt(emu: int) -> float:
    return round(emu / EMU_PER_PT, 2)


def pt_to_hundredths(pt: float) -> int:
    return int(round(pt * 100))


def _parse_exif_orientation(tiff_data: bytes) -> int:
    """Parse EXIF TIFF IFD0 Orientation tag (0x0112); returns 1 if absent/invalid."""
    if len(tiff_data) < 16:
        return 1
    if tiff_data[:2] == b"II":
        endian = "<"
    elif tiff_data[:2] == b"MM":
        endian = ">"
    else:
        return 1
    try:
        magic = struct.unpack(endian + "H", tiff_data[2:4])[0]
        if magic != 42:
            return 1
        ifd_off = struct.unpack(endian + "I", tiff_data[4:8])[0]
        if ifd_off + 2 > len(tiff_data):
            return 1
        num_entries = struct.unpack(endian + "H", tiff_data[ifd_off : ifd_off + 2])[0]
        pos = ifd_off + 2
        for _ in range(min(num_entries, 128)):
            if pos + 12 > len(tiff_data):
                break
            tag, ftype, count = struct.unpack(endian + "HHI", tiff_data[pos : pos + 8])
            if tag == 0x0112 and ftype == 3 and count >= 1:
                return struct.unpack(endian + "H", tiff_data[pos + 8 : pos + 10])[0]
            pos += 12
    except struct.error:
        return 1
    return 1


def inspect_image_bytes(data: bytes, filename_hint: str = "") -> Dict[str, object]:
    """Validate image magic bytes and extract pixel dimensions using pure stdlib.

    Supports PNG, JPEG, GIF, BMP, and basic SVG. Returns:
        {"valid": bool, "format": str|None, "width": int|None, "height": int|None, "error": str|None, "bytes": int}
    """
    n = len(data)
    if n == 0:
        return {"valid": False, "format": None, "width": None, "height": None, "error": "empty_file", "bytes": 0}

    # PNG: full chunk framing, CRC-32, required chunks (IHDR/PLTE/IDAT/IEND), and zlib decode integrity
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if n < 33:
            return {"valid": False, "format": "png", "width": None, "height": None, "error": "truncated_png", "bytes": n}
        pos = 8
        width = height = None
        bit_depth = color_type = interlace = None
        has_ihdr = False
        has_plte = False
        has_idat = False
        has_iend = False
        idat_chunks: List[bytes] = []
        valid_color_depths = {
            0: (1, 2, 4, 8, 16),
            2: (8, 16),
            3: (1, 2, 4, 8),
            4: (8, 16),
            6: (8, 16),
        }
        channels_by_color = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}

        while pos < n:
            if pos + 12 > n:
                return {"valid": False, "format": "png", "width": width, "height": height, "error": "truncated_png_chunk_header", "bytes": n}
            chunk_len = struct.unpack(">I", data[pos : pos + 4])[0]
            chunk_type = data[pos + 4 : pos + 8]
            data_start = pos + 8
            data_end = data_start + chunk_len
            crc_end = data_end + 4
            if crc_end > n:
                return {"valid": False, "format": "png", "width": width, "height": height, "error": f"truncated_png_chunk:{chunk_type.decode('latin1', errors='replace')}", "bytes": n}
            chunk_data = data[data_start:data_end]
            stored_crc = struct.unpack(">I", data[data_end:crc_end])[0]
            calc_crc = zlib.crc32(chunk_type)
            calc_crc = zlib.crc32(chunk_data, calc_crc) & 0xFFFFFFFF
            if calc_crc != stored_crc:
                return {"valid": False, "format": "png", "width": width, "height": height, "error": f"png_crc_mismatch:{chunk_type.decode('latin1', errors='replace')}", "bytes": n}

            if not has_ihdr:
                if chunk_type != b"IHDR" or chunk_len != 13:
                    return {"valid": False, "format": "png", "width": None, "height": None, "error": "missing_or_invalid_ihdr", "bytes": n}
                width, height, bit_depth, color_type, comp_m, filt_m, interlace = struct.unpack(">IIBBBBB", chunk_data)
                if width <= 0 or height <= 0 or width > 50000 or height > 50000:
                    return {"valid": False, "format": "png", "width": width, "height": height, "error": "invalid_png_dimensions", "bytes": n}
                if comp_m != 0 or filt_m != 0 or interlace not in (0, 1):
                    return {"valid": False, "format": "png", "width": width, "height": height, "error": "invalid_png_ihdr_params", "bytes": n}
                if color_type not in valid_color_depths or bit_depth not in valid_color_depths[color_type]:
                    return {"valid": False, "format": "png", "width": width, "height": height, "error": "invalid_png_color_depth", "bytes": n}
                has_ihdr = True
            elif chunk_type == b"PLTE":
                if chunk_len == 0 or chunk_len % 3 != 0 or chunk_len > 768:
                    return {"valid": False, "format": "png", "width": width, "height": height, "error": "invalid_png_plte", "bytes": n}
                has_plte = True
            elif chunk_type == b"IDAT":
                has_idat = True
                idat_chunks.append(chunk_data)
            elif chunk_type == b"IEND":
                if chunk_len != 0:
                    return {"valid": False, "format": "png", "width": width, "height": height, "error": "invalid_png_iend_length", "bytes": n}
                has_iend = True
                pos = crc_end
                break

            pos = crc_end

        if not has_ihdr:
            return {"valid": False, "format": "png", "width": None, "height": None, "error": "missing_png_ihdr", "bytes": n}
        if color_type == 3 and not has_plte:
            return {"valid": False, "format": "png", "width": width, "height": height, "error": "missing_png_plte", "bytes": n}
        if not has_idat or not any(idat_chunks):
            return {"valid": False, "format": "png", "width": width, "height": height, "error": "missing_png_idat", "bytes": n}
        if not has_iend:
            return {"valid": False, "format": "png", "width": width, "height": height, "error": "truncated_png_missing_iend", "bytes": n}

        # Guard against PNG decompression bombs and verify zlib stream completeness
        channels = channels_by_color[color_type]  # type: ignore[index]
        if interlace == 0:
            row_bytes = (width * channels * bit_depth + 7) // 8  # type: ignore[operator]
            expected_len = height * (1 + row_bytes)  # type: ignore[operator]
        else:
            adam7 = [(0, 8, 0, 8), (4, 8, 0, 8), (0, 4, 4, 8), (2, 4, 0, 4), (0, 2, 2, 4), (1, 2, 0, 2), (0, 1, 1, 2)]
            expected_len = 0
            for x0, dx, y0, dy in adam7:
                pw = (width - x0 + dx - 1) // dx if width > x0 else 0  # type: ignore[operator]
                ph = (height - y0 + dy - 1) // dy if height > y0 else 0  # type: ignore[operator]
                if pw > 0 and ph > 0:
                    rb = (pw * channels * bit_depth + 7) // 8  # type: ignore[operator]
                    expected_len += ph * (1 + rb)
        if expected_len > _MAX_PNG_RAW_BYTES:
            return {"valid": False, "format": "png", "width": width, "height": height, "error": f"png_too_large_decoded:{expected_len}", "bytes": n}

        try:
            decomp = zlib.decompressobj()
            raw = decomp.decompress(b"".join(idat_chunks), expected_len + 1)
            if not decomp.unconsumed_tail:
                raw += decomp.flush()
            if len(raw) > expected_len:
                return {"valid": False, "format": "png", "width": width, "height": height, "error": f"png_decoded_length_mismatch:{len(raw)}!={expected_len}", "bytes": n}
            if not decomp.eof:
                return {"valid": False, "format": "png", "width": width, "height": height, "error": "truncated_png_zlib_stream", "bytes": n}
        except zlib.error as exc:
            return {"valid": False, "format": "png", "width": width, "height": height, "error": f"png_zlib_decode_error:{exc}", "bytes": n}

        if interlace == 0:
            row_bytes = (width * channels * bit_depth + 7) // 8  # type: ignore[operator]
            if len(raw) != expected_len:
                return {"valid": False, "format": "png", "width": width, "height": height, "error": f"png_decoded_length_mismatch:{len(raw)}!={expected_len}", "bytes": n}
            # Validate scanline filter type bytes (must be 0..4)
            stride = 1 + row_bytes
            for r_i in range(height):  # type: ignore[arg-type]
                if raw[r_i * stride] > 4:
                    return {"valid": False, "format": "png", "width": width, "height": height, "error": "invalid_png_filter_type", "bytes": n}
        else:
            adam7 = [(0, 8, 0, 8), (4, 8, 0, 8), (0, 4, 4, 8), (2, 4, 0, 4), (0, 2, 2, 4), (1, 2, 0, 2), (0, 1, 1, 2)]
            offset = 0
            for x0, dx, y0, dy in adam7:
                pw = (width - x0 + dx - 1) // dx if width > x0 else 0  # type: ignore[operator]
                ph = (height - y0 + dy - 1) // dy if height > y0 else 0  # type: ignore[operator]
                if pw > 0 and ph > 0:
                    rb = (pw * channels * bit_depth + 7) // 8  # type: ignore[operator]
                    stride = 1 + rb
                    if offset + ph * stride > len(raw):
                        return {"valid": False, "format": "png", "width": width, "height": height, "error": "png_adam7_decoded_length_mismatch", "bytes": n}
                    for r_i in range(ph):
                        if raw[offset + r_i * stride] > 4:
                            return {"valid": False, "format": "png", "width": width, "height": height, "error": "invalid_png_filter_type", "bytes": n}
                    offset += ph * stride
            if len(raw) != expected_len:
                return {"valid": False, "format": "png", "width": width, "height": height, "error": f"png_decoded_length_mismatch:{len(raw)}!={expected_len}", "bytes": n}

        return {"valid": True, "format": "png", "width": width, "height": height, "error": None, "bytes": n}

    # JPEG: require SOF, SOS with entropy scan payload, EOI marker, and parse EXIF orientation
    if data[:2] == b"\xff\xd8":
        i = 2
        w = h = None
        has_sos = False
        sos_end = None
        exif_orient = 1
        while i + 2 <= n:
            if data[i] != 0xFF:
                return {"valid": False, "format": "jpeg", "width": w, "height": h, "error": "corrupted_jpeg_marker", "bytes": n}
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker == 0xD8:
                continue
            if marker == 0xD9:
                break
            if 0xD0 <= marker <= 0xD7 or marker == 0x01:
                continue
            if i + 2 > n:
                return {"valid": False, "format": "jpeg", "width": w, "height": h, "error": "truncated_jpeg_segment", "bytes": n}
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                return {"valid": False, "format": "jpeg", "width": w, "height": h, "error": "truncated_jpeg_segment", "bytes": n}
            seg_data = data[i + 2 : i + seg_len]
            if marker == 0xE1 and seg_data.startswith(b"Exif\x00\x00"):
                parsed_o = _parse_exif_orientation(seg_data[6:])
                if parsed_o in range(1, 9):
                    exif_orient = parsed_o
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if len(seg_data) >= 5:
                    h_cand, w_cand = struct.unpack(">HH", seg_data[1:5])
                    if w_cand > 0 and h_cand > 0:
                        w, h = w_cand, h_cand
            if marker == 0xDA:  # SOS
                has_sos = True
                sos_end = i + seg_len
                break
            i += seg_len
        if not w or not h:
            return {"valid": False, "format": "jpeg", "width": None, "height": None, "error": "jpeg_sof_not_found", "bytes": n}
        if not has_sos or sos_end is None or sos_end >= n:
            return {"valid": False, "format": "jpeg", "width": w, "height": h, "error": "truncated_jpeg_missing_sos", "bytes": n}
        eoi_pos = data.rfind(b"\xff\xd9", sos_end)
        if eoi_pos < 0 or eoi_pos <= sos_end:
            return {"valid": False, "format": "jpeg", "width": w, "height": h, "error": "truncated_jpeg_missing_eoi", "bytes": n}
        res_jpg: Dict[str, object] = {"valid": True, "format": "jpeg", "width": w, "height": h, "error": None, "bytes": n}
        if exif_orient != 1:
            res_jpg["exif_orientation"] = exif_orient
            if exif_orient in (5, 6, 7, 8):
                res_jpg["display_width"] = h
                res_jpg["display_height"] = w
            else:
                res_jpg["display_width"] = w
                res_jpg["display_height"] = h
        return res_jpg

    # GIF: require valid header, at least one image descriptor (0x2C), and trailer (0x3B)
    if data[:6] in (b"GIF87a", b"GIF89a"):
        if n < 14:
            return {"valid": False, "format": "gif", "width": None, "height": None, "error": "truncated_gif", "bytes": n}
        w, h = struct.unpack("<HH", data[6:10])
        if w <= 0 or h <= 0:
            return {"valid": False, "format": "gif", "width": w, "height": h, "error": "invalid_gif_dimensions", "bytes": n}
        packed = data[10]
        pos = 13
        if packed & 0x80:
            gct_size = 3 * (2 ** ((packed & 0x07) + 1))
            pos += gct_size
        if pos >= n:
            return {"valid": False, "format": "gif", "width": w, "height": h, "error": "truncated_gif_body", "bytes": n}
        has_img_desc = False
        has_trailer = False
        while pos < n:
            intro = data[pos]
            pos += 1
            if intro == 0x3B:
                has_trailer = True
                break
            elif intro == 0x21:  # Extension block
                if pos >= n:
                    break
                pos += 1  # label
                while pos < n:
                    bsz = data[pos]
                    pos += 1
                    if bsz == 0:
                        break
                    pos += bsz
            elif intro == 0x2C:  # Image descriptor
                if pos + 9 > n:
                    return {"valid": False, "format": "gif", "width": w, "height": h, "error": "truncated_gif_image_descriptor", "bytes": n}
                ipacked = data[pos + 8]
                pos += 9
                if ipacked & 0x80:
                    pos += 3 * (2 ** ((ipacked & 0x07) + 1))
                if pos >= n:
                    return {"valid": False, "format": "gif", "width": w, "height": h, "error": "truncated_gif_lzw", "bytes": n}
                pos += 1  # LZW minimum code size
                while pos < n:
                    bsz = data[pos]
                    pos += 1
                    if bsz == 0:
                        break
                    pos += bsz
                has_img_desc = True
            else:
                return {"valid": False, "format": "gif", "width": w, "height": h, "error": f"invalid_gif_block:0x{intro:02x}", "bytes": n}
        if not has_img_desc:
            return {"valid": False, "format": "gif", "width": w, "height": h, "error": "missing_gif_image_data", "bytes": n}
        if not has_trailer:
            return {"valid": False, "format": "gif", "width": w, "height": h, "error": "truncated_gif_missing_trailer", "bytes": n}
        return {"valid": True, "format": "gif", "width": w, "height": h, "error": None, "bytes": n}

    # BMP: validate header, bfOffBits, and pixel payload length for uncompressed BI_RGB
    if data[:2] == b"BM":
        if n < 54:
            return {"valid": False, "format": "bmp", "width": None, "height": None, "error": "truncated_bmp", "bytes": n}
        bf_size, _r1, _r2, bf_off = struct.unpack("<IHHI", data[2:14])
        dib_size = struct.unpack("<I", data[14:18])[0]
        if dib_size < 40 or 14 + dib_size > n:
            return {"valid": False, "format": "bmp", "width": None, "height": None, "error": "truncated_bmp_dib", "bytes": n}
        w, h = struct.unpack("<ii", data[18:26])
        bpp = struct.unpack("<H", data[28:30])[0]
        comp = struct.unpack("<I", data[30:34])[0]
        h = abs(h)
        if w <= 0 or h <= 0:
            return {"valid": False, "format": "bmp", "width": w, "height": h, "error": "invalid_bmp_dimensions", "bytes": n}
        if bf_off < 14 + dib_size or bf_off >= n:
            return {"valid": False, "format": "bmp", "width": w, "height": h, "error": "truncated_bmp_missing_pixels", "bytes": n}
        if comp == 0 and bpp in (1, 4, 8, 16, 24, 32):
            row_stride = ((w * bpp + 31) // 32) * 4
            expected_px = row_stride * h
            if bf_off + expected_px > n:
                return {"valid": False, "format": "bmp", "width": w, "height": h, "error": f"truncated_bmp_pixels:{n - bf_off}<{expected_px}", "bytes": n}
        return {"valid": True, "format": "bmp", "width": w, "height": h, "error": None, "bytes": n}

    # WebP: RIFF....WEBP container with VP8 / VP8L / VP8X dimensions
    if n >= 16 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        riff_sz = struct.unpack("<I", data[4:8])[0]
        if riff_sz + 8 > n:
            return {"valid": False, "format": "webp", "width": None, "height": None, "error": "truncated_webp", "bytes": n}
        chunk_tag = data[12:16]
        w = h = None
        if chunk_tag == b"VP8X" and n >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
        elif chunk_tag == b"VP8L" and n >= 25 and data[20] == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
        elif chunk_tag == b"VP8 " and n >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
            h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
        if not w or not h or w <= 0 or h <= 0:
            return {"valid": False, "format": "webp", "width": w, "height": h, "error": "invalid_webp_dimensions", "bytes": n}
        return {"valid": True, "format": "webp", "width": w, "height": h, "error": None, "bytes": n}

    # SVG (basic check; note LibreOffice/older PPT may need PNG fallback, flag clearly)
    head_text = data[:512].decode("utf-8", errors="ignore").lstrip()
    if "<svg" in head_text.lower() or filename_hint.lower().endswith(".svg"):
        try:
            root = ET.fromstring(data)
            if not root.tag.lower().endswith("svg"):
                return {"valid": False, "format": "svg", "width": None, "height": None, "error": "invalid_svg_root", "bytes": n}
            vb = root.attrib.get("viewBox", "")
            w = h = None
            if vb:
                parts = re.split(r"[\s,]+", vb.strip())
                if len(parts) == 4:
                    w = int(round(float(parts[2])))
                    h = int(round(float(parts[3])))
            if w is None or h is None:
                ws = re.match(r"([0-9.]+)", root.attrib.get("width", ""))
                hs = re.match(r"([0-9.]+)", root.attrib.get("height", ""))
                if ws and hs:
                    w = int(round(float(ws.group(1))))
                    h = int(round(float(hs.group(1))))
            if not w or not h or w <= 0 or h <= 0:
                return {"valid": False, "format": "svg", "width": w, "height": h, "error": "svg_missing_dimensions", "bytes": n}
            return {"valid": True, "format": "svg", "width": w, "height": h, "error": None, "bytes": n}
        except Exception as exc:
            return {"valid": False, "format": "svg", "width": None, "height": None, "error": f"svg_parse_error:{exc}", "bytes": n}

    return {
        "valid": False,
        "format": None,
        "width": None,
        "height": None,
        "error": f"unrecognized_image_header:{data[:8].hex()}",
        "bytes": n,
    }


def char_width_em(ch: str) -> float:
    """Approximate visual glyph width in em units for CJK + Latin mixed academic text."""
    code = ord(ch)
    if code >= 0x2E80:
        return 1.02
    if ch in " \t":
        return 0.28
    if ch in "ilI1|.,:;!'`":
        return 0.32
    if ch in "mwMW@#%&":
        return 0.80
    if ch.isupper():
        return 0.64
    return 0.54


def estimate_paragraph_lines(text: str, usable_width_pt: float, font_pt: float, bullet_indent_pt: float = 0.0) -> int:
    """Estimate wrapped line count for a single paragraph."""
    if not text.strip():
        return 1
    eff_width = max(usable_width_pt - bullet_indent_pt, font_pt * 2.0)
    total_lines = 0
    for hard_line in text.split("\n"):
        if not hard_line:
            total_lines += 1
            continue
        cur_w = 0.0
        lines = 1
        # Tokenize keeping CJK single-char breakable and Latin word-breakable
        tokens = re.findall(r"[\u2e80-\uffff]|[A-Za-z0-9_./%+-]+|\s+|.", hard_line)
        for tok in tokens:
            tok_w = sum(char_width_em(c) for c in tok) * font_pt
            if cur_w > 0 and cur_w + tok_w > eff_width:
                lines += 1
                cur_w = 0.0 if tok.isspace() else tok_w
            else:
                cur_w += tok_w
            while cur_w > eff_width and eff_width > 0:
                lines += 1
                cur_w -= eff_width
        total_lines += lines
    return max(1, total_lines)


def estimate_text_block_fit(
    paragraphs: List[str],
    box_cx_emu: int,
    box_cy_emu: int,
    font_pt: float,
    line_spacing: float = 1.25,
    para_space_after_pt: float = 6.0,
    is_bullet: bool = False,
    pad_lr_emu: int = 182880,  # 0.1" left + 0.1" right
    pad_tb_emu: int = 91440,   # 0.05" top + 0.05" bottom
) -> Dict[str, object]:
    """Estimate whether paragraphs fit in (box_cx_emu, box_cy_emu) at font_pt."""
    usable_w_pt = max((box_cx_emu - pad_lr_emu) / EMU_PER_PT, 24.0)
    usable_h_pt = max((box_cy_emu - pad_tb_emu) / EMU_PER_PT, 14.0)
    bullet_indent = (font_pt * 1.1) if is_bullet else 0.0

    total_lines = 0
    for p in paragraphs:
        total_lines += estimate_paragraph_lines(p, usable_w_pt, font_pt, bullet_indent)

    line_h_pt = font_pt * line_spacing
    spacing_h_pt = max(0, len(paragraphs) - 1) * para_space_after_pt
    required_h_pt = total_lines * line_h_pt + spacing_h_pt
    max_lines = max(1, int(math.floor((usable_h_pt - spacing_h_pt) / max(line_h_pt, 1.0))))
    overflow_ratio = round(required_h_pt / usable_h_pt, 3) if usable_h_pt > 0 else 999.0

    return {
        "fits": required_h_pt <= usable_h_pt,
        "font_pt": font_pt,
        "required_lines": total_lines,
        "max_lines": max_lines,
        "required_h_pt": round(required_h_pt, 2),
        "usable_h_pt": round(usable_h_pt, 2),
        "usable_w_pt": round(usable_w_pt, 2),
        "overflow_ratio": overflow_ratio,
    }


def choose_font_size_ladder(
    paragraphs: List[str],
    box_cx_emu: int,
    box_cy_emu: int,
    ladder_pt: List[float],
    line_spacing: float = 1.25,
    para_space_after_pt: float = 6.0,
    is_bullet: bool = False,
) -> Dict[str, object]:
    """Pick largest readable font size in ladder_pt that fits; never go below ladder_pt[-1]."""
    last_eval: Dict[str, object] = {}
    for pt in ladder_pt:
        ev = estimate_text_block_fit(
            paragraphs,
            box_cx_emu,
            box_cy_emu,
            pt,
            line_spacing=line_spacing,
            para_space_after_pt=para_space_after_pt,
            is_bullet=is_bullet,
        )
        last_eval = ev
        if ev["fits"]:
            ev["floor_hit"] = False
            ev["ladder_used"] = ladder_pt
            return ev
    last_eval["floor_hit"] = True
    last_eval["ladder_used"] = ladder_pt
    return last_eval


def fit_aspect_contain(
    img_w: int, img_h: int, box_x: int, box_y: int, box_cx: int, box_cy: int
) -> Dict[str, object]:
    """Compute aspect-ratio-preserving centered rectangle inside container box."""
    if img_w <= 0 or img_h <= 0 or box_cx <= 0 or box_cy <= 0:
        raise ValueError("Dimensions must be positive")
    scale_x = box_cx / float(img_w)
    scale_y = box_cy / float(img_h)
    scale = min(scale_x, scale_y)
    placed_cx = max(1, int(round(img_w * scale)))
    placed_cy = max(1, int(round(img_h * scale)))
    placed_x = box_x + (box_cx - placed_cx) // 2
    placed_y = box_y + (box_cy - placed_cy) // 2
    nat_ar = img_w / float(img_h)
    placed_ar = placed_cx / float(placed_cy)
    distortion = abs(placed_ar - nat_ar) / nat_ar
    effective_dpi_x = img_w / max(placed_cx / EMU_PER_INCH, 1e-6)
    effective_dpi_y = img_h / max(placed_cy / EMU_PER_INCH, 1e-6)
    return {
        "x": placed_x,
        "y": placed_y,
        "cx": placed_cx,
        "cy": placed_cy,
        "natural_aspect": round(nat_ar, 5),
        "placed_aspect": round(placed_ar, 5),
        "aspect_distortion_ratio": round(distortion, 6),
        "effective_dpi": round(min(effective_dpi_x, effective_dpi_y), 1),
    }


def extract_xfrm(elem: ET.Element) -> Optional[Dict[str, int]]:
    """Extract x, y, cx, cy from a shape's spPr/a:xfrm, grpSpPr/a:xfrm, or graphicFrame's p:xfrm."""
    xfrm = None
    spPr = elem.find(qn("p", "spPr"))
    if spPr is not None:
        xfrm = spPr.find(qn("a", "xfrm"))
    if xfrm is None:
        grpSpPr = elem.find(qn("p", "grpSpPr"))
        if grpSpPr is not None:
            xfrm = grpSpPr.find(qn("a", "xfrm"))
    if xfrm is None:
        xfrm = elem.find(qn("p", "xfrm"))
    if xfrm is None:
        return None
    off = xfrm.find(qn("a", "off"))
    ext = xfrm.find(qn("a", "ext"))
    if off is None or ext is None:
        return None
    try:
        return {
            "x": int(off.attrib["x"]),
            "y": int(off.attrib["y"]),
            "cx": int(ext.attrib["cx"]),
            "cy": int(ext.attrib["cy"]),
        }
    except (KeyError, ValueError):
        return None


def _map_box_through_group(box: Dict[str, int], grp_xfrm: Dict[str, int]) -> Dict[str, int]:
    """Transform child coordinates from group local space (chOff/chExt) to parent space (off/ext)."""
    ch_cx = grp_xfrm.get("ch_cx", 0)
    ch_cy = grp_xfrm.get("ch_cy", 0)
    if ch_cx <= 0 or ch_cy <= 0 or grp_xfrm.get("cx", 0) <= 0 or grp_xfrm.get("cy", 0) <= 0:
        return dict(box)
    sx = grp_xfrm["cx"] / float(ch_cx)
    sy = grp_xfrm["cy"] / float(ch_cy)
    return {
        "x": int(round(grp_xfrm["x"] + (box["x"] - grp_xfrm["ch_x"]) * sx)),
        "y": int(round(grp_xfrm["y"] + (box["y"] - grp_xfrm["ch_y"]) * sy)),
        "cx": max(0, int(round(box["cx"] * sx))),
        "cy": max(0, int(round(box["cy"] * sy))),
    }


def _extract_group_xfrm(grp_elem: ET.Element) -> Optional[Dict[str, int]]:
    grpSpPr = grp_elem.find(qn("p", "grpSpPr"))
    if grpSpPr is None:
        return None
    xfrm = grpSpPr.find(qn("a", "xfrm"))
    if xfrm is None:
        return None
    off = xfrm.find(qn("a", "off"))
    ext = xfrm.find(qn("a", "ext"))
    if off is None or ext is None:
        return None
    chOff = xfrm.find(qn("a", "chOff"))
    chExt = xfrm.find(qn("a", "chExt"))
    try:
        x = int(off.attrib["x"])
        y = int(off.attrib["y"])
        cx = int(ext.attrib["cx"])
        cy = int(ext.attrib["cy"])
        ch_x = int(chOff.attrib["x"]) if chOff is not None else x
        ch_y = int(chOff.attrib["y"]) if chOff is not None else y
        ch_cx = int(chExt.attrib["cx"]) if chExt is not None else cx
        ch_cy = int(chExt.attrib["cy"]) if chExt is not None else cy
        return {"x": x, "y": y, "cx": cx, "cy": cy, "ch_x": ch_x, "ch_y": ch_y, "ch_cx": ch_cx, "ch_cy": ch_cy}
    except (KeyError, ValueError):
        return None


def iter_spTree_shapes_with_xfrm(
    container: Optional[ET.Element],
    parent_chain: Optional[List[Dict[str, int]]] = None,
) -> List[Tuple[ET.Element, Optional[Dict[str, int]]]]:
    """Yield (elem, abs_bbox) from spTree, transforming nested p:grpSp coordinates into slide space."""
    if container is None:
        return []
    chain = parent_chain or []
    out: List[Tuple[ET.Element, Optional[Dict[str, int]]]] = []
    for child in container:
        ltag = child.tag.split("}")[-1]
        if ltag in ("sp", "pic", "graphicFrame", "cxnSp"):
            box = extract_xfrm(child)
            if box is not None and chain:
                cur = dict(box)
                for gxf in reversed(chain):
                    cur = _map_box_through_group(cur, gxf)
                box = cur
            out.append((child, box))
        elif ltag == "grpSp":
            gxf = _extract_group_xfrm(child)
            next_chain = chain + ([gxf] if gxf is not None else [])
            out.extend(iter_spTree_shapes_with_xfrm(child, next_chain))
        elif ltag == "AlternateContent":
            ch = child.find(qn("mc", "Choice"))
            fb = child.find(qn("mc", "Fallback"))
            if ch is not None and (
                ch.find(".//" + qn("c", "chart")) is not None
                or ch.find(".//" + qn("cx", "chart")) is not None
            ):
                branch = ch
            else:
                branch = fb if fb is not None else ch
            if branch is not None:
                out.extend(iter_spTree_shapes_with_xfrm(branch, chain))
    return out


def iter_spTree_shapes(container: Optional[ET.Element]) -> List[ET.Element]:
    """Yield sp, pic, graphicFrame elements from spTree, unwrapping grpSp and single-branch mc:AlternateContent."""
    return [
        el
        for el, _box in iter_spTree_shapes_with_xfrm(container)
        if el.tag.split("}")[-1] in ("sp", "pic", "graphicFrame")
    ]


def boxes_overlap_ratio(
    a: Dict[str, int],
    b: Dict[str, int],
    shrink_emu: int = 19050,
) -> Tuple[int, float]:
    """Compute interior intersection area and ratio against min(area_a, area_b), ignoring minor border touch."""
    if a.get("cx", 0) <= 0 or a.get("cy", 0) <= 0 or b.get("cx", 0) <= 0 or b.get("cy", 0) <= 0:
        return 0, 0.0
    ix0 = max(a["x"], b["x"]) + shrink_emu
    iy0 = max(a["y"], b["y"]) + shrink_emu
    ix1 = min(a["x"] + a["cx"], b["x"] + b["cx"]) - shrink_emu
    iy1 = min(a["y"] + a["cy"], b["y"] + b["cy"]) - shrink_emu
    if ix1 <= ix0 or iy1 <= iy0:
        return 0, 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    min_area = max(1, min(a["cx"] * a["cy"], b["cx"] * b["cy"]))
    return inter, round(inter / float(min_area), 4)


# ---------------------------------------------------------------------------
# Color resolution, WCAG 2.1 contrast, namespace preservation, layout helpers
# ---------------------------------------------------------------------------

def parse_hex_color(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    s = raw.strip().lstrip("#").upper()
    if re.fullmatch(r"[0-9A-F]{6}", s):
        return s
    return None


def hex_to_rgb(hex_col: str) -> Tuple[int, int, int]:
    h = hex_col.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def rgb_to_hex(r: float, g: float, b: float) -> str:
    ri = max(0, min(255, int(round(r))))
    gi = max(0, min(255, int(round(g))))
    bi = max(0, min(255, int(round(b))))
    return f"{ri:02X}{gi:02X}{bi:02X}"


def apply_color_transforms(hex_col: str, clr_elem: ET.Element) -> str:
    """Apply DrawingML lumMod, lumOff, tint, shade transforms to a 6-digit hex color."""
    r, g, b = hex_to_rgb(hex_col)
    lum_mod = None
    lum_off = None
    tint_val = None
    shade_val = None
    for child in clr_elem:
        tag = child.tag.split("}")[-1]
        v_raw = child.attrib.get("val", "")
        try:
            v = int(v_raw) / 100000.0
        except ValueError:
            continue
        if tag == "lumMod":
            lum_mod = v
        elif tag == "lumOff":
            lum_off = v
        elif tag == "tint":
            tint_val = v
        elif tag == "shade":
            shade_val = v
    if lum_mod is not None or lum_off is not None:
        h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
        if lum_mod is not None:
            l *= lum_mod
        if lum_off is not None:
            l += lum_off
        l = max(0.0, min(1.0, l))
        rf, gf, bf = colorsys.hls_to_rgb(h, l, s)
        r, g, b = int(round(rf * 255.0)), int(round(gf * 255.0)), int(round(bf * 255.0))
    if tint_val is not None:
        r = int(round(r * tint_val + 255.0 * (1.0 - tint_val)))
        g = int(round(g * tint_val + 255.0 * (1.0 - tint_val)))
        b = int(round(b * tint_val + 255.0 * (1.0 - tint_val)))
    if shade_val is not None:
        r = int(round(r * shade_val))
        g = int(round(g * shade_val))
        b = int(round(b * shade_val))
    return rgb_to_hex(r, g, b)


def resolve_ooxml_color(
    color_elem: Optional[ET.Element],
    theme_colors: Dict[str, str],
    clr_map: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """Resolve an a:srgbClr, a:sysClr, or a:schemeClr element into a '#RRGGBB' hex string."""
    if color_elem is None:
        return None
    cmap = clr_map or DEFAULT_CLR_MAP
    srgb = color_elem.find(qn("a", "srgbClr"))
    if srgb is not None:
        hx = parse_hex_color(srgb.attrib.get("val"))
        if hx:
            return "#" + apply_color_transforms(hx, srgb)
    sys_c = color_elem.find(qn("a", "sysClr"))
    if sys_c is not None:
        hx = parse_hex_color(sys_c.attrib.get("lastClr") or sys_c.attrib.get("val"))
        if hx:
            return "#" + apply_color_transforms(hx, sys_c)
    sch = color_elem.find(qn("a", "schemeClr"))
    if sch is not None:
        key = sch.attrib.get("val", "")
        mapped = cmap.get(key, key)
        raw_hx = parse_hex_color(theme_colors.get(mapped) or theme_colors.get(key))
        if raw_hx:
            return "#" + apply_color_transforms(raw_hx, sch)
    return None


def get_color_alpha(color_elem: Optional[ET.Element]) -> float:
    """Return alpha in [0, 1] for an OOXML fill element's color child (default 1.0)."""
    if color_elem is None:
        return 1.0
    for child in color_elem:
        alpha = child.find(qn("a", "alpha"))
        if alpha is not None:
            try:
                return max(0.0, min(1.0, int(alpha.attrib["val"]) / 100000.0))
            except (KeyError, ValueError):
                return 1.0
    return 1.0


def relative_luminance(hex_col: str) -> float:
    r, g, b = hex_to_rgb(hex_col)

    def _lin(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1 = relative_luminance(fg_hex)
    l2 = relative_luminance(bg_hex)
    hi, lo = max(l1, l2), min(l1, l2)
    return round((hi + 0.05) / (lo + 0.05), 3)


def is_dark_color(hex_col: str) -> bool:
    return relative_luminance(hex_col) < 0.179


def pick_readable_text_color(
    bg_hex: str,
    preferred_light: str = "#FFFFFF",
    preferred_dark: str = "#111827",
    min_ratio: float = 4.5,
) -> str:
    cr_light = contrast_ratio(preferred_light, bg_hex)
    cr_dark = contrast_ratio(preferred_dark, bg_hex)
    best = preferred_light if cr_light >= cr_dark else preferred_dark
    best_cr = max(cr_light, cr_dark)
    if best_cr < min_ratio:
        cr_w = contrast_ratio("#FFFFFF", bg_hex)
        cr_b = contrast_ratio("#000000", bg_hex)
        if max(cr_w, cr_b) > best_cr:
            return "#FFFFFF" if cr_w >= cr_b else "#000000"
    return best


def ensure_contrast_color(
    fg_hex: str,
    bg_hex: str,
    min_ratio: float = 4.5,
) -> str:
    """Return fg_hex if it meets min_ratio against bg_hex; else pick highest-contrast fallback."""
    if contrast_ratio(fg_hex, bg_hex) >= min_ratio:
        return "#" + fg_hex.lstrip("#").upper()
    return pick_readable_text_color(bg_hex, "#FFFFFF", "#111827")


def capture_xml_ns_map(raw_xml: bytes) -> Dict[str, str]:
    """Capture original prefix->URI namespace declarations from raw XML bytes."""
    ns_map: Dict[str, str] = {}
    try:
        for _ev, elem in ET.iterparse(io.BytesIO(raw_xml), events=("start-ns",)):
            prefix, uri = elem
            if prefix and uri and prefix not in ns_map:
                ns_map[prefix] = uri
    except Exception:
        pass
    return ns_map


def serialize_xml_with_ns(root: ET.Element, orig_ns_map: Optional[Dict[str, str]] = None) -> bytes:
    """Serialize XML while preserving registered prefixes and fixing mc:Ignorable declarations."""
    xml_text = ET.tostring(root, encoding="unicode")
    # Find start tag boundaries
    tag_end = xml_text.find(">")
    if tag_end < 0:
        return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + xml_text).encode("utf-8")
    # Restore any auto-generated nsN prefixes whose URIs match orig_ns_map
    if orig_ns_map:
        uri_to_prefix = {u: p for p, u in orig_ns_map.items() if p}
        for m in list(re.finditer(r'xmlns:(ns\d+)="([^"]+)"', xml_text[:tag_end + 1])):
            gen_p, uri = m.group(1), m.group(2)
            want_p = uri_to_prefix.get(uri)
            if want_p and re.fullmatch(r"[A-Za-z_][A-Za-z0-9._-]*", want_p):
                if f'xmlns:{want_p}="' not in xml_text[:tag_end + 1]:
                    xml_text = re.sub(rf"\b{re.escape(gen_p)}:", f"{want_p}:", xml_text)
                    xml_text = xml_text.replace(f'xmlns:{gen_p}="{uri}"', f'xmlns:{want_p}="{uri}"', 1)
                    tag_end = xml_text.find(">")

    # Ensure every prefix listed in mc:Ignorable is declared on the root element
    start_tag = xml_text[:tag_end + 1]
    ign_m = re.search(r'(\s(?:mc:)?Ignorable=")([^"]*)(")', start_tag)
    if ign_m:
        declared = set(re.findall(r'xmlns:([A-Za-z_][A-Za-z0-9._-]*)="', start_tag))
        kept: List[str] = []
        extra_decls: List[str] = []
        for tok in ign_m.group(2).split():
            if tok in declared:
                kept.append(tok)
            elif orig_ns_map and tok in orig_ns_map:
                uri = orig_ns_map[tok]
                if f'xmlns:{tok}="' not in start_tag:
                    extra_decls.append(f'xmlns:{tok}="{uri}"')
                    declared.add(tok)
                kept.append(tok)
            elif tok in NS:
                extra_decls.append(f'xmlns:{tok}="{NS[tok]}"')
                declared.add(tok)
                kept.append(tok)
        new_ign = f'{ign_m.group(1)}{" ".join(kept)}{ign_m.group(3)}' if kept else ""
        new_start = start_tag[: ign_m.start()] + new_ign + start_tag[ign_m.end() :]
        if extra_decls:
            ins_at = len(new_start) - (2 if new_start.endswith("/>") else 1)
            new_start = new_start[:ins_at] + " " + " ".join(extra_decls) + new_start[ins_at:]
        xml_text = new_start + xml_text[tag_end + 1 :]

    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + xml_text).encode("utf-8")


def is_full_bleed_shape(bbox: Optional[Dict[str, int]], slide_cx: int, slide_cy: int) -> bool:
    if not bbox or slide_cx <= 0 or slide_cy <= 0:
        return False
    return bbox["cx"] >= slide_cx * 0.85 and bbox["cy"] >= slide_cy * 0.85


def compute_effective_safe_box(
    slide_cx: int,
    slide_cy: int,
    title_bbox: Optional[Dict[str, int]],
    decor_shapes: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compute a decor-aware safe_content_box avoiding master/layout header bars, sidebars, logos, and footer bands."""
    left_x = int(round(slide_cx * 0.06))
    right_x = slide_cx - int(round(slide_cx * 0.06))
    top_y = int(round(slide_cy * 0.20))
    if title_bbox:
        top_y = max(top_y, title_bbox["y"] + title_bbox["cy"] + int(round(slide_cy * 0.03)))
    bottom_y = slide_cy - int(round(slide_cy * 0.10))

    avoided: List[str] = []
    footer_band: Optional[Dict[str, Any]] = None
    pad_x = int(round(slide_cx * 0.015))
    pad_y = int(round(slide_cy * 0.015))

    for ds in decor_shapes or []:
        b = ds.get("bbox")
        if not b or b.get("cx", 0) <= 0 or b.get("cy", 0) <= 0:
            continue
        if is_full_bleed_shape(b, slide_cx, slide_cy):
            continue
        if ds.get("alpha", 1.0) < 0.25:
            continue
        bx0, by0 = b["x"], b["y"]
        bx1, by1 = bx0 + b["cx"], by0 + b["cy"]
        # Ignore thin hairline rules inside canvas
        if b["cx"] < 25000 and b["cy"] < 25000:
            continue
        # Bottom band / bottom bar
        if by0 >= int(slide_cy * 0.78) and b["cx"] >= int(slide_cx * 0.35):
            new_bot = by0 - pad_y
            if new_bot < bottom_y:
                bottom_y = new_bot
                avoided.append(str(ds.get("name") or "bottom_decor"))
            if b["cx"] >= int(slide_cx * 0.60) and b["cy"] >= int(0.28 * EMU_PER_INCH):
                footer_band = ds
            continue
        # Top header bar or compact top logo
        if by1 <= int(slide_cy * 0.24):
            # Only push top_y down if it horizontally enters the content band
            if bx1 > left_x and bx0 < right_x:
                new_top = by1 + pad_y
                if new_top > top_y:
                    top_y = new_top
                    avoided.append(str(ds.get("name") or "top_decor"))
            continue
        # Left vertical sidebar
        if bx0 <= int(slide_cx * 0.03) and bx1 <= int(slide_cx * 0.28) and b["cy"] >= int(slide_cy * 0.35):
            new_left = bx1 + pad_x
            if new_left > left_x:
                left_x = new_left
                avoided.append(str(ds.get("name") or "left_sidebar"))
            continue
        # Right vertical sidebar
        if bx1 >= int(slide_cx * 0.97) and bx0 >= int(slide_cx * 0.72) and b["cy"] >= int(slide_cy * 0.35):
            new_right = bx0 - pad_x
            if new_right < right_x:
                right_x = new_right
                avoided.append(str(ds.get("name") or "right_sidebar"))
            continue

    # Enforce safe minimum area so unusual decorative motifs never collapse content box
    if right_x - left_x < int(slide_cx * 0.45):
        left_x = int(round(slide_cx * 0.06))
        right_x = slide_cx - left_x
    if bottom_y - top_y < int(slide_cy * 0.35):
        top_y = int(round(slide_cy * 0.20))
        bottom_y = max(top_y + int(round(slide_cy * 0.35)), slide_cy - int(round(slide_cy * 0.10)))

    return {
        "x": left_x,
        "y": top_y,
        "cx": right_x - left_x,
        "cy": bottom_y - top_y,
        "avoided_decor": avoided,
        "footer_band": footer_band,
    }


def detect_ooxml_lang(text: str) -> str:
    """Detect appropriate OOXML run language ('zh-CN' if CJK/full-width chars present, else 'en-US')."""
    for ch in text:
        cp = ord(ch)
        if (0x2E80 <= cp <= 0x9FFF) or (0xF900 <= cp <= 0xFAFF) or (0xFF00 <= cp <= 0xFFEF):
            return "zh-CN"
    return "en-US"


def normalize_bullet_item(item: Any) -> Dict[str, Any]:
    """Normalize a bullet string or structured dict into {text, bold_prefix, level}."""
    if isinstance(item, dict):
        return {
            "text": str(item.get("text", "")),
            "bold_prefix": str(item.get("bold_prefix", "")).strip(),
            "level": max(0, min(2, int(item.get("level", 0) or 0))),
        }
    return {"text": str(item), "bold_prefix": "", "level": 0}


import json


def normalize_text_for_hash(text: str) -> str:
    """Collapse whitespace while preserving exact digits, signs, units, punctuation, and case."""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _extract_txbody_paragraphs(tx_body: Optional[ET.Element]) -> List[str]:
    if tx_body is None:
        return []
    out: List[str] = []
    for p_el in tx_body.findall(qn("a", "p")):
        parts: List[str] = []
        for ch in p_el:
            if ch.tag == qn("a", "r"):
                t_el = ch.find(qn("a", "t"))
                if t_el is not None and t_el.text:
                    parts.append(t_el.text)
            elif ch.tag == qn("a", "br"):
                parts.append("\n")
            elif ch.tag == qn("a", "fld"):
                t_el = ch.find(qn("a", "t"))
                if t_el is not None and t_el.text:
                    parts.append(t_el.text)
        joined = normalize_text_for_hash("".join(parts))
        if joined:
            out.append(joined)
    return out


def extract_slide_canonical_content(
    slide_xml: bytes,
    notes_xml: Optional[bytes],
    slide_part: str,
    rels_by_id: Dict[str, Dict[str, str]],
    read_part_fn: Any,
) -> Dict[str, Any]:
    """Compute canonical content & media/chart SHA-256 bindings directly from slide/notes XML bytes."""
    sroot = ET.fromstring(slide_xml)
    visible_texts: List[str] = []
    tables: List[List[List[str]]] = []
    images: List[Dict[str, str]] = []
    charts: List[Dict[str, str]] = []

    c_sld = sroot.find(qn("p", "cSld"))
    sp_tree = c_sld.find(qn("p", "spTree")) if c_sld is not None else None
    if sp_tree is not None:
        for elem, _bbox in iter_spTree_shapes_with_xfrm(sp_tree):
            ltag = elem.tag.split("}")[-1]
            if ltag == "sp":
                visible_texts.extend(_extract_txbody_paragraphs(elem.find(qn("p", "txBody"))))
            elif ltag == "pic":
                bf = elem.find(qn("p", "blipFill"))
                blip = bf.find(qn("a", "blip")) if bf is not None else None
                erid = blip.attrib.get(qn("r", "embed"), "") if blip is not None else ""
                irel = rels_by_id.get(erid)
                if irel and irel.get("target_mode") != "External":
                    mpart = resolve_target(slide_part, irel["target"])
                    mbytes = read_part_fn(mpart)
                    images.append(
                        {
                            "media_part": mpart,
                            "sha256": sha256_bytes(mbytes) if mbytes is not None else "MISSING",
                        }
                    )
            elif ltag == "graphicFrame":
                tbl = elem.find(".//" + qn("a", "tbl"))
                if tbl is not None:
                    rows: List[List[str]] = []
                    for tr in tbl.findall(qn("a", "tr")):
                        row_vals: List[str] = []
                        for tc in tr.findall(qn("a", "tc")):
                            cell_txt = normalize_text_for_hash(" ".join(_extract_txbody_paragraphs(tc.find(qn("a", "txBody")))))
                            row_vals.append(cell_txt)
                        rows.append(row_vals)
                    tables.append(rows)
                ch = elem.find(".//" + qn("c", "chart"))
                if ch is None:
                    ch = elem.find(".//" + qn("cx", "chart"))
                if ch is not None:
                    crid = ch.attrib.get(qn("r", "id"), "")
                    crel = rels_by_id.get(crid)
                    if crel and crel.get("target_mode") != "External":
                        cpart = resolve_target(slide_part, crel["target"])
                        cbytes = read_part_fn(cpart)
                        charts.append(
                            {
                                "chart_part": cpart,
                                "sha256": sha256_bytes(cbytes) if cbytes is not None else "MISSING",
                            }
                        )

    notes_texts: List[str] = []
    notes_xml_sha: Optional[str] = None
    if notes_xml is not None:
        notes_xml_sha = sha256_bytes(notes_xml)
        nroot = ET.fromstring(notes_xml)
        for sp in nroot.iter(qn("p", "sp")):
            nv = sp.find(qn("p", "nvSpPr"))
            nv_pr = nv.find(qn("p", "nvPr")) if nv is not None else None
            ph = nv_pr.find(qn("p", "ph")) if nv_pr is not None else None
            if ph is not None and ph.attrib.get("type") == "body":
                notes_texts.extend(_extract_txbody_paragraphs(sp.find(qn("p", "txBody"))))

    def _jsha(obj: Any) -> str:
        return sha256_bytes(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8"))

    slide_xml_sha = sha256_bytes(slide_xml)
    visible_text_sha = _jsha(visible_texts)
    table_text_sha = _jsha(tables)
    notes_text_sha = _jsha(notes_texts)
    images_sorted = sorted(images, key=lambda x: (x["media_part"], x["sha256"]))
    charts_sorted = sorted(charts, key=lambda x: (x["chart_part"], x["sha256"]))
    combined_payload = {
        "slide_xml_sha256": slide_xml_sha,
        "notes_xml_sha256": notes_xml_sha,
        "visible_text_sha256": visible_text_sha,
        "table_text_sha256": table_text_sha,
        "notes_text_sha256": notes_text_sha,
        "images": images_sorted,
        "charts": charts_sorted,
    }
    return {
        "binding": {
            **combined_payload,
            "content_sha256": _jsha(combined_payload),
        },
        "visible_texts": visible_texts,
        "tables": tables,
        "notes_texts": notes_texts,
        "images": images_sorted,
        "charts": charts_sorted,
    }


def normalize_source_evidence_list(items: Any) -> List[Dict[str, str]]:
    """Normalize source_evidence entries into canonical [{locator, fact}] dicts for exact comparison."""
    out: List[Dict[str, str]] = []
    if not isinstance(items, list):
        return out
    for it in items:
        if isinstance(it, dict):
            loc = normalize_text_for_hash(it.get("locator", it.get("section", "")))
            fact = normalize_text_for_hash(it.get("fact", it.get("quote", "")))
            out.append({"locator": loc, "fact": fact})
        else:
            out.append({"locator": normalize_text_for_hash(str(it)), "fact": ""})
    return out


def compute_evidence_binding_sha256(ev_payload: Dict[str, Any]) -> str:
    """Compute immutable SHA-256 over evidence_map metadata and per-slide evidence/binding records."""
    core = {
        "case_id": ev_payload.get("case_id"),
        "deck_title": ev_payload.get("deck_title"),
        "source_documents": ev_payload.get("source_documents"),
        "slide_count": ev_payload.get("slide_count"),
        "pptx_sha256": ev_payload.get("pptx_sha256"),
        "spec_sha256": ev_payload.get("spec_sha256"),
        "template_sha256": ev_payload.get("template_sha256"),
        "slides": ev_payload.get("slides"),
    }
    return sha256_bytes(json.dumps(core, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def bullet_plain_text(item: Any) -> str:
    norm = normalize_bullet_item(item)
    if norm["bold_prefix"]:
        return f"{norm['bold_prefix']} {norm['text']}".strip()
    return norm["text"]
