#!/usr/bin/env python3
"""Shared OOXML constants, namespace helpers, image header inspection, and text metrics.

Pure Python 3.9+ standard library only (zero third-party pip dependencies).
"""

from __future__ import annotations

import hashlib
import math
import os
import posixpath
import re
import struct
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

EMU_PER_INCH = 914400
EMU_PER_PT = 12700

NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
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
    "package": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/package",
    "oleObject": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject",
    "officeDocument": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
}

CONTENT_TYPES = {
    "presentation": "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
    "slide": "application/vnd.openxmlformats-officedocument.presentationml.slide+xml",
    "slideLayout": "application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml",
    "slideMaster": "application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml",
    "notesSlide": "application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml",
    "notesMaster": "application/vnd.openxmlformats-officedocument.presentationml.notesMaster+xml",
    "theme": "application/vnd.openxmlformats-officedocument.theme+xml",
    "chart": "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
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
}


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

        # Verify zlib stream decompression completeness and expected decoded scanline byte count
        try:
            decomp = zlib.decompressobj()
            raw = decomp.decompress(b"".join(idat_chunks)) + decomp.flush()
            if not decomp.eof:
                return {"valid": False, "format": "png", "width": width, "height": height, "error": "truncated_png_zlib_stream", "bytes": n}
        except zlib.error as exc:
            return {"valid": False, "format": "png", "width": width, "height": height, "error": f"png_zlib_decode_error:{exc}", "bytes": n}

        channels = channels_by_color[color_type]  # type: ignore[index]
        if interlace == 0:
            row_bytes = (width * channels * bit_depth + 7) // 8  # type: ignore[operator]
            expected_len = height * (1 + row_bytes)  # type: ignore[operator]
            if len(raw) != expected_len:
                return {"valid": False, "format": "png", "width": width, "height": height, "error": f"png_decoded_length_mismatch:{len(raw)}!={expected_len}", "bytes": n}
            # Validate scanline filter type bytes (must be 0..4)
            stride = 1 + row_bytes
            for r_i in range(height):  # type: ignore[arg-type]
                if raw[r_i * stride] > 4:
                    return {"valid": False, "format": "png", "width": width, "height": height, "error": "invalid_png_filter_type", "bytes": n}
        else:
            adam7 = [(0, 8, 0, 8), (4, 8, 0, 8), (0, 4, 4, 8), (2, 4, 0, 4), (0, 2, 2, 4), (1, 2, 0, 2), (0, 1, 1, 2)]
            expected_len = 0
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
                    expected_len += ph * stride
            if len(raw) != expected_len:
                return {"valid": False, "format": "png", "width": width, "height": height, "error": f"png_decoded_length_mismatch:{len(raw)}!={expected_len}", "bytes": n}

        return {"valid": True, "format": "png", "width": width, "height": height, "error": None, "bytes": n}

    # JPEG
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 4 <= n:
            if data[i] != 0xFF:
                return {"valid": False, "format": "jpeg", "width": None, "height": None, "error": "corrupted_jpeg_marker", "bytes": n}
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9):
                continue
            if marker == 0xDA:  # SOS
                break
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                return {"valid": False, "format": "jpeg", "width": None, "height": None, "error": "truncated_jpeg_segment", "bytes": n}
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    if w > 0 and h > 0:
                        return {"valid": True, "format": "jpeg", "width": w, "height": h, "error": None, "bytes": n}
            i += seg_len
        return {"valid": False, "format": "jpeg", "width": None, "height": None, "error": "jpeg_sof_not_found", "bytes": n}

    # GIF
    if data[:6] in (b"GIF87a", b"GIF89a"):
        if n < 10:
            return {"valid": False, "format": "gif", "width": None, "height": None, "error": "truncated_gif", "bytes": n}
        w, h = struct.unpack("<HH", data[6:10])
        if w <= 0 or h <= 0:
            return {"valid": False, "format": "gif", "width": w, "height": h, "error": "invalid_gif_dimensions", "bytes": n}
        return {"valid": True, "format": "gif", "width": w, "height": h, "error": None, "bytes": n}

    # BMP
    if data[:2] == b"BM":
        if n < 26:
            return {"valid": False, "format": "bmp", "width": None, "height": None, "error": "truncated_bmp", "bytes": n}
        w, h = struct.unpack("<ii", data[18:26])
        h = abs(h)
        if w <= 0 or h <= 0:
            return {"valid": False, "format": "bmp", "width": w, "height": h, "error": "invalid_bmp_dimensions", "bytes": n}
        return {"valid": True, "format": "bmp", "width": w, "height": h, "error": None, "bytes": n}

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


def iter_spTree_shapes(container: Optional[ET.Element]) -> List[ET.Element]:
    """Yield sp, pic, graphicFrame elements from spTree, unwrapping grpSp and single-branch mc:AlternateContent."""
    if container is None:
        return []
    out: List[ET.Element] = []
    for child in container:
        ltag = child.tag.split("}")[-1]
        if ltag in ("sp", "pic", "graphicFrame"):
            out.append(child)
        elif ltag == "grpSp":
            out.extend(iter_spTree_shapes(child))
        elif ltag == "AlternateContent":
            ch = child.find(qn("mc", "Choice"))
            fb = child.find(qn("mc", "Fallback"))
            if ch is not None and ch.find(".//" + qn("c", "chart")) is not None:
                branch = ch
            else:
                branch = fb if fb is not None else ch
            if branch is not None:
                out.extend(iter_spTree_shapes(branch))
    return out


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
