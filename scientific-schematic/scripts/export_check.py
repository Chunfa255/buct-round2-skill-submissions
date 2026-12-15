"""Editable SVG preflight, real PNG/PDF/EPS export, and compliance verifier.

Python 3.9+ standard library only. Discovers rendering/font/PDF CLI tools from
--tools-dir, $PATH, and ~/.local/sci-deps/env/bin (if present).
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path
import xml.etree.ElementTree as ET

SVG_NS = "http://www.w3.org/2000/svg"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def find_tool(name: str, extra_dirs):
    for d in extra_dirs:
        if d:
            cand = Path(d) / name
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    found = shutil.which(name)
    return found


def build_env(extra_dirs):
    env = os.environ.copy()
    prefix = [str(d) for d in extra_dirs if d and Path(d).is_dir()]
    if prefix:
        env["PATH"] = os.pathsep.join(prefix + [env.get("PATH", "")])
    return env


def run_cmd(cmd, env):
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    return proc.returncode, proc.stdout, proc.stderr


def parse_length_detail(val):
    if not val:
        return None
    m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(px|pt|mm|cm|in)?\s*$", str(val))
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or "px"
    px_factors = {"px": 1.0, "pt": 96.0 / 72.0, "in": 96.0, "cm": 96.0 / 2.54, "mm": 96.0 / 25.4}
    mm_factors = {"px": 25.4 / 96.0, "pt": 25.4 / 72.0, "in": 25.4, "cm": 10.0, "mm": 1.0}
    return {
        "raw": str(val).strip(),
        "value": num,
        "unit": unit,
        "px": round(num * px_factors[unit], 3),
        "mm": round(num * mm_factors[unit], 3),
        "is_physical": unit in ("mm", "cm", "in", "pt"),
    }


def parse_length(val):
    detail = parse_length_detail(val)
    return detail["px"] if detail else None


def inspect_svg(svg_path: Path, min_stroke_width: float):
    raw = svg_path.read_bytes()
    root = ET.fromstring(raw)
    local_root = root.tag.split("}")[-1]
    if local_root != "svg":
        raise ValueError(f"Root element is <{local_root}>, expected <svg>")

    viewbox = root.get("viewBox")
    vb_dims = None
    if viewbox:
        parts = [float(x) for x in re.split(r"[\s,]+", viewbox.strip()) if x]
        if len(parts) == 4 and parts[2] > 0 and parts[3] > 0:
            vb_dims = {"x": parts[0], "y": parts[1], "width": parts[2], "height": parts[3]}

    w_detail = parse_length_detail(root.get("width"))
    h_detail = parse_length_detail(root.get("height"))
    width_px = w_detail["px"] if w_detail else (vb_dims["width"] if vb_dims else None)
    height_px = h_detail["px"] if h_detail else (vb_dims["height"] if vb_dims else None)
    has_physical_units = bool(w_detail and w_detail["is_physical"])
    width_mm = w_detail["mm"] if w_detail else (round(width_px * 25.4 / 96.0, 3) if width_px else None)
    height_mm = h_detail["mm"] if h_detail else (round(height_px * 25.4 / 96.0, 3) if height_px else None)

    texts = []
    font_families = []
    stroke_widths = []
    group_ids = []
    image_count = 0
    path_count = 0

    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag == "g" and el.get("id"):
            group_ids.append(el.get("id"))
        elif tag == "text":
            txt = "".join(el.itertext()).strip()
            if txt:
                texts.append(txt)
            ff = el.get("font-family")
            if ff and ff not in font_families:
                font_families.append(ff)
        elif tag == "image":
            image_count += 1
        elif tag == "path":
            path_count += 1
        sw = el.get("stroke-width")
        if sw is not None:
            val = parse_length(sw)
            if val is not None:
                stroke_widths.append(val)

    has_cjk = any(re.search(r"[\u4e00-\u9fff]", t) for t in texts)
    min_sw = min(stroke_widths) if stroke_widths else None
    warnings = []
    errors = []

    if not width_px or not height_px:
        errors.append("SVG missing valid width/height or viewBox dimensions")
    if len(texts) == 0:
        errors.append("SVG contains no editable <text> elements (possible raster-only or outlined figure)")
    if image_count > 0 and len(texts) == 0:
        errors.append("SVG wraps raster <image> without editable vector text")
    if len(group_ids) == 0:
        warnings.append("SVG has no named <g id=...> layers/groups for structured editing")
    if min_sw is not None and min_sw < min_stroke_width:
        warnings.append(f"Minimum stroke-width {min_sw} is below threshold {min_stroke_width}")

    return {
        "svg_path": str(svg_path),
        "svg_sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "viewBox": vb_dims,
        "width_px": width_px,
        "height_px": height_px,
        "width_mm": width_mm,
        "height_mm": height_mm,
        "has_physical_units": has_physical_units,
        "declared_width": root.get("width"),
        "declared_height": root.get("height"),
        "editable_text_count": len(texts),
        "editable_texts": texts,
        "has_cjk_text": has_cjk,
        "named_group_count": len(group_ids),
        "named_groups_sample": group_ids[:20],
        "raster_image_count": image_count,
        "path_count": path_count,
        "font_families_declared": font_families,
        "min_stroke_width": min_sw,
        "warnings": warnings,
        "errors": errors,
    }


def check_fonts_fc(font_families, has_cjk, fc_match_bin, fc_list_bin, env):
    if not fc_match_bin and not fc_list_bin:
        return {
            "available": False,
            "note": "fc-match/fc-list not found; font availability could not be checked beforehand",
            "warnings": ["Fontconfig tools unavailable; inspect rendered PNG/PDF visually for font substitution."],
        }
    resolved = []
    warnings = []
    queries = []
    for ff in font_families or ["sans-serif"]:
        first = ff.split(",")[0].strip().strip("'\"")
        if first:
            queries.append(first)
    if has_cjk:
        queries.append("sans-serif:lang=zh")
    seen = set()
    if fc_match_bin:
        for q in queries:
            if q in seen:
                continue
            seen.add(q)
            rc, out, err = run_cmd([fc_match_bin, q], env)
            resolved.append({"query": q, "rc": rc, "match": out.strip() if rc == 0 else err.strip()})
    cjk_fonts_found = None
    if has_cjk and fc_list_bin:
        rc, out, _ = run_cmd([fc_list_bin, ":lang=zh"], env)
        if rc == 0:
            lines = [ln for ln in out.splitlines() if ln.strip()]
            cjk_fonts_found = len(lines)
            if cjk_fonts_found == 0:
                warnings.append(
                    "SVG contains CJK text, but fc-list :lang=zh found 0 CJK fonts; rendered PNG/PDF may show tofu boxes."
                )
    return {
        "available": True,
        "tool": fc_match_bin or fc_list_bin,
        "cjk_fonts_found": cjk_fonts_found,
        "resolved": resolved,
        "warnings": warnings,
    }


def inspect_png_stdlib(png_path: Path):
    """Parse PNG header and decompress IDAT to verify dimensions and non-blank ink coverage."""
    data = png_path.read_bytes()
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Invalid PNG signature")
    pos = 8
    width = height = bit_depth = color_type = None
    idat_chunks = []
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos : pos + 8])
        chunk_data = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _, _, _ = struct.unpack(">IIBBBBB", chunk_data)
        elif ctype == b"IDAT":
            idat_chunks.append(chunk_data)
        elif ctype == b"IEND":
            break
    if not width or not height:
        raise ValueError("PNG missing IHDR dimensions")

    channels_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    bpp = channels_map.get(color_type, 3) * max(1, bit_depth // 8)
    raw = zlib.decompress(b"".join(idat_chunks))
    stride = width * bpp
    # Reconstruct scanlines (PNG filters 0..4) for sampled rows to measure non-white ink ratio.
    prev = bytearray(stride)
    sampled_pixels = 0
    non_white_pixels = 0
    step_y = max(1, height // 120)
    step_x = max(1, width // 160)
    idx = 0
    for y in range(height):
        ftype = raw[idx]
        idx += 1
        row = bytearray(raw[idx : idx + stride])
        idx += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                row[i] = (row[i] + ((a + b) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        if y % step_y == 0 and color_type in (2, 6):
            for x in range(0, width, step_x):
                off = x * bpp
                r, g, b = row[off], row[off + 1], row[off + 2]
                a = row[off + 3] if color_type == 6 else 255
                sampled_pixels += 1
                if a > 10 and (r < 245 or g < 245 or b < 245):
                    non_white_pixels += 1
        prev = row

    ink_ratio = round(non_white_pixels / sampled_pixels, 4) if sampled_pixels else None
    return {
        "path": str(png_path),
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "width_px": width,
        "height_px": height,
        "bit_depth": bit_depth,
        "color_type": color_type,
        "sampled_pixels": sampled_pixels,
        "non_white_ratio": ink_ratio,
        "is_non_blank": bool(ink_ratio is not None and ink_ratio > 0.002),
    }


def parse_pdffonts(output: str):
    lines = [ln for ln in output.splitlines() if ln.strip()]
    if len(lines) < 2:
        return []
    sep = lines[1]
    spans = [(m.start(), m.end()) for m in re.finditer(r"-+", sep)]
    if len(spans) < 7:
        return []
    headers = ["name", "type", "encoding", "emb", "sub", "uni", "object_id"]
    rows = []
    for ln in lines[2:]:
        rec = {}
        for idx, key in enumerate(headers):
            start = spans[idx][0]
            end = spans[idx][1] if idx + 1 < len(headers) else len(ln)
            rec[key] = ln[start:end].strip()
        rows.append(rec)
    return rows


def inspect_pdf(pdf_path: Path, expected_texts, tools, env):
    info = {
        "path": str(pdf_path),
        "sha256": sha256_file(pdf_path),
        "bytes": pdf_path.stat().st_size,
        "metadata": {},
        "fonts": [],
        "all_fonts_embedded": None,
        "extracted_text": "",
        "missing_texts": [],
        "warnings": [],
        "errors": [],
    }
    if tools["pdfinfo"]:
        rc, out, err = run_cmd([tools["pdfinfo"], str(pdf_path)], env)
        if rc == 0:
            for ln in out.splitlines():
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    info["metadata"][k.strip()] = v.strip()
            ps = info["metadata"].get("Page size", "")
            m_ps = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*x\s*([0-9]+(?:\.[0-9]+)?)\s*pts", ps)
            if m_ps:
                info["page_width_pts"] = float(m_ps.group(1))
                info["page_height_pts"] = float(m_ps.group(2))
                info["page_width_mm"] = round(info["page_width_pts"] * 25.4 / 72.0, 2)
                info["page_height_mm"] = round(info["page_height_pts"] * 25.4 / 72.0, 2)
        else:
            info["errors"].append(f"pdfinfo failed: {err.strip()}")
    else:
        info["warnings"].append("pdfinfo not found; PDF page metadata was not verified.")
    if tools["pdffonts"]:
        rc, out, err = run_cmd([tools["pdffonts"], str(pdf_path)], env)
        if rc == 0:
            fonts = parse_pdffonts(out)
            info["fonts"] = fonts
            if fonts:
                unembedded = [f["name"] for f in fonts if f.get("emb") != "yes"]
                info["all_fonts_embedded"] = len(unembedded) == 0
                if unembedded:
                    info["errors"].append(f"Unembedded PDF fonts: {unembedded}")
            else:
                info["all_fonts_embedded"] = False
                info["errors"].append("PDF contains no embedded fonts (text may be outlined or missing)")
        else:
            info["errors"].append(f"pdffonts failed: {err.strip()}")
    else:
        info["warnings"].append("pdffonts not found; PDF font embedding was not verified.")
    if tools["pdftotext"]:
        rc, out, err = run_cmd([tools["pdftotext"], str(pdf_path), "-"], env)
        if rc == 0:
            info["extracted_text"] = out.strip()
            norm_pdf = re.sub(r"\s+", "", out)
            missing = []
            for t in expected_texts:
                norm_t = re.sub(r"\s+", "", t)
                if norm_t and norm_t not in norm_pdf:
                    missing.append(t)
            info["missing_texts"] = missing
            if missing:
                info["errors"].append(f"PDF text extraction missing {len(missing)} SVG label(s): {missing[:5]}")
        else:
            info["errors"].append(f"pdftotext failed: {err.strip()}")
    else:
        info["warnings"].append("pdftotext not found; PDF selectable text round-trip was not verified.")
    return info


def stamp_png_density(path: Path, dpi: int) -> None:
    """Record raster DPI as PNG physical density without changing pixel data."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Renderer did not return a PNG")
    ppm = round(dpi / 0.0254)
    payload = b"pHYs" + struct.pack(">IIB", ppm, ppm, 1)
    density = struct.pack(">I", 9) + payload + struct.pack(">I", zlib.crc32(payload) & 0xffffffff)
    out = bytearray(data[:8])
    pos, inserted = 8, False
    while pos + 12 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + length
        if end > len(data):
            raise ValueError("Truncated renderer PNG")
        if kind == b"IDAT" and not inserted:
            out.extend(density)
            inserted = True
        if kind != b"pHYs":
            out.extend(data[pos:end])
        pos = end
        if kind == b"IEND":
            if not inserted or pos != len(data):
                raise ValueError("Invalid renderer PNG structure")
            path.write_bytes(bytes(out))
            return
    raise ValueError("Renderer PNG missing IEND")


def main():
    parser = argparse.ArgumentParser(description="Preflight editable SVG, export PNG/PDF/EPS, and verify compliance.")
    parser.add_argument("svg", nargs="?", type=Path, help="Input SVG file (omit only when using --check-env)")
    parser.add_argument("--check-env", action="store_true", help="Inspect available renderers/Poppler/CJK fonts and exit")
    parser.add_argument("--png", type=Path, help="Output PNG path")
    parser.add_argument("--pdf", type=Path, help="Output PDF path")
    parser.add_argument("--eps", type=Path, help="Output EPS path")
    parser.add_argument("--dpi", type=int, default=300, help="Target raster DPI for PNG export (default 300)")
    parser.add_argument("--expected-width-mm", type=float, default=None, help="Verify SVG/PDF mm width and PNG pixel width at DPI")
    parser.add_argument("--min-stroke-width", type=float, default=0.5, help="Minimum stroke width warning threshold")
    parser.add_argument("--tools-dir", type=Path, default=None, help="Optional directory containing rsvg-convert/poppler")
    parser.add_argument("--out-json", type=Path, default=None, help="Optional path to save JSON report")
    parser.add_argument("--overwrite", action="store_true", help="Allow overwriting existing export files")
    parser.add_argument("--allow-non-editable", action="store_true", help="Do not fail when SVG has zero <text>")
    args = parser.parse_args()

    extra_dirs = []
    if args.tools_dir:
        extra_dirs.append(args.tools_dir)
    sci_deps_bin = Path.home() / ".local" / "sci-deps" / "env" / "bin"
    if not os.environ.get("SCI_DEPS_DISABLE") and sci_deps_bin.is_dir():
        extra_dirs.append(sci_deps_bin)
    env = build_env(extra_dirs)

    tools = {
        name: find_tool(name, extra_dirs)
        for name in ("rsvg-convert", "pdfinfo", "pdffonts", "pdftotext", "pdftoppm", "fc-match", "fc-list")
    }
    tool_versions = {}
    if tools["rsvg-convert"]:
        rc, out, _ = run_cmd([tools["rsvg-convert"], "--version"], env)
        if rc == 0:
            tool_versions["rsvg-convert"] = out.splitlines()[0].strip()
    if tools["pdffonts"]:
        rc, out, err = run_cmd([tools["pdffonts"], "-v"], env)
        ver_txt = (out or err).splitlines()
        if ver_txt:
            tool_versions["pdffonts"] = ver_txt[0].strip()

    if args.check_env:
        font_probe = check_fonts_fc(["sans-serif"], True, tools["fc-match"], tools["fc-list"], env)
        missing_tools = [k for k, v in tools.items() if not v]
        env_report = {
            "status": "env_checked",
            "ready_for_export": bool(tools["rsvg-convert"]),
            "ready_for_pdf_compliance": bool(tools["rsvg-convert"] and tools["pdffonts"] and tools["pdftotext"]),
            "tools": tools,
            "missing_tools": missing_tools,
            "tool_versions": tool_versions,
            "font_probe": font_probe,
        }
        if not tools["rsvg-convert"]:
            env_report["hint"] = (
                "rsvg-convert not found. Pass --tools-dir <bin_dir> or install librsvg/poppler; "
                "otherwise deliver editable SVG and mark result.json as status='partial'."
            )
        print(json.dumps(env_report, ensure_ascii=False, indent=2))
        return

    if not args.svg:
        raise ValueError("Missing input SVG path (pass an SVG file, or use --check-env to inspect tools)")

    for out_path in (args.png, args.pdf, args.eps, args.out_json):
        if out_path and out_path.exists() and not args.overwrite:
            raise FileExistsError(f"Target already exists (pass --overwrite to replace): {out_path}")

    svg_report = inspect_svg(args.svg, args.min_stroke_width)
    font_report = check_fonts_fc(
        svg_report["font_families_declared"],
        svg_report["has_cjk_text"],
        tools["fc-match"],
        tools["fc-list"],
        env,
    )

    errors = list(svg_report["errors"])
    if args.allow_non_editable:
        errors = [e for e in errors if "editable <text>" not in e and "raster <image>" not in e]
    warnings = list(svg_report["warnings"]) + list(font_report.get("warnings", []))
    exports = {}
    renderer_missing = False

    if args.png:
        if not tools["rsvg-convert"]:
            renderer_missing = True
            errors.append("rsvg-convert not found; cannot export PNG")
        else:
            args.png.parent.mkdir(parents=True, exist_ok=True)
            if svg_report["has_physical_units"]:
                # Physical SVG units (mm/cm/in/pt) are natively scaled by --dpi-x/--dpi-y in librsvg.
                zoom = 1.0
                cmd = [
                    tools["rsvg-convert"],
                    "-f",
                    "png",
                    "--dpi-x",
                    str(args.dpi),
                    "--dpi-y",
                    str(args.dpi),
                    "--background-color",
                    "white",
                    "-o",
                    str(args.png),
                    str(args.svg),
                ]
            else:
                zoom = round(args.dpi / 96.0, 6)
                cmd = [
                    tools["rsvg-convert"],
                    "-f",
                    "png",
                    "--zoom",
                    str(zoom),
                    "--dpi-x",
                    str(args.dpi),
                    "--dpi-y",
                    str(args.dpi),
                    "--background-color",
                    "white",
                    "-o",
                    str(args.png),
                    str(args.svg),
                ]
            rc, out, err = run_cmd(cmd, env)
            if rc != 0:
                errors.append(f"PNG export failed (rc={rc}): {err.strip()}")
            else:
                stamp_png_density(args.png, args.dpi)
                png_info = inspect_png_stdlib(args.png)
                png_info["target_dpi"] = args.dpi
                png_info["zoom"] = zoom
                png_info["physical_unit_scaling"] = svg_report["has_physical_units"]
                exports["png"] = png_info
                if not png_info["is_non_blank"]:
                    errors.append("Exported PNG appears blank (non-white ink ratio <= 0.2%)")

    if args.pdf:
        if not tools["rsvg-convert"]:
            renderer_missing = True
            errors.append("rsvg-convert not found; cannot export PDF")
        else:
            args.pdf.parent.mkdir(parents=True, exist_ok=True)
            cmd = [tools["rsvg-convert"], "-f", "pdf", "-o", str(args.pdf), str(args.svg)]
            rc, out, err = run_cmd(cmd, env)
            if rc != 0:
                errors.append(f"PDF export failed (rc={rc}): {err.strip()}")
            else:
                pdf_info = inspect_pdf(args.pdf, svg_report["editable_texts"], tools, env)
                exports["pdf"] = pdf_info
                warnings.extend(pdf_info["warnings"])
                errors.extend(pdf_info["errors"])

    if args.eps:
        if not tools["rsvg-convert"]:
            renderer_missing = True
            errors.append("rsvg-convert not found; cannot export EPS")
        else:
            args.eps.parent.mkdir(parents=True, exist_ok=True)
            cmd = [tools["rsvg-convert"], "-f", "eps", "-o", str(args.eps), str(args.svg)]
            rc, out, err = run_cmd(cmd, env)
            if rc != 0:
                errors.append(f"EPS export failed (rc={rc}): {err.strip()}")
            else:
                exports["eps"] = {
                    "path": str(args.eps),
                    "sha256": sha256_file(args.eps),
                    "bytes": args.eps.stat().st_size,
                }

    if args.expected_width_mm is not None:
        exp_mm = args.expected_width_mm
        if svg_report["width_mm"] is None or abs(svg_report["width_mm"] - exp_mm) > 0.2:
            errors.append(
                f"SVG width {svg_report['width_mm']} mm differs from --expected-width-mm {exp_mm} mm"
            )
        if "pdf" in exports and exports["pdf"].get("page_width_mm") is not None:
            pdf_mm = exports["pdf"]["page_width_mm"]
            if abs(pdf_mm - exp_mm) > 0.5:
                errors.append(f"PDF page width {pdf_mm} mm differs from --expected-width-mm {exp_mm} mm")
        if "png" in exports:
            exp_px = round(exp_mm * args.dpi / 25.4)
            png_w = exports["png"]["width_px"]
            if abs(png_w - exp_px) > 1:
                errors.append(
                    f"PNG width {png_w} px differs from expected {exp_px}±1 px ({exp_mm} mm at {args.dpi} DPI)"
                )

    report = {
        "status": "passed" if not errors else "failed",
        "tools": tools,
        "tool_versions": tool_versions,
        "svg_preflight": svg_report,
        "font_resolution": font_report,
        "exports": exports,
        "warnings": warnings,
        "errors": errors,
    }
    if renderer_missing:
        report["degradation"] = {
            "svg_preflight_passed": len(svg_report["errors"]) == 0,
            "missing_renderer": "rsvg-convert",
            "suggested_action": (
                "Install librsvg or pass --tools-dir <dir>; otherwise deliver editable SVG and run "
                "build_result.py --status partial --limit 'rsvg-convert unavailable; PNG/PDF skipped'."
            ),
        }

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(text + "\n", encoding="utf-8")
    print(text)
    if errors:
        sys.exit(2)


def error_hint(exc):
    if isinstance(exc, FileExistsError):
        return "Choose a new export filename or pass --overwrite."
    if isinstance(exc, FileNotFoundError):
        return "Verify the input SVG path exists before running export_check.py."
    if isinstance(exc, ET.ParseError):
        return "Input SVG is not well-formed XML; validate SVG syntax first."
    return None


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, ET.ParseError, zlib.error, struct.error) as exc:
        payload = {"status": "error", "error": str(exc)}
        hint = error_hint(exc)
        if hint:
            payload["hint"] = hint
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
