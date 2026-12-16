"""Source document loading, PDF Poppler fallback, and non-PDF material adaptation."""
import csv
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path
from lxml import etree
from PIL import Image

try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".tex", ".rst", ".csv", ".tsv", ".json", ".html", ".htm", ".xml"
}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}


def norm_key(s):
    return re.sub(r"[\s\u00ad]+", "", s or "")


def _parse_pdfinfo_page_size(output):
    m = re.search(r"Page\s+(?:\d+\s+)?size:\s*([0-9.]+)\s*x\s*([0-9.]+)\s*pts", output)
    if m:
        return float(m.group(1)), float(m.group(2))
    return None


def _run_cmd(cmd, timeout=60):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _poppler_info(pdf_path):
    pdfinfo = shutil.which("pdfinfo")
    if not pdfinfo:
        raise RuntimeError("Poppler pdfinfo unavailable and PyMuPDF not installed")
    proc = _run_cmd([pdfinfo, str(pdf_path)], timeout=30)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        if "Incorrect password" in combined or "Command Line Error" in combined and "password" in combined.lower():
            raise ValueError("encrypted PDF")
        raise RuntimeError(f"pdfinfo failed ({proc.returncode}): {combined.strip()[:300]}")
    if re.search(r"Encrypted:\s*yes", combined, re.IGNORECASE):
        # Some PDFs have owner-password only (can still extract text/render); probe page 1 if needed.
        pass
    m_pages = re.search(r"Pages:\s*(\d+)", combined)
    if not m_pages:
        raise RuntimeError("pdfinfo did not report page count")
    n_pages = int(m_pages.group(1))
    default_size = _parse_pdfinfo_page_size(combined) or (612.0, 792.0)
    page_sizes = []
    # Query per-page sizes only when needed or small PDF; pdfinfo -f 1 -l N lists per-page sizes
    proc_all = _run_cmd([pdfinfo, "-f", "1", "-l", str(n_pages), str(pdf_path)], timeout=30)
    if proc_all.returncode == 0:
        found = {}
        for line in proc_all.stdout.splitlines():
            pm = re.match(r"Page\s+(\d+)\s+size:\s*([0-9.]+)\s*x\s*([0-9.]+)\s*pts", line.strip())
            if pm:
                found[int(pm.group(1))] = (float(pm.group(2)), float(pm.group(3)))
        for idx in range(1, n_pages + 1):
            page_sizes.append(found.get(idx, default_size))
    else:
        page_sizes = [default_size] * n_pages
    return n_pages, page_sizes


def _poppler_extract_text(pdf_path, n_pages):
    pdftotext = shutil.which("pdftotext")
    if not pdftotext:
        raise RuntimeError("no PDF text extractor available (PyMuPDF missing and pdftotext unavailable)")
    pages = []
    for pg in range(1, n_pages + 1):
        proc = _run_cmd([pdftotext, "-f", str(pg), "-l", str(pg), str(pdf_path), "-"], timeout=30)
        if proc.returncode != 0:
            err = (proc.stderr or "").strip()
            if "password" in err.lower():
                raise ValueError("encrypted PDF")
            raise RuntimeError(f"pdftotext failed on page {pg}: {err[:200]}")
        pages.append(proc.stdout.replace("\x0c", ""))
    return pages


def _poppler_crop_pdf_page(pdf_path, page_num, page_size_pt, rect_pt, dpi=180):
    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        raise RuntimeError("Poppler pdftoppm unavailable for PDF figure cropping")
    pw, ph = page_size_pt
    x0, y0, x1, y1 = [float(v) for v in rect_pt]
    if not (x1 > x0 and y1 > y0 and x0 >= 0 and y0 >= 0 and x1 <= pw + 0.5 and y1 <= ph + 0.5):
        raise ValueError("invalid crop")
    with tempfile.TemporaryDirectory() as td:
        prefix = Path(td) / "crop_page"
        proc = _run_cmd(
            [pdftoppm, "-png", "-r", str(dpi), "-f", str(page_num), "-l", str(page_num), "-singlefile", str(pdf_path), str(prefix)],
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"pdftoppm failed on page {page_num}: {(proc.stderr or '').strip()[:200]}")
        img_path = Path(f"{prefix}.png")
        with Image.open(img_path) as im:
            w_px, h_px = im.size
            sx = w_px / pw
            sy = h_px / ph
            box_px = (
                max(0, int(round(x0 * sx))),
                max(0, int(round(y0 * sy))),
                min(w_px, int(round(x1 * sx))),
                min(h_px, int(round(y1 * sy))),
            )
            if box_px[2] <= box_px[0] or box_px[3] <= box_px[1]:
                raise ValueError("invalid crop")
            cropped = im.crop(box_px)
            buf = BytesIO()
            cropped.save(buf, format="PNG")
            return buf.getvalue()


def _read_docx_sections(docx_path):
    """Extract readable paragraphs and tables from a .docx file using stdlib zipfile + lxml."""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with zipfile.ZipFile(docx_path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError(f"invalid docx (missing word/document.xml): {docx_path}")
        root = etree.fromstring(zf.read("word/document.xml"))
    body = root.find("w:body", ns)
    if body is None:
        return []
    blocks = []
    for child in body:
        tag = etree.QName(child).localname
        if tag == "p":
            texts = [t.text or "" for t in child.findall(".//w:t", ns)]
            line = "".join(texts).strip()
            if line:
                blocks.append(line)
        elif tag == "tbl":
            rows = []
            for tr in child.findall(".//w:tr", ns):
                cells = []
                for tc in tr.findall(".//w:tc", ns):
                    ct = "".join(t.text or "" for t in tc.findall(".//w:t", ns)).strip()
                    cells.append(ct)
                if any(cells):
                    rows.append(" | ".join(cells))
            if rows:
                blocks.append("\n".join(rows))
    return _paginate_lines(blocks, max_chars=4000)


def _paginate_lines(lines, max_chars=4000):
    """Group text lines into deterministic logical pages with line ranges."""
    if not lines:
        return []
    chunks = []
    cur = []
    cur_len = 0
    start_line = 1
    for idx, line in enumerate(lines, 1):
        is_break = ("\x0c" in line) or (cur and cur_len + len(line) > max_chars)
        is_heading = bool(cur and cur_len >= 600 and re.match(r"^(#{1,3}\s+|\\(sub)?section\{)", line))
        if is_break or is_heading:
            text = "\n".join(cur).replace("\x0c", "").strip()
            if text:
                chunks.append((text, start_line, idx - 1))
            cur = []
            cur_len = 0
            start_line = idx
        cleaned = line.replace("\x0c", "")
        cur.append(cleaned)
        cur_len += len(cleaned) + 1
    if cur:
        text = "\n".join(cur).strip()
        if text:
            chunks.append((text, start_line, len(lines)))
    return chunks


def _read_non_pdf_file(path):
    """Read a non-PDF text/markdown/tex/html/csv/json/docx file into logical pages."""
    ext = path.suffix.lower()
    if ext == ".docx":
        return _read_docx_sections(path), "docx"
    raw = path.read_text(encoding="utf-8", errors="replace")
    if ext in (".html", ".htm"):
        no_script = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", raw, flags=re.IGNORECASE | re.DOTALL)
        stripped = re.sub(r"<br\s*/?>|</p>|</div>|</tr>|</li>|</h[1-6]>", "\n", no_script, flags=re.IGNORECASE)
        stripped = re.sub(r"<[^>]+>", " ", stripped)
        text = html.unescape(stripped)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
        return _paginate_lines(lines), "html"
    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        reader = csv.reader(raw.splitlines(), delimiter=delim)
        lines = [" | ".join(cell.strip() for cell in row) for row in reader if any(c.strip() for c in row)]
        return _paginate_lines(lines), ext.lstrip(".")
    if ext == ".json":
        try:
            obj = json.loads(raw)
            formatted = json.dumps(obj, ensure_ascii=False, indent=2)
        except json.JSONDecodeError:
            formatted = raw
        lines = formatted.splitlines()
        return _paginate_lines(lines), "json"
    if ext in TEXT_EXTENSIONS or ext == "":
        lines = raw.splitlines()
        return _paginate_lines(lines), ext.lstrip(".") or "text"
    raise ValueError(f"unsupported non-PDF source format: {path.name}")


class SourceBundle:
    """Unified abstraction over PDF (PyMuPDF or Poppler) and non-PDF research materials."""

    def __init__(self, primary_path, extra_paths=None, pdf_backend="auto"):
        self.primary_path = Path(primary_path)
        self.extra_paths = [Path(p) for p in (extra_paths or [])]
        self.pdf_backend_pref = pdf_backend or os.environ.get("PAPER_PDF_BACKEND", "auto")
        self.pages = []
        self.page_meta = []
        self.warnings = []
        self.backend_used = None
        self.source_files = []
        self._fitz_docs = {}
        self._load_all()

    def _choose_pdf_backend(self):
        pref = self.pdf_backend_pref.lower()
        if pref == "poppler":
            return "poppler"
        if pref == "pymupdf":
            if fitz is None:
                raise RuntimeError("PyMuPDF requested but not installed")
            return "pymupdf"
        return "pymupdf" if fitz is not None else "poppler"

    def _collect_paths(self):
        paths = []
        for p in [self.primary_path] + self.extra_paths:
            if not p.exists():
                raise FileNotFoundError(f"source not found: {p}")
            if p.is_dir():
                children = sorted(
                    c for c in p.rglob("*")
                    if c.is_file() and not c.name.startswith(".") and (
                        c.suffix.lower() in (TEXT_EXTENSIONS | {".pdf", ".docx"})
                    )
                )
                if not children:
                    raise ValueError(f"no supported readable material files in directory: {p}")
                paths.extend(children)
            else:
                paths.append(p)
        return paths

    def _load_pdf(self, pdf_path):
        backend = self._choose_pdf_backend()
        if backend == "pymupdf":
            doc = fitz.open(pdf_path)
            if doc.needs_pass:
                doc.close()
                raise ValueError("encrypted PDF")
            self._fitz_docs[str(pdf_path)] = doc
            self.backend_used = self.backend_used or "pymupdf"
            for i, page in enumerate(doc, 1):
                self.pages.append(page.get_text())
                self.page_meta.append({
                    "page": len(self.pages),
                    "source_file": str(pdf_path),
                    "source_kind": "pdf",
                    "source_page": i,
                    "backend": "pymupdf",
                    "rect_pt": [round(page.rect.x0, 2), round(page.rect.y0, 2), round(page.rect.x1, 2), round(page.rect.y1, 2)],
                })
        else:
            self.backend_used = self.backend_used or "poppler"
            n_pages, page_sizes = _poppler_info(pdf_path)
            extracted = _poppler_extract_text(pdf_path, n_pages)
            for i, (txt, (pw, ph)) in enumerate(zip(extracted, page_sizes), 1):
                self.pages.append(txt)
                self.page_meta.append({
                    "page": len(self.pages),
                    "source_file": str(pdf_path),
                    "source_kind": "pdf",
                    "source_page": i,
                    "backend": "poppler",
                    "rect_pt": [0.0, 0.0, round(pw, 2), round(ph, 2)],
                })

    def _load_non_pdf(self, file_path):
        chunks, kind = _read_non_pdf_file(file_path)
        self.backend_used = self.backend_used or f"non_pdf:{kind}"
        for idx, (text, start_ln, end_ln) in enumerate(chunks, 1):
            self.pages.append(text)
            self.page_meta.append({
                "page": len(self.pages),
                "source_file": str(file_path),
                "source_kind": kind,
                "source_section": idx,
                "line_range": [start_ln, end_ln],
            })

    def _load_all(self):
        all_paths = self._collect_paths()
        self.source_files = [str(p) for p in all_paths]
        for path in all_paths:
            if path.suffix.lower() == ".pdf":
                self._load_pdf(path)
            else:
                self._load_non_pdf(path)
        if not any(s.strip() for s in self.pages):
            if any(Path(p).suffix.lower() == ".pdf" for p in all_paths):
                raise ValueError("no text layer, OCR required")
            raise ValueError("empty source material")

    def crop_figure(self, fig, evidence_page):
        """Return (png_bytes, width_units, height_units) for a figure spec."""
        if "image_path" in fig:
            raw_path = Path(fig["image_path"])
            candidates = [raw_path]
            if not raw_path.is_absolute():
                base = self.primary_path if self.primary_path.is_dir() else self.primary_path.parent
                candidates.append(base / raw_path)
                candidates.append(Path.cwd() / raw_path)
            img_file = next((c for c in candidates if c.is_file()), None)
            if img_file is None:
                raise FileNotFoundError(f"figure image not found: {fig['image_path']}")
            if img_file.suffix.lower() not in IMAGE_EXTENSIONS:
                raise ValueError(f"unsupported figure image format: {img_file.name}")
            with Image.open(img_file) as im:
                if "rect_px" in fig:
                    x0, y0, x1, y1 = [int(v) for v in fig["rect_px"]]
                    if not (0 <= x0 < x1 <= im.width and 0 <= y0 < y1 <= im.height):
                        raise ValueError("invalid rect_px crop")
                    im = im.crop((x0, y0, x1, y1))
                buf = BytesIO()
                im.save(buf, format="PNG")
                return buf.getvalue(), float(im.width), float(im.height)

        meta = self.page_meta[evidence_page - 1]
        if meta["source_kind"] != "pdf":
            raise ValueError("rect_pt PDF crop requires a PDF source; use image_path for standalone images")
        rect_pt = fig.get("rect_pt")
        if not rect_pt or len(rect_pt) != 4:
            raise ValueError("invalid crop")
        pdf_path = meta["source_file"]
        src_page = meta["source_page"]
        if meta["backend"] == "pymupdf" and pdf_path in self._fitz_docs:
            p = self._fitz_docs[pdf_path][src_page - 1]
            box = fitz.Rect(rect_pt)
            if box.is_empty or not p.rect.contains(box):
                raise ValueError("invalid crop")
            return p.get_pixmap(clip=box, dpi=180).tobytes("png"), float(box.width), float(box.height)
        pw = meta["rect_pt"][2] - meta["rect_pt"][0]
        ph = meta["rect_pt"][3] - meta["rect_pt"][1]
        png_bytes = _poppler_crop_pdf_page(pdf_path, src_page, (pw, ph), rect_pt, dpi=180)
        return png_bytes, float(rect_pt[2] - rect_pt[0]), float(rect_pt[3] - rect_pt[1])

    def close(self):
        for doc in self._fitz_docs.values():
            try:
                doc.close()
            except Exception:
                pass
        self._fitz_docs.clear()


def _missing_slots(row, text):
    missing = [k for k,v in row["fields"].items() if any(norm_key(line) not in text for line in v.splitlines())]
    for table in row.get("tables", []):
        for i, cells in enumerate(table["rows"]):
            for j, cell in enumerate(cells):
                if norm_key(str(cell)) not in text:
                    missing.append(f"table {table['slot']} row {i+1} col {j+1}")
    return missing


def render_pdf_previews(pdf_path, out_dir, evidence_rows, pdf_backend="auto"):
    """Render deck.pdf to page-XX.png and inspect rendered text and embedded fonts.

    Supports PyMuPDF (primary) and Poppler (pdfinfo + pdftoppm + optional pdftotext/pdffonts) fallback.
    Returns (render_records, warnings, backend_used).
    """
    pdf_path = Path(pdf_path)
    out_dir = Path(out_dir)
    pref = (pdf_backend or os.environ.get("PAPER_PDF_BACKEND", "auto")).lower()
    use_fitz = (pref != "poppler") and (fitz is not None)
    if pref == "pymupdf" and fitz is None:
        raise RuntimeError("PyMuPDF requested for PDF rendering but not installed")

    records = []
    warnings = []

    if use_fitz:
        doc = fitz.open(pdf_path)
        try:
            if len(doc) != len(evidence_rows):
                raise ValueError("PDF page count mismatch")
            for page, row in zip(doc, evidence_rows):
                text = norm_key(page.get_text())
                missing = _missing_slots(row, text)
                name = f"page-{page.number + 1:02}.png"
                tmp_png = out_dir / f".{name}.tmp.png"
                page.get_pixmap(matrix=fitz.Matrix(1.4, 1.4)).save(tmp_png)
                os.replace(tmp_png, out_dir / name)
                fonts = sorted({f[3] for f in page.get_fonts() if len(f) > 3 and f[3]})
                records.append(dict(preview=name, fonts=fonts, missing_slots=missing))
                if missing:
                    warnings.append(f"{name}: check missing or reordered text {missing}")
        finally:
            doc.close()
        return records, warnings, "pymupdf"

    # Poppler fallback path
    n_pages, _ = _poppler_info(pdf_path)
    if n_pages != len(evidence_rows):
        raise ValueError("PDF page count mismatch")

    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        raise RuntimeError("neither PyMuPDF nor Poppler pdftoppm available to render PNG previews")

    with tempfile.TemporaryDirectory() as td:
        prefix = Path(td) / "slide"
        proc = _run_cmd([pdftoppm, "-png", "-r", "101", str(pdf_path), str(prefix)], timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f"pdftoppm failed: {(proc.stderr or '').strip()[:200]}")
        generated = sorted(
            Path(td).glob("slide-*.png"),
            key=lambda p: int(re.search(r"(\d+)$", p.stem).group(1)),
        )
        if len(generated) != n_pages:
            raise RuntimeError(f"pdftoppm produced {len(generated)} images for {n_pages} PDF pages")

        # Optional pdftotext verification
        pdftotext = shutil.which("pdftotext")
        page_texts = None
        if pdftotext:
            page_texts = _poppler_extract_text(pdf_path, n_pages)
        else:
            warnings.append("poppler fallback: pdftotext unavailable; rendered PDF text slot check skipped")

        # Optional pdffonts inspection (document-level)
        pdffonts = shutil.which("pdffonts")
        doc_fonts = []
        if pdffonts:
            fp = _run_cmd([pdffonts, str(pdf_path)], timeout=30)
            if fp.returncode == 0:
                for line in fp.stdout.splitlines()[2:]:
                    parts = line.split()
                    if parts:
                        doc_fonts.append(parts[0])
                doc_fonts = sorted(set(doc_fonts))
        else:
            warnings.append("poppler fallback: pdffonts unavailable; embedded PDF font audit skipped")

        for idx, (png_src, row) in enumerate(zip(generated, evidence_rows), 1):
            name = f"page-{idx:02}.png"
            tmp_png = out_dir / f".{name}.tmp.png"
            shutil.copyfile(png_src, tmp_png)
            os.replace(tmp_png, out_dir / name)
            if page_texts is not None:
                text = norm_key(page_texts[idx - 1])
                missing = _missing_slots(row, text)
                if missing:
                    warnings.append(f"{name}: check missing or reordered text {missing}")
            else:
                missing = None
            records.append(dict(preview=name, fonts=doc_fonts, missing_slots=missing))

    return records, warnings, "poppler"
