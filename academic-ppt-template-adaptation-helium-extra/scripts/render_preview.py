#!/usr/bin/env python3
"""Render PPTX to real PDF and per-slide PNG previews using installed renderers.

Never fabricates PDF or PNG files: if LibreOffice / pdftoppm are unavailable,
records the exact gap honestly (and optionally runs macOS QuickLook thumbnail
preview clearly labeled as thumbnail-only).

Also discovers OS system font directories for LibreOffice via a temporary
Fontconfig configuration (without modifying system configs or bundling fonts)
and audits exported PDFs for missing or blank CJK glyphs so silent font-fallback
blanking is explicitly degraded rather than reported as "ok".
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from xml.sax.saxutils import escape as xml_escape

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ooxml_common import inspect_image_bytes

_DEFAULT_CJK_PROBE_CPS: List[int] = [0x4E00, 0x4E2D, 0x6587, 0x7684, 0x56FE, 0x8868]
_FONT_EXTS = {".ttf", ".otf", ".ttc"}


def _is_cjk_ideograph(ch: str) -> bool:
    cp = ord(ch)
    return (0x3400 <= cp <= 0x4DBF) or (0x4E00 <= cp <= 0x9FFF) or (0xF900 <= cp <= 0xFAFF)


def _find_soffice() -> Optional[str]:
    for cand in ("soffice", "libreoffice"):
        p = shutil.which(cand)
        if p:
            return p
    if sys.platform == "darwin":
        mac_app = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
        if mac_app.is_file() and os.access(mac_app, os.X_OK):
            return str(mac_app)
    return None


def _run_cmd(cmd: List[str], timeout: int = 120, env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return {
            "cmd": cmd,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except Exception as exc:
        return {
            "cmd": cmd,
            "returncode": -1,
            "stdout": "",
            "stderr": str(exc),
        }


def _extract_pptx_cjk_chars(pptx_path: Path) -> Dict[str, Any]:
    """Extract unique CJK ideographs from visible slide shapes and embedded chart labels/values."""
    ideographs: List[str] = []
    try:
        with zipfile.ZipFile(pptx_path, "r") as zf:
            names = sorted(zf.namelist())
            for name in names:
                if re.fullmatch(r"ppt/slides/slide\d+\.xml", name):
                    try:
                        root = ET.fromstring(zf.read(name))
                    except Exception:
                        continue
                    if root.attrib.get("show") == "0":
                        continue
                    for el in root.iter():
                        if el.tag.endswith("}t") and el.text:
                            ideographs.extend(c for c in el.text if _is_cjk_ideograph(c))
                elif re.fullmatch(r"ppt/charts/chart\d+\.xml", name):
                    try:
                        root = ET.fromstring(zf.read(name))
                    except Exception:
                        continue
                    for el in root.iter():
                        if (el.tag.endswith("}t") or el.tag.endswith("}v")) and el.text:
                            ideographs.extend(c for c in el.text if _is_cjk_ideograph(c))
    except Exception:
        return {
            "has_cjk": False,
            "unique_cjk_ideographs": [],
            "unique_cjk_count": 0,
            "total_cjk_occurrences": 0,
        }

    unique = sorted(set(ideographs))
    return {
        "has_cjk": bool(unique),
        "unique_cjk_ideographs": unique,
        "unique_cjk_count": len(unique),
        "total_cjk_occurrences": len(ideographs),
    }


def _discover_system_font_dirs(
    extra_dirs: Optional[List[Path]] = None,
    disable_system_fonts: bool = False,
) -> List[Path]:
    """Return existing, readable OS font directories in priority order."""
    candidates: List[Path] = []
    if not disable_system_fonts:
        if sys.platform == "darwin":
            candidates.extend(
                [
                    Path("/System/Library/Fonts"),
                    Path("/System/Library/Fonts/Supplemental"),
                    Path("/Library/Fonts"),
                    Path.home() / "Library" / "Fonts",
                ]
            )
            sys_lib = Path("/System/Library")
            if sys_lib.is_dir():
                for asset_dir in sorted(sys_lib.glob("Assets*/com_apple_MobileAsset_Font*")):
                    if asset_dir.is_dir():
                        candidates.append(asset_dir)
        elif sys.platform.startswith("linux"):
            candidates.extend(
                [
                    Path("/usr/share/fonts"),
                    Path("/usr/local/share/fonts"),
                    Path.home() / ".local" / "share" / "fonts",
                    Path.home() / ".fonts",
                ]
            )
        elif os.name == "nt" or sys.platform.startswith("win"):
            windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
            candidates.extend(
                [
                    windir / "Fonts",
                    Path.home() / "AppData" / "Local" / "Microsoft" / "Windows" / "Fonts",
                ]
            )

        env_dirs = os.environ.get("ACADEMIC_PPT_FONT_DIRS", "")
        if env_dirs:
            for item in env_dirs.split(os.pathsep):
                if item.strip():
                    candidates.append(Path(item.strip()))

    if extra_dirs:
        candidates.extend(extra_dirs)

    out: List[Path] = []
    seen: Set[str] = set()
    for d in candidates:
        try:
            if not d.is_dir() or not os.access(d, os.R_OK):
                continue
            key = str(d.resolve())
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _cmap_fmt4_lookup(data: bytes, cp: int) -> int:
    if cp > 0xFFFF or len(data) < 16:
        return 0
    seg_count_x2 = struct.unpack(">H", data[6:8])[0]
    seg_count = seg_count_x2 // 2
    end_codes_off = 14
    start_codes_off = end_codes_off + seg_count_x2 + 2
    id_delta_off = start_codes_off + seg_count_x2
    id_range_off = id_delta_off + seg_count_x2
    if id_range_off + seg_count_x2 > len(data):
        return 0
    for i in range(seg_count):
        end_c = struct.unpack(">H", data[end_codes_off + 2 * i : end_codes_off + 2 * i + 2])[0]
        start_c = struct.unpack(">H", data[start_codes_off + 2 * i : start_codes_off + 2 * i + 2])[0]
        if start_c <= cp <= end_c:
            id_delta = struct.unpack(">h", data[id_delta_off + 2 * i : id_delta_off + 2 * i + 2])[0]
            ro_pos = id_range_off + 2 * i
            ro = struct.unpack(">H", data[ro_pos : ro_pos + 2])[0]
            if ro == 0:
                return (cp + id_delta) & 0xFFFF
            glyph_pos = ro_pos + ro + 2 * (cp - start_c)
            if glyph_pos + 2 > len(data):
                return 0
            gid = struct.unpack(">H", data[glyph_pos : glyph_pos + 2])[0]
            if gid == 0:
                return 0
            return (gid + id_delta) & 0xFFFF
    return 0


def _cmap_fmt12_lookup(data: bytes, cp: int) -> int:
    if len(data) < 16:
        return 0
    num_groups = struct.unpack(">I", data[12:16])[0]
    if 16 + num_groups * 12 > len(data):
        num_groups = (len(data) - 16) // 12
    lo, hi = 0, num_groups - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        off = 16 + mid * 12
        start_c, end_c, start_gid = struct.unpack(">III", data[off : off + 12])
        if cp < start_c:
            hi = mid - 1
        elif cp > end_c:
            lo = mid + 1
        else:
            return start_gid + (cp - start_c)
    return 0


def _sfnt_face_has_cjk(f: Any, face_offset: int, probe_cps: List[int]) -> bool:
    """Check whether a single SFNT face maps CJK probe codepoints in its cmap."""
    f.seek(face_offset)
    hdr = f.read(12)
    if len(hdr) < 12:
        return False
    sfnt_ver = hdr[:4]
    if sfnt_ver not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
        return False
    num_tables = struct.unpack(">H", hdr[4:6])[0]
    if num_tables <= 0 or num_tables > 256:
        return False
    dir_bytes = f.read(num_tables * 16)
    if len(dir_bytes) < num_tables * 16:
        return False

    cmap_off = None
    cmap_len = 0
    for i in range(num_tables):
        rec = dir_bytes[i * 16 : (i + 1) * 16]
        if rec[:4] == b"cmap":
            cmap_off, cmap_len = struct.unpack(">II", rec[8:16])
            break
    if cmap_off is None or cmap_len < 4 or cmap_len > 8 * 1024 * 1024:
        return False

    f.seek(cmap_off)
    cmap_data = f.read(cmap_len)
    if len(cmap_data) < 4:
        return False
    num_sub = struct.unpack(">H", cmap_data[2:4])[0]
    if 4 + num_sub * 8 > len(cmap_data):
        return False

    subtables: List[Tuple[int, int, int]] = []
    for i in range(num_sub):
        p_id, e_id, sub_off = struct.unpack(">HHI", cmap_data[4 + i * 8 : 12 + i * 8])
        if (p_id == 3 and e_id in (1, 10)) or p_id == 0:
            if 0 <= sub_off + 4 <= len(cmap_data):
                subtables.append((p_id, e_id, sub_off))

    threshold = 1 if len(probe_cps) <= 1 else max(1, (len(probe_cps) + 1) // 2)
    for _, _, sub_off in subtables:
        fmt = struct.unpack(">H", cmap_data[sub_off : sub_off + 2])[0]
        sub_slice = cmap_data[sub_off:]
        hits = 0
        if fmt == 4:
            for cp in probe_cps:
                if _cmap_fmt4_lookup(sub_slice, cp) != 0:
                    hits += 1
        elif fmt == 12:
            for cp in probe_cps:
                if _cmap_fmt12_lookup(sub_slice, cp) != 0:
                    hits += 1
        if hits >= threshold:
            return True
    return False


def _font_file_has_cjk(path: Path, probe_cps: List[int]) -> bool:
    try:
        with path.open("rb") as f:
            magic = f.read(4)
            if magic == b"ttcf":
                rest = f.read(8)
                if len(rest) < 8:
                    return False
                num_fonts = struct.unpack(">I", rest[4:8])[0]
                if num_fonts <= 0 or num_fonts > 64:
                    return False
                offs_raw = f.read(num_fonts * 4)
                if len(offs_raw) < num_fonts * 4:
                    return False
                offsets = struct.unpack(f">{num_fonts}I", offs_raw)
                for off in offsets:
                    if _sfnt_face_has_cjk(f, off, probe_cps):
                        return True
                return False
            return _sfnt_face_has_cjk(f, 0, probe_cps)
    except (OSError, struct.error, ValueError):
        return False


def _scan_cjk_fonts_in_dirs(dirs: List[Path], probe_cps: List[int], max_depth: int = 4) -> Dict[str, Any]:
    """Scan font directories (bounded depth) for TTF/OTF/TTC files covering CJK probe codepoints."""
    cjk_files: List[str] = []
    seen_files: Set[str] = set()
    eff_probes = probe_cps[:16] if probe_cps else _DEFAULT_CJK_PROBE_CPS

    for root in dirs:
        try:
            root_depth = len(root.parts)
            for cur, dirnames, filenames in os.walk(root):
                cur_p = Path(cur)
                if len(cur_p.parts) - root_depth >= max_depth:
                    dirnames[:] = []
                for fname in sorted(filenames):
                    fp = cur_p / fname
                    if fp.suffix.lower() not in _FONT_EXTS:
                        continue
                    try:
                        rkey = str(fp.resolve())
                    except OSError:
                        rkey = str(fp)
                    if rkey in seen_files:
                        continue
                    seen_files.add(rkey)
                    if _font_file_has_cjk(fp, eff_probes):
                        cjk_files.append(fp.name)
        except OSError:
            continue

    return {
        "cjk_font_count": len(cjk_files),
        "sample_files": cjk_files[:10],
    }


def _parse_fontconfig_dirs(fc_path: Path) -> List[Path]:
    dirs: List[Path] = []
    try:
        root = ET.fromstring(fc_path.read_text(encoding="utf-8", errors="ignore"))
        for el in root.iter("dir"):
            if el.text and el.text.strip():
                p = Path(os.path.expanduser(el.text.strip()))
                if p.is_dir():
                    dirs.append(p)
    except Exception:
        pass
    return dirs


def _write_temp_fonts_conf(fc_path: Path, font_dirs: List[Path], cache_dir: Path) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        '<?xml version="1.0"?>',
        '<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">',
        "<fontconfig>",
    ]
    for d in font_dirs:
        lines.append(f"  <dir>{xml_escape(str(d))}</dir>")
    etc_conf_d = Path("/etc/fonts/conf.d")
    if etc_conf_d.is_dir() and font_dirs:
        lines.append(f'  <include ignore_missing="yes">{xml_escape(str(etc_conf_d))}</include>')
    lines.append(f"  <cachedir>{xml_escape(str(cache_dir))}</cachedir>")
    lines.append("</fontconfig>")
    fc_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _prepare_fontconfig_env(
    prof_dir: Path,
    probe_cps: List[int],
    font_dirs: Optional[List[Path]] = None,
    disable_system_fonts: bool = False,
) -> Tuple[Dict[str, str], Dict[str, Any]]:
    """Build subprocess environment with deterministic Fontconfig discovery and pre-flight audit."""
    env = os.environ.copy()
    fc_cache = prof_dir / "fc_cache"
    fc_path = prof_dir / "fonts.conf"

    if disable_system_fonts or font_dirs is not None:
        if disable_system_fonts and not font_dirs:
            empty_dir = prof_dir / "empty_fonts"
            empty_dir.mkdir(parents=True, exist_ok=True)
            eff_dirs = [empty_dir]
            mode = "explicit_disabled"
            scan_dirs: List[Path] = []
        else:
            eff_dirs = _discover_system_font_dirs(extra_dirs=font_dirs, disable_system_fonts=disable_system_fonts)
            if not eff_dirs:
                empty_dir = prof_dir / "empty_fonts"
                empty_dir.mkdir(parents=True, exist_ok=True)
                eff_dirs = [empty_dir]
                scan_dirs = []
            else:
                scan_dirs = eff_dirs
            mode = "explicit_disabled" if disable_system_fonts else "explicit_dirs"
        _write_temp_fonts_conf(fc_path, eff_dirs, fc_cache)
        env["FONTCONFIG_FILE"] = str(fc_path)
    elif os.environ.get("FONTCONFIG_FILE"):
        mode = "caller_env_fontconfig"
        caller_fc = Path(os.environ["FONTCONFIG_FILE"])
        scan_dirs = _parse_fontconfig_dirs(caller_fc) if caller_fc.is_file() else []
    else:
        mode = "auto_system_fontconfig"
        scan_dirs = _discover_system_font_dirs()
        if scan_dirs:
            _write_temp_fonts_conf(fc_path, scan_dirs, fc_cache)
            env["FONTCONFIG_FILE"] = str(fc_path)

    scan = _scan_cjk_fonts_in_dirs(scan_dirs, probe_cps)
    fc_meta = {
        "mode": mode,
        "configured_font_dirs_count": len(scan_dirs),
        "discovered_cjk_font_count": scan["cjk_font_count"],
        "discovered_cjk_fonts_sample": scan["sample_files"],
    }
    return env, fc_meta


def _clean_subset_font_name(name: str) -> str:
    return re.sub(r"^[A-Z]{6}\+", "", name)


def _decode_utf16be_hex(hex_str: str) -> str:
    clean = re.sub(r"\s+", "", hex_str)
    if not clean or len(clean) % 2 != 0:
        return ""
    try:
        raw = bytes.fromhex(clean)
        if len(raw) >= 2 and len(raw) % 2 == 0:
            return raw.decode("utf-16-be", errors="ignore")
        if len(raw) == 1:
            return chr(raw[0])
    except Exception:
        return ""
    return ""


def _parse_tounicode_cmap(stream_text: str) -> List[Tuple[int, str]]:
    """Parse beginbfchar and beginbfrange mappings into (glyph_code, unicode_str) pairs."""
    mappings: List[Tuple[int, str]] = []

    for blk in re.findall(r"beginbfchar\b(.*?)\bendbfchar", stream_text, re.S):
        for src_hex, dst_hex in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk):
            txt = _decode_utf16be_hex(dst_hex)
            if txt:
                mappings.append((int(src_hex, 16), txt))

    for blk in re.findall(r"beginbfrange\b(.*?)\bendbfrange", stream_text, re.S):
        for m in re.finditer(
            r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(?:<([0-9A-Fa-f]+)>|\[([^\]]+)\])",
            blk,
            re.S,
        ):
            start_code = int(m.group(1), 16)
            end_code = int(m.group(2), 16)
            if end_code < start_code or (end_code - start_code) > 4096:
                continue
            if m.group(3) is not None:
                base_txt = _decode_utf16be_hex(m.group(3))
                if len(base_txt) == 1:
                    base_cp = ord(base_txt)
                    for offset in range(end_code - start_code + 1):
                        mappings.append((start_code + offset, chr(base_cp + offset)))
            elif m.group(4) is not None:
                dst_hexes = re.findall(r"<([0-9A-Fa-f]+)>", m.group(4))
                for offset, dhex in enumerate(dst_hexes[: end_code - start_code + 1]):
                    txt = _decode_utf16be_hex(dhex)
                    if txt:
                        mappings.append((start_code + offset, txt))
    return mappings


def _decompress_pdf_stream(obj_body: bytes) -> Optional[bytes]:
    m = re.search(rb"stream(?:\r?\n|\r)(.*?)(?:\r?\n|\r)?endstream", obj_body, re.S)
    if not m:
        return None
    raw = m.group(1)
    head = obj_body.split(b"stream", 1)[0]
    if b"/FlateDecode" in head:
        try:
            return zlib.decompress(raw)
        except Exception:
            return None
    try:
        return zlib.decompress(raw)
    except Exception:
        return raw


def _expand_pdf_objstms(objs: Dict[int, bytes]) -> None:
    """Decompress PDF 1.5+ /ObjStm object streams and insert embedded indirect objects into objs."""
    for _oid, body in list(objs.items()):
        head = body.split(b"stream", 1)[0]
        if b"/ObjStm" not in head:
            continue
        n_m = re.search(rb"/N\s+(\d+)", head)
        f_m = re.search(rb"/First\s+(\d+)", head)
        if not n_m or not f_m:
            continue
        stream_data = _decompress_pdf_stream(body)
        if not stream_data:
            continue
        n_objs = int(n_m.group(1))
        first_off = int(f_m.group(1))
        if first_off > len(stream_data):
            continue
        header_tokens = stream_data[:first_off].decode("latin1", errors="ignore").split()
        if len(header_tokens) < 2 * n_objs:
            continue
        pairs: List[Tuple[int, int]] = []
        for i in range(n_objs):
            try:
                pairs.append((int(header_tokens[2 * i]), first_off + int(header_tokens[2 * i + 1])))
            except ValueError:
                pairs = []
                break
        for i, (emb_id, start_pos) in enumerate(pairs):
            end_pos = pairs[i + 1][1] if i + 1 < len(pairs) else len(stream_data)
            if emb_id not in objs and 0 <= start_pos < end_pos <= len(stream_data):
                objs[emb_id] = stream_data[start_pos:end_pos]


def _check_ttf_glyph_outlines(ttf_bytes: bytes, cjk_gids: List[Tuple[int, str]]) -> Tuple[int, int]:
    """Return (empty_glyph_count, notdef_clone_count) for mapped CJK glyph IDs in TrueType FontFile2."""
    if len(ttf_bytes) < 12 or not cjk_gids:
        return 0, 0
    try:
        num_tables = struct.unpack(">H", ttf_bytes[4:6])[0]
        if num_tables <= 0 or 12 + num_tables * 16 > len(ttf_bytes):
            return 0, 0
        tables: Dict[bytes, Tuple[int, int]] = {}
        for i in range(num_tables):
            off = 12 + i * 16
            tag = ttf_bytes[off : off + 4]
            toff, tlen = struct.unpack(">II", ttf_bytes[off + 8 : off + 16])
            if toff + tlen <= len(ttf_bytes):
                tables[tag] = (toff, tlen)
        if b"head" not in tables or b"loca" not in tables or b"glyf" not in tables:
            return 0, 0

        head_off, head_len = tables[b"head"]
        if head_len < 54:
            return 0, 0
        loca_fmt = struct.unpack(">h", ttf_bytes[head_off + 50 : head_off + 52])[0]
        loca_off, loca_len = tables[b"loca"]
        glyf_off, glyf_len = tables[b"glyf"]

        if b"maxp" in tables and tables[b"maxp"][1] >= 6:
            num_glyphs = struct.unpack(">H", ttf_bytes[tables[b"maxp"][0] + 4 : tables[b"maxp"][0] + 6])[0]
        else:
            num_glyphs = (loca_len // 2 - 1) if loca_fmt == 0 else (loca_len // 4 - 1)

        def _glyph_slice(gid: int) -> Optional[bytes]:
            if gid < 0 or gid >= num_glyphs:
                return None
            if loca_fmt == 0:
                pos = loca_off + gid * 2
                if pos + 4 > loca_off + loca_len:
                    return None
                g0, g1 = struct.unpack(">HH", ttf_bytes[pos : pos + 4])
                g0 *= 2
                g1 *= 2
            elif loca_fmt == 1:
                pos = loca_off + gid * 4
                if pos + 8 > loca_off + loca_len:
                    return None
                g0, g1 = struct.unpack(">II", ttf_bytes[pos : pos + 8])
            else:
                return None
            if g1 <= g0:
                return b""
            if g1 > glyf_len or glyf_off + g1 > len(ttf_bytes):
                return None
            return ttf_bytes[glyf_off + g0 : glyf_off + g1]

        notdef_bytes = _glyph_slice(0)
        empty_cnt = 0
        notdef_clone_cnt = 0
        for gid, _ch in cjk_gids:
            gbytes = _glyph_slice(gid)
            if gbytes is None or len(gbytes) == 0:
                empty_cnt += 1
            elif gid != 0 and notdef_bytes and len(notdef_bytes) > 0 and gbytes == notdef_bytes:
                notdef_clone_cnt += 1
        return empty_cnt, notdef_clone_cnt
    except (struct.error, ValueError):
        return 0, 0


def _audit_pdf_fonts_and_cjk(pdf_path: Path, expected_cjk_ideographs: List[str]) -> Dict[str, Any]:
    """Audit embedded PDF fonts, ToUnicode CJK coverage, and TrueType glyph outlines."""
    data = pdf_path.read_bytes()
    objs: Dict[int, bytes] = {}
    for m in re.finditer(rb"(\d+)\s+0\s+obj\b(.*?)endobj", data, re.S):
        objs[int(m.group(1))] = m.group(2)
    _expand_pdf_objstms(objs)

    raw_basefonts = [m.decode("latin1", errors="ignore") for m in re.findall(rb"/BaseFont\s*/([^\s/<>\[\]()]+)", data)]
    for body in objs.values():
        raw_basefonts.extend(
            m.decode("latin1", errors="ignore") for m in re.findall(rb"/BaseFont\s*/([^\s/<>\[\]()]+)", body)
        )
    clean_basefonts = sorted({_clean_subset_font_name(b) for b in raw_basefonts if b})

    mapped_cjk_chars: Set[str] = set()
    cjk_fonts_used: Set[str] = set()
    empty_cjk_glyph_count = 0
    notdef_clone_cjk_glyph_count = 0

    for _oid, body in sorted(objs.items()):
        head = body.split(b"stream", 1)[0]
        if b"/ToUnicode" not in head:
            continue
        bf_m = re.search(rb"/BaseFont\s*/([^\s/<>\[\]()]+)", head)
        tu_m = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", head)
        if not tu_m:
            continue
        tu_oid = int(tu_m.group(1))
        tu_body = objs.get(tu_oid)
        if not tu_body:
            continue
        tu_raw = _decompress_pdf_stream(tu_body)
        if not tu_raw:
            continue
        pairs = _parse_tounicode_cmap(tu_raw.decode("latin1", errors="ignore"))
        cjk_gids: List[Tuple[int, str]] = []
        for gid, txt in pairs:
            for ch in txt:
                if _is_cjk_ideograph(ch):
                    mapped_cjk_chars.add(ch)
                    cjk_gids.append((gid, ch))
                    if bf_m:
                        cjk_fonts_used.add(_clean_subset_font_name(bf_m.group(1).decode("latin1", errors="ignore")))

        if cjk_gids:
            fd_m = re.search(rb"/FontDescriptor\s+(\d+)\s+0\s+R", head)
            if fd_m:
                fd_body = objs.get(int(fd_m.group(1)), b"")
                ff2_m = re.search(rb"/FontFile2\s+(\d+)\s+0\s+R", fd_body)
                if ff2_m:
                    ff2_body = objs.get(int(ff2_m.group(1)), b"")
                    ttf_raw = _decompress_pdf_stream(ff2_body)
                    if ttf_raw:
                        emp, ndc = _check_ttf_glyph_outlines(ttf_raw, cjk_gids)
                        empty_cjk_glyph_count += emp
                        notdef_clone_cjk_glyph_count += ndc

    expected_set = set(expected_cjk_ideographs)
    missing = sorted(expected_set - mapped_cjk_chars)
    invalid_cjk_glyph_count = empty_cjk_glyph_count + notdef_clone_cjk_glyph_count

    if not expected_set:
        status = "not_applicable"
        coverage_ratio = 1.0
    else:
        coverage_ratio = round((len(expected_set) - len(missing)) / float(len(expected_set)), 4)
        status = "ok" if (len(missing) == 0 and invalid_cjk_glyph_count == 0) else "missing_cjk_glyphs"

    return {
        "pdf_embedded_fonts": clean_basefonts,
        "cjk_audit": {
            "status": status,
            "expected_cjk_count": len(expected_set),
            "mapped_cjk_count": len(mapped_cjk_chars),
            "missing_cjk_count": len(missing),
            "missing_cjk_sample": "".join(missing[:20]),
            "coverage_ratio": coverage_ratio,
            "empty_cjk_glyph_count": empty_cjk_glyph_count,
            "notdef_clone_cjk_glyph_count": notdef_clone_cjk_glyph_count,
            "invalid_cjk_glyph_count": invalid_cjk_glyph_count,
            "cjk_fonts_used": sorted(cjk_fonts_used),
        },
    }


def render_pptx(
    pptx_path: Path,
    out_dir: Path,
    dpi: int = 150,
    expected_slides: Optional[int] = None,
    allow_quicklook: bool = False,
    font_dirs: Optional[List[Path]] = None,
    disable_system_fonts: bool = False,
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    cjk_info = _extract_pptx_cjk_chars(pptx_path) if pptx_path.exists() else {
        "has_cjk": False,
        "unique_cjk_ideographs": [],
        "unique_cjk_count": 0,
        "total_cjk_occurrences": 0,
    }

    report: Dict[str, Any] = {
        "pptx": str(pptx_path),
        "out_dir": str(out_dir),
        "render_status": "unavailable",
        "render_mode": None,
        "pdf_path": None,
        "png_paths": [],
        "expected_slides": expected_slides,
        "pdf_page_count": None,
        "pdf_fonts": [],
        "pdf_embedded_fonts": [],
        "font_config": None,
        "cjk_audit": {
            "status": "not_checked" if cjk_info["has_cjk"] else "not_applicable",
            "expected_cjk_count": cjk_info["unique_cjk_count"],
            "mapped_cjk_count": 0,
            "missing_cjk_count": cjk_info["unique_cjk_count"],
            "missing_cjk_sample": "".join(cjk_info["unique_cjk_ideographs"][:20]),
            "coverage_ratio": 0.0 if cjk_info["has_cjk"] else 1.0,
            "empty_cjk_glyph_count": 0,
            "notdef_clone_cjk_glyph_count": 0,
            "invalid_cjk_glyph_count": 0,
            "cjk_fonts_used": [],
        },
        "commands_run": [],
        "warnings": [],
        "cloud_repro_command": (
            f"soffice --headless --convert-to pdf --outdir {out_dir} {pptx_path} && "
            f"pdftoppm -png -r {dpi} {out_dir / (pptx_path.stem + '.pdf')} {out_dir / 'slide'}"
        ),
    }

    if not pptx_path.exists():
        report["warnings"].append(f"Input PPTX does not exist: {pptx_path}")
        return report

    soffice = _find_soffice()
    if soffice:
        with tempfile.TemporaryDirectory(prefix="lo_profile_") as prof_dir, tempfile.TemporaryDirectory(
            prefix="render_stage_"
        ) as stage_dir_str:
            prof_path = Path(prof_dir)
            stage_dir = Path(stage_dir_str)
            probe_cps = [ord(c) for c in cjk_info["unique_cjk_ideographs"][:16]]
            lo_env, fc_meta = _prepare_fontconfig_env(
                prof_dir=prof_path,
                probe_cps=probe_cps,
                font_dirs=font_dirs,
                disable_system_fonts=disable_system_fonts,
            )
            report["font_config"] = fc_meta

            cmd = [
                soffice,
                f"-env:UserInstallation=file://{prof_dir}",
                "--headless",
                "--norestore",
                "--convert-to",
                "pdf",
                "--outdir",
                str(stage_dir),
                str(pptx_path),
            ]
            res = _run_cmd(cmd, timeout=180, env=lo_env)
            report["commands_run"].append(res)
            stage_pdf = stage_dir / f"{pptx_path.stem}.pdf"
            if res["returncode"] == 0 and stage_pdf.exists() and stage_pdf.stat().st_size > 0:
                consistency_errors: List[str] = []

                # Inspect PDF page count & fonts if poppler tools exist
                pdfinfo = shutil.which("pdfinfo")
                if pdfinfo:
                    pi = _run_cmd([pdfinfo, str(stage_pdf)], timeout=30)
                    report["commands_run"].append(pi)
                    if pi["returncode"] != 0:
                        consistency_errors.append(f"pdfinfo exited with rc={pi['returncode']}")
                    else:
                        m = re.search(r"Pages:\s+(\d+)", pi["stdout"])
                        if m:
                            report["pdf_page_count"] = int(m.group(1))
                        else:
                            consistency_errors.append("pdfinfo output did not contain page count")

                if (
                    expected_slides is not None
                    and report["pdf_page_count"] is not None
                    and report["pdf_page_count"] != expected_slides
                ):
                    consistency_errors.append(
                        f"PDF page count ({report['pdf_page_count']}) != expected slide count ({expected_slides})"
                    )

                pdffonts = shutil.which("pdffonts")
                if pdffonts:
                    pf = _run_cmd([pdffonts, str(stage_pdf)], timeout=30)
                    report["commands_run"].append(pf)
                    if pf["returncode"] == 0:
                        lines = [ln for ln in pf["stdout"].splitlines()[2:] if ln.strip()]
                        report["pdf_fonts"] = lines

                # Audit PDF embedded fonts, ToUnicode CJK coverage, and glyph outlines
                pdf_audit = _audit_pdf_fonts_and_cjk(stage_pdf, cjk_info["unique_cjk_ideographs"])
                report["pdf_embedded_fonts"] = pdf_audit["pdf_embedded_fonts"]
                report["cjk_audit"] = pdf_audit["cjk_audit"]
                if not report["pdf_fonts"] and pdf_audit["pdf_embedded_fonts"]:
                    report["pdf_fonts"] = list(pdf_audit["pdf_embedded_fonts"])

                # Render per-slide PNGs via pdftoppm inside isolated stage_dir
                pdftoppm = shutil.which("pdftoppm")
                staged_valid_pngs: List[Tuple[int, Path]] = []
                if pdftoppm:
                    prefix = stage_dir / "slide"
                    pr = _run_cmd([pdftoppm, "-png", "-r", str(dpi), str(stage_pdf), str(prefix)], timeout=180)
                    report["commands_run"].append(pr)
                    if pr["returncode"] != 0:
                        consistency_errors.append(
                            f"pdftoppm failed (rc={pr['returncode']}): {pr['stderr'] or pr['stdout']}"
                        )
                    else:
                        matched_pngs: List[Tuple[int, Path]] = []
                        for p in stage_dir.iterdir():
                            if not p.is_file():
                                continue
                            m_num = re.fullmatch(r"slide-(\d+)\.png", p.name)
                            if m_num:
                                matched_pngs.append((int(m_num.group(1)), p))
                        matched_pngs.sort(key=lambda item: item[0])

                        page_nums = [num for num, _ in matched_pngs]
                        if not matched_pngs:
                            consistency_errors.append("pdftoppm produced zero slide-*.png files")
                        elif page_nums != list(range(1, len(page_nums) + 1)):
                            consistency_errors.append(
                                f"Rendered PNG page numbers are not sequential 1..N: {page_nums}"
                            )

                        for num, p in matched_pngs:
                            insp = inspect_image_bytes(p.read_bytes(), p.name)
                            if insp["valid"]:
                                staged_valid_pngs.append((num, p))
                            else:
                                consistency_errors.append(
                                    f"Rendered PNG {p.name} failed image integrity check ({insp['error']})"
                                )

                        if report["pdf_page_count"] is not None and len(staged_valid_pngs) != report["pdf_page_count"]:
                            consistency_errors.append(
                                f"Rendered PNG count ({len(staged_valid_pngs)}) != PDF page count ({report['pdf_page_count']})"
                            )
                        if expected_slides is not None and len(staged_valid_pngs) != expected_slides:
                            consistency_errors.append(
                                f"Rendered PNG count ({len(staged_valid_pngs)}) != expected slide count ({expected_slides})"
                            )

                    if consistency_errors:
                        report["render_mode"] = "libreoffice_pdf_and_pdftoppm_png"
                        report["render_status"] = "render_mismatch"
                        report["warnings"].extend(consistency_errors)
                        return report

                    # Consistency verified: replace only our generated preview artifacts without touching unrelated user files
                    dst_pdf = out_dir / f"{pptx_path.stem}.pdf"
                    shutil.copy2(stage_pdf, dst_pdf)
                    for existing in list(out_dir.iterdir()):
                        if existing.is_file() and re.fullmatch(r"slide-\d+\.png", existing.name):
                            existing.unlink()
                    delivered_pngs: List[str] = []
                    for _num, src_png in staged_valid_pngs:
                        dst_png = out_dir / src_png.name
                        shutil.copy2(src_png, dst_png)
                        delivered_pngs.append(str(dst_png))

                    report["pdf_path"] = str(dst_pdf)
                    report["png_paths"] = delivered_pngs
                    report["render_mode"] = "libreoffice_pdf_and_pdftoppm_png"
                    report["render_status"] = "ok"
                else:
                    report["warnings"].append("pdftoppm not found; PDF exported but per-slide PNG rasterization skipped.")
                    if consistency_errors:
                        report["render_mode"] = "libreoffice_pdf"
                        report["render_status"] = "render_mismatch"
                        report["warnings"].extend(consistency_errors)
                        return report
                    dst_pdf = out_dir / f"{pptx_path.stem}.pdf"
                    shutil.copy2(stage_pdf, dst_pdf)
                    report["pdf_path"] = str(dst_pdf)
                    report["render_mode"] = "libreoffice_pdf"
                    report["render_status"] = "pdf_only"

                # Explicit honest degradation if CJK glyphs are missing or blank in exported PDF
                ca = report["cjk_audit"]
                if ca["status"] == "missing_cjk_glyphs":
                    report["render_status"] = "degraded_missing_cjk_glyphs"
                    report["warnings"].append(
                        f"CJK glyph audit failed (mode={fc_meta['mode']}, discovered_cjk_fonts={fc_meta['discovered_cjk_font_count']}): "
                        f"missing {ca['missing_cjk_count']}/{ca['expected_cjk_count']} CJK ideographs in PDF ToUnicode "
                        f"(coverage={ca['coverage_ratio']:.1%}), invalid/blank TrueType CJK glyphs={ca['invalid_cjk_glyph_count']}. "
                        f"Chinese text rendered blank or missing and cannot be marked as passed."
                    )

                return report
            else:
                report["render_status"] = "render_failed"
                report["warnings"].append(
                    f"LibreOffice PDF conversion failed (rc={res['returncode']}): {res['stderr'] or res['stdout']}"
                )
    else:
        report["warnings"].append(
            "LibreOffice (soffice/libreoffice) is not installed in this environment; full multi-page PDF export is unavailable."
        )

    # Secondary honest fallback: macOS QuickLook thumbnail preview (explicitly labeled thumbnail-only)
    qlmanage = shutil.which("qlmanage")
    if allow_quicklook and qlmanage:
        res = _run_cmd([qlmanage, "-t", "-s", "1280", "-o", str(out_dir), str(pptx_path)], timeout=10)
        report["commands_run"].append(res)
        ql_png = out_dir / f"{pptx_path.name}.png"
        if ql_png.exists() and ql_png.stat().st_size > 0:
            insp = inspect_image_bytes(ql_png.read_bytes(), ql_png.name)
            if insp["valid"]:
                report["png_paths"] = [str(ql_png)]
                report["render_mode"] = "macos_quicklook_thumbnail_only"
                report["render_status"] = "partial_thumbnail_only"
                report["warnings"].append(
                    "Produced macOS QuickLook single-thumbnail PNG only (NOT full multi-page PDF/per-slide PNG export). "
                    "Full slide-by-slide rendering must be verified with LibreOffice + pdftoppm."
                )
                return report
        report["warnings"].append(
            f"macOS qlmanage did not emit a valid PNG thumbnail (rc={res['returncode']}). No preview was fabricated."
        )

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Render PPTX to real PDF/PNG using installed system renderers.")
    parser.add_argument("--pptx", required=True, help="Input .pptx file")
    parser.add_argument("--out-dir", required=True, help="Directory for rendered outputs")
    parser.add_argument("--report", required=False, help="Path to write render_report.json")
    parser.add_argument("--dpi", type=int, default=150, help="PNG render DPI for pdftoppm")
    parser.add_argument("--expected-slides", type=int, required=False, help="Expected slide count for consistency check")
    parser.add_argument("--allow-quicklook", action="store_true", help="Enable macOS QuickLook single-thumbnail fallback (may hang in headless shells)")
    parser.add_argument("--font-dir", action="append", default=None, help="Extra font directory for LibreOffice Fontconfig (repeatable)")
    parser.add_argument("--disable-system-fonts", action="store_true", help="Disable OS system font discovery (for testing no-CJK-font degradation)")
    args = parser.parse_args()

    extra_dirs = [Path(d) for d in args.font_dir] if args.font_dir else None
    rep = render_pptx(
        pptx_path=Path(args.pptx),
        out_dir=Path(args.out_dir),
        dpi=args.dpi,
        expected_slides=args.expected_slides,
        allow_quicklook=args.allow_quicklook,
        font_dirs=extra_dirs,
        disable_system_fonts=args.disable_system_fonts,
    )
    txt = json.dumps(rep, ensure_ascii=False, indent=2)
    if args.report:
        rp = Path(args.report)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(txt, encoding="utf-8")
        print(f"[render_preview] status={rep['render_status']} mode={rep['render_mode']} -> {rp}")
    else:
        print(txt)
    return 0 if rep["render_status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
