"""Dictionary-directed scientific cleaning engine (CLI + library). Python 3.9+, stdlib only."""
import argparse
import codecs
import csv
import decimal as _decimal_mod
import hashlib
import io
import json
import platform
import re
import shutil
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException, Inexact, InvalidOperation, localcontext
from fractions import Fraction
from pathlib import Path

FORMULA_PREFIX_RE = re.compile(r"^[+-]\s*[A-Za-z_(]")
INVISIBLE_RE = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\u2060\u00ad\ufeff]")
MOJIBAKE_RE = re.compile(
    r"Ã[\x80-\xbf]|Â[°±µ·¼½¾²³¹]|Î[¼μ]|â€[“”‘’–—…]|âˆ’|ï»¿|锟斤拷|烫烫烫|\ufffd"
)
EXCEL_ERRORS = {
    "#N/A", "#REF!", "#VALUE!", "#DIV/0!", "#NAME?", "#NUM!", "#NULL!", "#SPILL!", "#CALC!",
}
SUPERSCRIPT_MAP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
MICRO_ALIAS_MAP = {
    "\u00b5": "\u03bc",  # micro sign -> Greek small mu
    "\u2103": "\u00b0C",  # ℃ -> °C
    "\u2109": "\u00b0F",  # ℉ -> °F
    "\u2126": "\u03a9",  # Ohm sign -> Ω
    "\u212b": "\u00c5",  # Angstrom sign -> Å
}
NUM_TOKEN = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
NUM_RE = re.compile(NUM_TOKEN)
THOUSANDS_RE = re.compile(r"^[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?$")
UNI_SCI_RE = re.compile(
    r"^([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))\s*[×xX*]\s*10(?:\^([+-]?[0-9]+)|([⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+))$"
)
CENSORED_RE = re.compile(r"^(<=|>=|≤|≥|<|>)\s*(.+)$")
UNCERT_RE = re.compile(r"^(.+?)\s*(?:±|\+/-)\s*(.+)$")
BRACKET_INT_RE = re.compile(r"^\[\s*([^,\]]+?)\s*,\s*([^\]]+?)\s*\]$")
INTERVAL_RE = re.compile(r"^(.+?)\s*(?:–|—|~|\bto\b)\s*(.+)$")
TIGHT_HYPHEN_INT_RE = re.compile(
    r"^([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)\s*-\s*"
    r"([0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?)$"
)
INLINE_UNIT_SPLIT_RE = re.compile(
    r"^(.*?[0-9\]])\s+([^\d\s±~–—<>≤≥]+(?:\s*/\s*[^\d\s±~–—<>≤≥]+)?)$"
)
INLINE_TIGHT_UNIT_RE = re.compile(
    r"^(.*?[0-9])(°[CFK]|℃|℉|[μµ]?[A-Za-zΩΩÅÅ%‰]+(?:/[A-Za-z0-9^⁰¹²³⁻·]+)?)$"
)
YEAR_TOKEN_RE = re.compile(r"(?<!%)%(?:[YyGxc])")
BUILTIN_DATE_NUMFMTS = (
    set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48)) | set(range(50, 59))
)
ROUNDING_MODES = {
    "ROUND_HALF_UP": _decimal_mod.ROUND_HALF_UP,
    "ROUND_HALF_EVEN": _decimal_mod.ROUND_HALF_EVEN,
    "ROUND_DOWN": _decimal_mod.ROUND_DOWN,
}
DEFAULT_MAX_FIELD_SIZE = 16 * 1024 * 1024
MAX_XLSX_MEMBER_BYTES = 64 * 1024 * 1024
MAX_XLSX_TOTAL_BYTES = 128 * 1024 * 1024
TOP_CONFIG_KEYS = {
    "keys", "fields", "encoding", "delimiter", "source", "status_values",
    "input_options", "duplicate_policy", "output_column_order",
}
INPUT_OPTION_KEYS = {
    "skip_rows", "header_row", "combine_header_rows", "header_join_sep", "units_row",
    "skip_blank_rows", "comment_prefix", "footer_patterns", "column_renames",
    "extra_columns", "max_field_size", "input_format", "sheet_name", "sheet_index",
    "json_records_path", "parse_excel_serial", "excel_epoch", "warn_mojibake",
}
DUP_POLICY_KEYS = {
    "key_columns", "action", "tie_breaker", "timestamp_column", "on_conflict", "sort_output",
}
BASIC_RULE_KEYS = {
    "type", "map", "missing", "casefold", "trim", "required", "source",
    "strip_invisible", "excel_errors", "emit_flag_column", "qc_action",
}
NUMERIC_RULE_KEYS = {
    "min", "max", "target", "units", "missing", "source", "invalid_units",
    "precision_digits", "rounding", "allow_zero", "value_mode",
    "extract_inline_unit", "keep_unit_suffix", "source_unit", "update_unit_field",
    "normalize_minus", "thousands_comma", "parse_scientific_unicode",
    "micro_alias", "distribution_qc",
}
DATE_RULE_KEYS = {
    "format", "input_formats", "target_format", "parse_excel_serial", "excel_epoch",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON keys")
    return obj


def load(data, parse_float=float):
    return json.loads(
        data.decode("utf-8-sig"),
        object_pairs_hook=unique,
        parse_float=parse_float,
        parse_constant=lambda x: require(False, "nonfinite JSON"),
    )


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def _set_csv_limit(limit=DEFAULT_MAX_FIELD_SIZE):
    cap = min(sys.maxsize, int(limit))
    if csv.field_size_limit() < cap:
        csv.field_size_limit(cap)


def decimal(s):
    require(not isinstance(s, bool) and isinstance(s, (str, int, float, Decimal)),
            "invalid decimal")
    s = str(s)
    require(len(s) <= 256 and re.fullmatch(NUM_TOKEN, s), "invalid decimal")
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        raise ValueError("invalid decimal")
    require(d.is_finite() and abs(d.as_tuple().exponent) <= 1000, "unsupported exponent")
    return d


def canonical(x):
    require(x.is_finite() and abs(x.as_tuple().exponent) <= 2500, "unsupported converted exponent")
    s = format(x, "f")
    return "0" if not x else (s.rstrip("0").rstrip(".") if "." in s else s)


def parse_rational(value):
    require(not isinstance(value, bool) and isinstance(value, (str, int, float, Decimal, Fraction)),
            "invalid numeric/rational parameter")
    if isinstance(value, Fraction):
        return value
    s = str(value).strip()
    require(s and len(s) <= 256, "invalid numeric/rational parameter")
    if "/" in s:
        parts = s.split("/")
        require(len(parts) == 2, f"invalid rational: {s!r}")
        num, den = decimal(parts[0].strip()), decimal(parts[1].strip())
        require(den != 0, f"zero denominator in rational: {s!r}")
        return Fraction(num) / Fraction(den)
    return Fraction(decimal(s))


def parse_unit_spec(raw_spec, allow_negative=False):
    if isinstance(raw_spec, dict):
        require(set(raw_spec) <= {"factor", "pre_offset", "offset"},
                "unit spec dict supports only factor/pre_offset/offset")
        factor = parse_rational(raw_spec.get("factor", "1"))
        pre_offset = parse_rational(raw_spec.get("pre_offset", "0"))
        offset = parse_rational(raw_spec.get("offset", "0"))
        require(factor != 0 and (allow_negative or factor > 0), "expected non-zero positive factor")
        is_affine = bool(pre_offset or offset)
        label = (
            f"affine(factor={raw_spec.get('factor', '1')},pre={raw_spec.get('pre_offset', '0')},off={raw_spec.get('offset', '0')})"
            if is_affine else str(raw_spec.get("factor", "1"))
        )
        return dict(factor=factor, pre_offset=pre_offset, offset=offset, is_affine=is_affine, label=label)
    d = decimal(raw_spec)
    require(d > 0, "expected positive factor")
    return dict(factor=Fraction(d), pre_offset=Fraction(0), offset=Fraction(0), is_affine=False, label=str(raw_spec))


def apply_unit_spec(x, spec, is_delta=False):
    if is_delta:
        return abs(spec["factor"]) * x
    return spec["factor"] * (x + spec["pre_offset"]) + spec["offset"]


def _is_terminating_decimal(q):
    d = q.denominator
    while d % 2 == 0:
        d //= 2
    while d % 5 == 0:
        d //= 5
    return d == 1


def format_fraction(q, precision_digits=None, rounding="ROUND_HALF_UP"):
    if _is_terminating_decimal(q):
        d = q.denominator
        c2 = c5 = 0
        while d % 2 == 0:
            d //= 2
            c2 += 1
        while d % 5 == 0:
            d //= 5
            c5 += 1
        exp = max(c2, c5)
        scale = (2 ** (exp - c2)) * (5 ** (exp - c5))
        num_scaled = q.numerator * scale
        digits_len = len(str(abs(num_scaled)))
        prec = max(520, digits_len + exp + 16)
        with localcontext() as ctx:
            ctx.prec = prec
            val = Decimal(num_scaled).scaleb(-exp)
        require(val.is_finite() and abs(val.as_tuple().exponent) <= 2500,
                "unsupported converted exponent")
        if precision_digits is not None:
            quant = Decimal(1).scaleb(-precision_digits)
            with localcontext() as ctx:
                ctx.prec = max(prec, precision_digits + digits_len + 16)
                out_d = val.quantize(quant, rounding=ROUNDING_MODES[rounding])
            s = format(out_d, "f")
            if out_d == 0 and s.startswith("-"):
                s = s[1:]
            return s, out_d
        return canonical(val), val
    require(precision_digits is not None,
            "non-terminating rational conversion requires precision_digits")
    prec = max(200, precision_digits + len(str(abs(q.numerator))) + len(str(q.denominator)) + 64)
    quant = Decimal(1).scaleb(-precision_digits)
    with localcontext() as ctx:
        ctx.prec = prec
        val = Decimal(q.numerator) / Decimal(q.denominator)
        out_d = val.quantize(quant, rounding=ROUNDING_MODES[rounding])
    s = format(out_d, "f")
    if out_d == 0 and s.startswith("-"):
        s = s[1:]
    return s, out_d


def is_zero_text(s):
    if not s or not isinstance(s, str):
        return False
    try:
        d = Decimal(s)
        return d.is_finite() and d == 0
    except InvalidOperation:
        return False


def apply_micro_alias(u):
    if not u:
        return u
    for src, dst in MICRO_ALIAS_MAP.items():
        u = u.replace(src, dst)
    return u


def detect_encoding(data):
    """Detect text encoding deterministically without silently guessing Latin-1/CP1252."""
    require(len(data) > 0, "empty input file")
    if data.startswith(b"\xff\xfe\x00\x00") or data.startswith(b"\x00\x00\xfe\xff"):
        return "utf-32", dict(detected="utf-32", confidence="bom", bom=True)
    if data.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig", dict(detected="utf-8-sig", confidence="bom", bom=True)
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return "utf-16", dict(detected="utf-16", confidence="bom", bom=True)
    if len(data) >= 4 and len(data) % 2 == 0 and b"\x00" in data:
        half = len(data) // 2
        even_nul = sum(b == 0 for b in data[0::2]) / half
        odd_nul = sum(b == 0 for b in data[1::2]) / half
        for candidate, cond in (
            ("utf-16-le", odd_nul >= 0.35 and even_nul <= 0.05),
            ("utf-16-be", even_nul >= 0.35 and odd_nul <= 0.05),
        ):
            if cond:
                try:
                    txt = data.decode(candidate)
                except UnicodeDecodeError:
                    continue
                if "\x00" not in txt and not any(0xD800 <= ord(c) <= 0xDFFF for c in txt):
                    return candidate, dict(detected=candidate, confidence="heuristic_bomless", bom=False)
    try:
        txt = data.decode("utf-8")
        if "\x00" not in txt and "\ufffd" not in txt:
            return "utf-8", dict(detected="utf-8", confidence="strict", bom=False)
    except UnicodeDecodeError:
        pass
    try:
        txt = data.decode("gb18030")
        ctrl = sum(1 for c in txt if (ord(c) < 32 and c not in "\t\r\n") or 0x7F <= ord(c) <= 0x9F)
        if "\x00" not in txt and "\ufffd" not in txt and ctrl <= max(2, len(txt) // 500):
            return "gb18030", dict(detected="gb18030", confidence="fallback_gb18030", bom=False)
    except UnicodeDecodeError:
        pass
    raise ValueError("unable to safely detect text encoding; specify explicit encoding in rules.json")


def audit_decoded_text(text, encoding):
    nul_count = text.count("\x00")
    replacement_count = text.count("\ufffd")
    embedded_bom_count = text.count("\ufeff")
    surrogate_count = sum(1 for c in text if 0xD800 <= ord(c) <= 0xDFFF)
    control_count = sum(
        1 for c in text if (ord(c) < 32 and c not in "\t\r\n") or ord(c) == 0x7F or 0x80 <= ord(c) <= 0x9F
    )
    invisible_count = len(INVISIBLE_RE.findall(text))
    mojibake_samples = MOJIBAKE_RE.findall(text)
    return dict(
        encoding=encoding,
        nul_count=nul_count,
        replacement_char_count=replacement_count,
        embedded_bom_count=embedded_bom_count,
        surrogate_count=surrogate_count,
        control_char_count=control_count,
        invisible_char_count=invisible_count,
        mojibake_hits=len(mojibake_samples),
        mojibake_samples=sorted(set(mojibake_samples))[:10],
    )


def _col_index(cell_ref):
    letters = []
    for ch in cell_ref:
        if ch.isalpha():
            letters.append(ch.upper())
        else:
            break
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _safe_xml_frombytes(xml_bytes, label):
    head = xml_bytes[:4096].upper()
    require(b"<!DOCTYPE" not in head and b"<!ENTITY" not in head,
            f"disallowed XML declaration in {label}")
    return ET.fromstring(xml_bytes)


def _read_zip_member(zf, member):
    info = zf.getinfo(member)
    require(info.file_size <= MAX_XLSX_MEMBER_BYTES, f"xlsx member too large: {member}")
    with zf.open(info) as fp:
        data = fp.read(MAX_XLSX_MEMBER_BYTES + 1)
    require(len(data) <= MAX_XLSX_MEMBER_BYTES, f"xlsx member exceeded size cap: {member}")
    return data


def _local_tag(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def load_xlsx_sheet(data, sheet_name=None, sheet_index=None, excel_epoch="auto"):
    """Parse an .xlsx/.xlsm worksheet using Python stdlib zipfile + ElementTree."""
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        total = sum(info.file_size for info in zf.infolist())
        require(total <= MAX_XLSX_TOTAL_BYTES, "xlsx uncompressed size exceeds cap")
        names = set(zf.namelist())
        require("xl/workbook.xml" in names, "invalid xlsx: missing xl/workbook.xml")
        wb = _safe_xml_frombytes(_read_zip_member(zf, "xl/workbook.xml"), "xl/workbook.xml")
        date1904 = False
        sheets = []
        for el in wb.iter():
            t = _local_tag(el.tag)
            if t == "workbookPr":
                date1904 = el.attrib.get("date1904", "0").lower() in ("1", "true")
            elif t == "sheet":
                rid = None
                for k, v in el.attrib.items():
                    if _local_tag(k) == "id":
                        rid = v
                        break
                sheets.append((el.attrib.get("name", ""), rid))
        require(sheets, "xlsx workbook contains no sheets")
        rels = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rel_xml = _safe_xml_frombytes(
                _read_zip_member(zf, "xl/_rels/workbook.xml.rels"), "xl/_rels/workbook.xml.rels"
            )
            for el in rel_xml.iter():
                if _local_tag(el.tag) == "Relationship":
                    target = el.attrib.get("Target", "")
                    if target.startswith("/"):
                        norm = target.lstrip("/")
                    elif target.startswith("xl/"):
                        norm = target
                    else:
                        norm = "xl/" + target.lstrip("./")
                    rels[el.attrib.get("Id", "")] = norm
        sheet_names = [s[0] for s in sheets]
        if sheet_name is not None:
            matches = [i for i, n in enumerate(sheet_names) if n == sheet_name]
            require(matches, f"sheet {sheet_name!r} not found; available: {sheet_names}")
            idx = matches[0]
        elif sheet_index is not None:
            require(0 <= sheet_index < len(sheets), f"sheet_index out of range: {sheet_index}")
            idx = sheet_index
        else:
            require(len(sheets) == 1, f"multiple sheets in xlsx {sheet_names}; specify sheet_name or sheet_index")
            idx = 0
        chosen_name, rid = sheets[idx]
        target = rels.get(rid, f"xl/worksheets/sheet{idx + 1}.xml")
        require(target in names, f"worksheet XML missing: {target}")

        shared_strings = []
        if "xl/sharedStrings.xml" in names:
            sst = _safe_xml_frombytes(_read_zip_member(zf, "xl/sharedStrings.xml"), "xl/sharedStrings.xml")
            for si in sst:
                if _local_tag(si.tag) == "si":
                    parts = [el.text or "" for el in si.iter() if _local_tag(el.tag) == "t"]
                    shared_strings.append("".join(parts))

        date_styles = set()
        if "xl/styles.xml" in names:
            styles = _safe_xml_frombytes(_read_zip_member(zf, "xl/styles.xml"), "xl/styles.xml")
            custom_date_ids = set()
            for el in styles.iter():
                if _local_tag(el.tag) == "numFmt":
                    fmt_id = int(el.attrib.get("numFmtId", -1))
                    code = el.attrib.get("formatCode", "")
                    cleaned = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", code).lower()
                    if any(ch in cleaned for ch in ("y", "d")) and not re.search(r"0(?:\.0+)?%", cleaned):
                        custom_date_ids.add(fmt_id)
            for el in styles.iter():
                if _local_tag(el.tag) == "cellXfs":
                    for xf_idx, xf in enumerate(el):
                        if _local_tag(xf.tag) == "xf":
                            nid = int(xf.attrib.get("numFmtId", 0))
                            if nid in BUILTIN_DATE_NUMFMTS or nid in custom_date_ids:
                                date_styles.add(xf_idx)

        ws = _safe_xml_frombytes(_read_zip_member(zf, target), target)
        rows = []
        uncached_formulas = []
        error_cells = []
        date_styled_serials = {}
        epoch = ("1904" if date1904 else "1900") if excel_epoch == "auto" else excel_epoch
        for row_el in ws.iter():
            if _local_tag(row_el.tag) != "row":
                continue
            row_num = int(row_el.attrib.get("r", len(rows) + 1))
            cell_map = {}
            max_col = -1
            for c_el in row_el:
                if _local_tag(c_el.tag) != "c":
                    continue
                ref = c_el.attrib.get("r", "")
                col = _col_index(ref) if ref else max_col + 1
                max_col = max(max_col, col)
                ctype = c_el.attrib.get("t", "")
                style_id = int(c_el.attrib.get("s", 0)) if c_el.attrib.get("s", "").isdigit() else 0
                f_el = v_el = is_el = None
                for child in c_el:
                    ct = _local_tag(child.tag)
                    if ct == "f":
                        f_el = child
                    elif ct == "v":
                        v_el = child
                    elif ct == "is":
                        is_el = child
                val = ""
                if ctype == "s":
                    if v_el is not None and v_el.text is not None:
                        val = shared_strings[int(v_el.text)]
                elif ctype == "inlineStr":
                    if is_el is not None:
                        val = "".join(el.text or "" for el in is_el.iter() if _local_tag(el.tag) == "t")
                elif ctype == "b":
                    val = "TRUE" if (v_el is not None and v_el.text == "1") else "FALSE"
                elif ctype == "e":
                    val = v_el.text if (v_el is not None and v_el.text is not None) else "#ERROR!"
                    error_cells.append(dict(cell=ref, value=val))
                elif f_el is not None and (v_el is None or v_el.text is None):
                    val = ""
                    uncached_formulas.append(dict(cell=ref, formula=f_el.text or ""))
                elif v_el is not None and v_el.text is not None:
                    val = v_el.text
                    if ctype == "" and style_id in date_styles:
                        date_styled_serials[(row_num, col)] = val
                        try:
                            val = excel_serial_to_iso(val, epoch=epoch)
                        except ValueError:
                            pass
                cell_map[col] = val
            rec = [cell_map.get(c, "") for c in range(max_col + 1)] if max_col >= 0 else []
            rows.append((row_num, rec))
    max_width = max((len(r) for _, r in rows), default=0)
    normalized_rows = [(rn, r + [""] * (max_width - len(r))) for rn, r in rows]
    meta = dict(
        sheet_name=chosen_name,
        available_sheets=sheet_names,
        date1904=date1904,
        excel_epoch=epoch,
        uncached_formulas=uncached_formulas,
        error_cells=error_cells,
        _date_styled_serials=date_styled_serials,
    )
    return normalized_rows, meta


def excel_serial_to_iso(raw, epoch="1900"):
    s = str(raw).strip()
    d = decimal(s)
    whole = int(d)
    frac = d - whole
    if epoch == "1904":
        base = date(1904, 1, 1)
        require(0 <= whole <= 2957003, "invalid 1904 Excel serial date")
        dt = base + timedelta(days=whole)
    else:
        require(1 <= whole <= 2958465 and whole != 60, "invalid 1900 Excel serial date")
        base = date(1899, 12, 30) if whole > 60 else date(1899, 12, 31)
        dt = base + timedelta(days=whole)
    if frac == 0:
        return dt.isoformat()
    secs = int((frac * 86400).to_integral_value(rounding=_decimal_mod.ROUND_HALF_UP))
    return (datetime(dt.year, dt.month, dt.day) + timedelta(seconds=secs)).isoformat()


def _preprocess_numeric_token(s, normalize_minus=False, thousands_comma=False,
                              decimal_comma=False, parse_scientific_unicode=False):
    acts = []
    if normalize_minus and s and s[0] in ("\u2212", "\uff0d"):
        s = "-" + s[1:]
        acts.append("normalize_minus")
    if parse_scientific_unicode:
        m = UNI_SCI_RE.match(s)
        if m:
            mantissa = m.group(1)
            exp_s = m.group(2) if m.group(2) is not None else m.group(3).translate(SUPERSCRIPT_MAP)
            s = f"{mantissa}e{exp_s}"
            acts.append("unicode_scientific")
    if thousands_comma and "," in s:
        require(THOUSANDS_RE.match(s), f"invalid thousands grouping: {s!r}")
        s = s.replace(",", "")
        acts.append("thousands_comma")
    elif decimal_comma and "," in s:
        s = s.replace(",", ".")
        acts.append("decimal_comma")
    return s, acts


def _extract_inline_unit(raw_s, known_units, micro_alias=False):
    s = raw_s.strip()
    m = INLINE_UNIT_SPLIT_RE.match(s)
    if m:
        body, cand = m.group(1).strip(), m.group(2).strip()
        check = apply_micro_alias(cand) if micro_alias else cand
        if check in known_units or not NUM_RE.fullmatch(s):
            return body, cand
    m2 = INLINE_TIGHT_UNIT_RE.match(s)
    if m2:
        body, cand = m2.group(1).strip(), m2.group(2).strip()
        if cand not in ("e", "E"):
            check = apply_micro_alias(cand) if micro_alias else cand
            if check in known_units:
                return body, cand
    return s, None


def _parse_expr(body, normalize_minus=False, thousands_comma=False,
                decimal_comma=False, parse_scientific_unicode=False):
    """Parse scalar, censored (<x, >=x), uncertainty (a ± b), or interval (a–b, [a,b])."""
    opts = dict(
        normalize_minus=normalize_minus,
        thousands_comma=thousands_comma,
        decimal_comma=decimal_comma,
        parse_scientific_unicode=parse_scientific_unicode,
    )
    b = body.strip()
    mc = CENSORED_RE.match(b)
    if mc:
        op_raw, rest = mc.group(1), mc.group(2).strip()
        op = {"≤": "<=", "≥": ">="}.get(op_raw, op_raw)
        tok, acts = _preprocess_numeric_token(rest, **opts)
        q = Fraction(decimal(tok))
        cat = "below_lod" if op in ("<", "<=") else "above_uloq"
        return dict(kind="censored", op=op, values=[q], category=cat, actions=acts)
    mu = UNCERT_RE.match(b)
    if mu:
        t1, a1 = _preprocess_numeric_token(mu.group(1).strip(), **opts)
        t2, a2 = _preprocess_numeric_token(mu.group(2).strip(), **opts)
        mean_q, sd_q = Fraction(decimal(t1)), Fraction(decimal(t2))
        require(sd_q >= 0, "negative uncertainty/SD")
        return dict(kind="uncertainty", op="±", values=[mean_q, sd_q], category="uncertainty", actions=a1 + a2)
    mb = BRACKET_INT_RE.match(b)
    if mb:
        t1, a1 = _preprocess_numeric_token(mb.group(1).strip(), **opts)
        t2, a2 = _preprocess_numeric_token(mb.group(2).strip(), **opts)
        lo, hi = Fraction(decimal(t1)), Fraction(decimal(t2))
        return dict(kind="interval", op="–", bracket=True, values=[lo, hi], category="interval", actions=a1 + a2)
    mi = INTERVAL_RE.match(b)
    if mi:
        t1, a1 = _preprocess_numeric_token(mi.group(1).strip(), **opts)
        t2, a2 = _preprocess_numeric_token(mi.group(2).strip(), **opts)
        lo, hi = Fraction(decimal(t1)), Fraction(decimal(t2))
        return dict(kind="interval", op="–", bracket=False, values=[lo, hi], category="interval", actions=a1 + a2)
    tok, acts = _preprocess_numeric_token(b, **opts)
    try:
        q = Fraction(decimal(tok))
        return dict(kind="scalar", op="", values=[q], category=None, actions=acts)
    except ValueError:
        mt = TIGHT_HYPHEN_INT_RE.match(b)
        if mt:
            t1, a1 = _preprocess_numeric_token(mt.group(1).strip(), **opts)
            t2, a2 = _preprocess_numeric_token(mt.group(2).strip(), **opts)
            lo, hi = Fraction(decimal(t1)), Fraction(decimal(t2))
            return dict(kind="interval", op="–", bracket=False, values=[lo, hi], category="interval", actions=a1 + a2)
        raise


def _format_expr(expr, precision_digits=None, rounding="ROUND_HALF_UP"):
    strs = [format_fraction(q, precision_digits, rounding)[0] for q in expr["values"]]
    if expr["kind"] == "scalar":
        return strs[0]
    if expr["kind"] == "censored":
        return f"{expr['op']}{strs[0]}"
    if expr["kind"] == "uncertainty":
        return f"{strs[0]} ± {strs[1]}"
    if expr.get("bracket"):
        return f"[{strs[0]}, {strs[1]}]"
    return f"{strs[0]}–{strs[1]}"


def convert_value_text(
    text,
    target=None,
    units=None,
    unit_hint=None,
    precision_digits=None,
    rounding="ROUND_HALF_UP",
    extract_inline_unit=True,
    keep_unit_suffix=False,
    normalize_minus=True,
    thousands_comma=False,
    decimal_comma=False,
    parse_scientific_unicode=True,
    micro_alias=False,
):
    """Public library helper: exact affine/rational conversion for scalars, censored, mean±SD, intervals."""
    raw = text.strip()
    unit_map = {}
    if units:
        for u, sp in units.items():
            key = apply_micro_alias(u) if micro_alias else u
            unit_map[key] = parse_unit_spec(sp, allow_negative=True)
    known = set(unit_map) | ({apply_micro_alias(target) if micro_alias else target} if target else set())
    body, inline_u = _extract_inline_unit(raw, known, micro_alias=micro_alias) if extract_inline_unit else (raw, None)
    used_unit = inline_u if inline_u is not None else unit_hint
    if micro_alias and used_unit is not None:
        used_unit = apply_micro_alias(used_unit)
    expr = _parse_expr(
        body,
        normalize_minus=normalize_minus,
        thousands_comma=thousands_comma,
        decimal_comma=decimal_comma,
        parse_scientific_unicode=parse_scientific_unicode,
    )
    if units and target is not None:
        require(used_unit is not None and used_unit in unit_map, f"unknown unit: {used_unit!r}")
        spec = unit_map[used_unit]
        if expr["kind"] == "uncertainty":
            vals = [apply_unit_spec(expr["values"][0], spec, False), apply_unit_spec(expr["values"][1], spec, True)]
        elif expr["kind"] == "interval":
            lo = apply_unit_spec(expr["values"][0], spec, False)
            hi = apply_unit_spec(expr["values"][1], spec, False)
            vals = [hi, lo] if spec["factor"] < 0 else [lo, hi]
        else:
            vals = [apply_unit_spec(expr["values"][0], spec, False)]
        expr = dict(expr, values=vals)
    formatted = _format_expr(expr, precision_digits=precision_digits, rounding=rounding)
    if keep_unit_suffix and target:
        formatted = f"{formatted} {target}"
    return dict(value=formatted, unit=target if (units and target) else used_unit, kind=expr["kind"], category=expr["category"])


def parse_date_value(text, input_formats=None, target_format=None, is_datetime=False,
                     parse_excel_serial=False, excel_epoch="1900"):
    """Public library helper: parse date/datetime across explicit formats or Excel serials."""
    s = text.strip()
    last_err = None
    for fmt in (input_formats or []):
        try:
            parse_s = s
            if is_datetime and "%z" in fmt and len(s) > 1 and s[-1] in ("Z", "z"):
                parse_s = s[:-1] + "+0000"
            dt = datetime.strptime(parse_s, fmt)
            if not is_datetime:
                require(not (dt.hour or dt.minute or dt.second or dt.microsecond or dt.tzinfo),
                        "time would be lost")
                dt_obj = dt.date()
                return dt_obj.strftime(target_format) if target_format else dt_obj.isoformat()
            if dt.tzinfo:
                dt = dt.astimezone(timezone.utc)
            return dt.strftime(target_format) if target_format else dt.isoformat()
        except (ValueError, OverflowError) as err:
            last_err = err
    if parse_excel_serial and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", s):
        iso = excel_serial_to_iso(s, epoch=excel_epoch)
        if not is_datetime and "T" in iso:
            iso = iso.split("T", 1)[0]
        if target_format:
            dt = datetime.fromisoformat(iso)
            return dt.strftime(target_format)
        return iso
    raise ValueError(f"invalid_date: {last_err}")


def _quantile_linear(sorted_vals, p):
    n = len(sorted_vals)
    if n == 0:
        return None
    if n == 1:
        return sorted_vals[0]
    pos = Fraction(n - 1) * p
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def compute_distribution_outliers(values_with_refs, method="iqr", threshold=None):
    """Advisory descriptive outlier scan using exact Fraction IQR or MAD (never deletes/imputes)."""
    if len(values_with_refs) < 4:
        return dict(method=method, evaluated=len(values_with_refs), skipped="insufficient_n", outliers=[])
    vals = sorted(q for _, q in values_with_refs)
    thr = parse_rational(threshold if threshold is not None else ("1.5" if method == "iqr" else "3.5"))
    require(thr > 0, "distribution_qc threshold must be positive")
    outliers = []
    if method == "iqr":
        q1 = _quantile_linear(vals, Fraction(1, 4))
        q3 = _quantile_linear(vals, Fraction(3, 4))
        iqr = q3 - q1
        lo = q1 - thr * iqr
        hi = q3 + thr * iqr
        if iqr == 0:
            return dict(method=method, evaluated=len(vals), skipped="zero_iqr", outliers=[])
        for ref, q in values_with_refs:
            if q < lo or q > hi:
                outliers.append(dict(ref=ref, value=format_fraction(q, 6)[0] if not _is_terminating_decimal(q) else format_fraction(q)[0]))
        return dict(
            method=method,
            threshold=str(threshold if threshold is not None else "1.5"),
            evaluated=len(vals),
            lower_bound=format_fraction(lo, 6)[0] if not _is_terminating_decimal(lo) else format_fraction(lo)[0],
            upper_bound=format_fraction(hi, 6)[0] if not _is_terminating_decimal(hi) else format_fraction(hi)[0],
            outliers=outliers,
        )
    med = _quantile_linear(vals, Fraction(1, 2))
    devs = sorted(abs(q - med) for q in vals)
    mad = _quantile_linear(devs, Fraction(1, 2))
    if mad == 0:
        return dict(method=method, evaluated=len(vals), skipped="zero_mad", outliers=[])
    scale = Fraction("0.6745")
    for ref, q in values_with_refs:
        mz = scale * abs(q - med) / mad
        if mz > thr:
            outliers.append(dict(ref=ref, value=format_fraction(q, 6)[0] if not _is_terminating_decimal(q) else format_fraction(q)[0]))
    return dict(
        method=method,
        threshold=str(threshold if threshold is not None else "3.5"),
        evaluated=len(vals),
        median=format_fraction(med, 6)[0] if not _is_terminating_decimal(med) else format_fraction(med)[0],
        mad=format_fraction(mad, 6)[0] if not _is_terminating_decimal(mad) else format_fraction(mad)[0],
        outliers=outliers,
    )


def check_string_map(mapping, label, allow_empty_key=False):
    require(isinstance(mapping, dict), f"expected object mapping for {label}")
    for k, v in mapping.items():
        require(isinstance(k, str) and (allow_empty_key or k), f"invalid key in {label}")
        require(isinstance(v, str) and v, f"expected non-empty string value in {label}")


def check_rule(r):
    require(isinstance(r, dict), "rule must be object")
    if "source" in r:
        require(isinstance(r["source"], str), "expected string source")
    if "precision_digits" in r:
        pd = r["precision_digits"]
        require(not isinstance(pd, bool) and isinstance(pd, int) and 0 <= pd <= 30,
                "precision_digits must be integer in 0..30")
    if "rounding" in r:
        require(isinstance(r["rounding"], str) and r["rounding"] in ROUNDING_MODES,
                "invalid rounding mode")
    if "value_mode" in r:
        require(r["value_mode"] in ("scalar", "scientific"), "invalid value_mode")
    if "distribution_qc" in r:
        dq = r["distribution_qc"]
        require(isinstance(dq, dict) and set(dq) <= {"method", "threshold"}
                and dq.get("method") in ("iqr", "mad"), "invalid distribution_qc")
        if "threshold" in dq:
            require(parse_rational(dq["threshold"]) > 0, "distribution_qc threshold must be positive")
    if "units" in r:
        require(isinstance(r.get("target"), str) and r["target"]
                and isinstance(r["units"], dict) and r["units"],
                "target and conversion factors required")
        micro = bool(r.get("micro_alias", False))
        allow_neg = r.get("value_mode") == "scientific"
        for u, factor in r["units"].items():
            require(isinstance(u, str) and u, "invalid unit key")
            parse_unit_spec(factor, allow_negative=allow_neg)
        tgt_key = apply_micro_alias(r["target"]) if micro else r["target"]
        for u, factor in r["units"].items():
            uk = apply_micro_alias(u) if micro else u
            if uk == tgt_key:
                sp = parse_unit_spec(factor, allow_negative=allow_neg)
                require(sp["factor"] == 1 and sp["pre_offset"] == 0 and sp["offset"] == 0,
                        "target factor must be identity (1, zero offsets)")
    if "invalid_units" in r:
        invalid = r["invalid_units"]
        require("units" in r and "target" in r and isinstance(invalid, list)
                and all(isinstance(v, str) and v for v in invalid)
                and not set(invalid).intersection(r["units"]) and r["target"] not in invalid,
                "invalid_units must be distinct from conversion units")
    bounds = {k: parse_rational(r[k]) for k in ("min", "max") if k in r}
    if len(bounds) == 2:
        require(bounds["min"] <= bounds["max"], "inverted QC bounds")
    if "missing" in r:
        check_string_map(r["missing"], "missing", allow_empty_key=True)


def _validate_input_options(opts, field_names):
    require(isinstance(opts, dict), "input_options must be object")
    require(not set(opts) - INPUT_OPTION_KEYS, "unknown input_options key")
    if "skip_rows" in opts:
        require(not isinstance(opts["skip_rows"], bool) and isinstance(opts["skip_rows"], int) and opts["skip_rows"] >= 0,
                "invalid skip_rows")
    if "header_row" in opts:
        require(not isinstance(opts["header_row"], bool) and isinstance(opts["header_row"], int) and opts["header_row"] >= 1,
                "invalid header_row")
        require("skip_rows" not in opts, "specify skip_rows or header_row, not both")
    if "combine_header_rows" in opts:
        chr_ = opts["combine_header_rows"]
        require(isinstance(chr_, list) and len(chr_) >= 2
                and all(not isinstance(x, bool) and isinstance(x, int) and x >= 1 for x in chr_)
                and chr_ == sorted(set(chr_)), "invalid combine_header_rows")
        require("header_row" not in opts and "skip_rows" not in opts,
                "combine_header_rows cannot combine with header_row/skip_rows")
    if "header_join_sep" in opts:
        require(isinstance(opts["header_join_sep"], str), "invalid header_join_sep")
    if "units_row" in opts:
        require(not isinstance(opts["units_row"], bool) and isinstance(opts["units_row"], int) and opts["units_row"] >= 1,
                "invalid units_row")
    for b in ("skip_blank_rows", "parse_excel_serial", "warn_mojibake"):
        require(isinstance(opts.get(b, False), bool), f"expected boolean {b}")
    if "comment_prefix" in opts:
        require(isinstance(opts["comment_prefix"], str) and opts["comment_prefix"], "invalid comment_prefix")
    if "footer_patterns" in opts:
        fps = opts["footer_patterns"]
        require(isinstance(fps, list) and all(isinstance(p, str) and p for p in fps), "invalid footer_patterns")
        for p in fps:
            try:
                re.compile(p)
            except re.error as err:
                raise ValueError(f"invalid footer regex {p!r}: {err}") from err
    if "column_renames" in opts:
        cr = opts["column_renames"]
        check_string_map(cr, "column_renames", allow_empty_key=False)
        require(len(set(cr.values())) == len(cr), "duplicate target names in column_renames")
    if "extra_columns" in opts:
        require(opts["extra_columns"] in ("error", "drop_with_audit"), "invalid extra_columns mode")
    if "max_field_size" in opts:
        mf = opts["max_field_size"]
        require(not isinstance(mf, bool) and isinstance(mf, int) and mf >= 1024, "invalid max_field_size")
    if "input_format" in opts:
        require(opts["input_format"] in ("auto", "csv", "tsv", "json", "jsonl", "xlsx"), "invalid input_format")
    if "sheet_name" in opts:
        require(isinstance(opts["sheet_name"], str) and opts["sheet_name"], "invalid sheet_name")
    if "sheet_index" in opts:
        si = opts["sheet_index"]
        require(not isinstance(si, bool) and isinstance(si, int) and si >= 0, "invalid sheet_index")
        require("sheet_name" not in opts, "specify sheet_name or sheet_index, not both")
    if "json_records_path" in opts:
        require(isinstance(opts["json_records_path"], str) and opts["json_records_path"], "invalid json_records_path")
    if "excel_epoch" in opts:
        require(opts["excel_epoch"] in ("auto", "1900", "1904"), "invalid excel_epoch")


def _validate_dup_policy(pol, fields, keys):
    require(isinstance(pol, dict), "duplicate_policy must be object")
    require(not set(pol) - DUP_POLICY_KEYS, "unknown duplicate_policy key")
    if "key_columns" in pol:
        kc = pol["key_columns"]
        require(isinstance(kc, list) and kc and all(isinstance(k, str) and k in fields for k in kc)
                and len(set(kc)) == len(kc), "invalid duplicate_policy.key_columns")
    action = pol.get("action", "quarantine_conflicts")
    require(action in ("quarantine_conflicts", "deduplicate", "flag_only"), "invalid duplicate_policy.action")
    tb = pol.get("tie_breaker", "keep_most_complete")
    require(tb in ("keep_most_complete", "keep_latest_timestamp", "keep_earliest_timestamp",
                   "keep_first", "keep_last", "flag_conflict"), "invalid duplicate_policy.tie_breaker")
    if tb in ("keep_latest_timestamp", "keep_earliest_timestamp"):
        tc = pol.get("timestamp_column")
        require(isinstance(tc, str) and tc in fields, "timestamp_column required for timestamp tie_breaker")
    require(pol.get("on_conflict", "apply_tie_breaker") in ("apply_tie_breaker", "keep_all_and_flag", "quarantine"),
            "invalid duplicate_policy.on_conflict")
    require(isinstance(pol.get("sort_output", False), bool), "expected boolean sort_output")


def validate(cfg):
    require(isinstance(cfg, dict), "config must be a JSON object")
    require(not set(cfg) - TOP_CONFIG_KEYS, "unknown config key")
    require("keys" in cfg and "fields" in cfg, "keys and fields required")
    if "encoding" in cfg:
        enc = cfg["encoding"]
        require(isinstance(enc, str) and enc, "invalid encoding")
        if enc != "auto":
            try:
                codecs.lookup(enc)
            except LookupError as err:
                raise ValueError(f"unknown encoding: {enc}") from err
    if "delimiter" in cfg:
        sep = cfg["delimiter"]
        require(isinstance(sep, str) and len(sep) == 1 and sep not in ("\r", "\n", '"'),
                "invalid delimiter")
    if "source" in cfg:
        require(isinstance(cfg["source"], str), "expected string source")
    mapping = cfg.get("status_values", {})
    require(isinstance(mapping, dict) and set(mapping) <= {"partial", "complete"}
            and all(isinstance(v, str) and v for v in mapping.values())
            and len(set(mapping.values())) == len(mapping), "invalid status_values")
    fields, keys = cfg["fields"], cfg["keys"]
    require(isinstance(fields, dict) and fields and all(isinstance(k, str) and k for k in fields),
            "invalid or missing fields")
    require(isinstance(keys, list) and keys and all(isinstance(k, str) and k for k in keys)
            and len(set(keys)) == len(keys) and set(keys) <= fields.keys(),
            "invalid or missing keys")
    if "input_options" in cfg:
        _validate_input_options(cfg["input_options"], fields)
    if "duplicate_policy" in cfg:
        _validate_dup_policy(cfg["duplicate_policy"], fields, keys)
    if "output_column_order" in cfg:
        oco = cfg["output_column_order"]
        require(isinstance(oco, list) and len(oco) == len(fields) and set(oco) == set(fields),
                "output_column_order must match fields exactly")
    targets = set()
    for name, rule in fields.items():
        require(isinstance(rule, dict), "rule must be object: " + name)
        kind = rule.get("type")
        require(isinstance(kind, str) and kind in ("text", "id", "date", "datetime", "number"),
                "unknown type: " + name)
        extra = set(NUMERIC_RULE_KEYS) | {"by", "metrics", "unit_field", "decimal_comma"} if kind == "number" else set()
        if kind in ("date", "datetime"):
            extra |= DATE_RULE_KEYS
            has_fmt = isinstance(rule.get("format"), str) and rule["format"]
            has_fmts = isinstance(rule.get("input_formats"), list) and rule["input_formats"]
            require(has_fmt or has_fmts, "date format missing")
            if "input_formats" in rule:
                require(isinstance(rule["input_formats"], list) and rule["input_formats"]
                        and all(isinstance(f, str) and f for f in rule["input_formats"]),
                        "invalid input_formats")
            if kind == "date":
                for f in ([rule["format"]] if has_fmt else []) + (rule.get("input_formats") or []):
                    require(bool(YEAR_TOKEN_RE.search(f)), f"date format missing year token: {f!r}")
            if "target_format" in rule:
                require(isinstance(rule["target_format"], str) and rule["target_format"], "invalid target_format")
            if "excel_epoch" in rule:
                require(rule["excel_epoch"] in ("1900", "1904"), "invalid excel_epoch")
        require(not set(rule) - BASIC_RULE_KEYS - extra, "unknown rule for " + name)
        if "source" in rule:
            require(isinstance(rule["source"], str), "expected string source")
        if "map" in rule:
            check_string_map(rule["map"], f"{name}.map", allow_empty_key=False)
        if "missing" in rule:
            check_string_map(rule["missing"], f"{name}.missing", allow_empty_key=True)
        for option in (
            "trim", "casefold", "required", "decimal_comma", "strip_invisible",
            "excel_errors", "normalize_minus", "thousands_comma", "parse_scientific_unicode",
            "extract_inline_unit", "keep_unit_suffix", "micro_alias", "parse_excel_serial",
        ):
            require(isinstance(rule.get(option, False), bool), "expected boolean " + option)
        require(isinstance(rule.get("update_unit_field", True), bool), "expected boolean update_unit_field")
        require(isinstance(rule.get("allow_zero", True), bool), "expected boolean allow_zero")
        efc = rule.get("emit_flag_column", False)
        require(isinstance(efc, bool) or (isinstance(efc, str) and bool(efc)), "invalid emit_flag_column")
        require(rule.get("qc_action", "quarantine") in ("quarantine", "flag_only", "nullify_with_audit"),
                "invalid qc_action")
        if rule.get("thousands_comma") and rule.get("decimal_comma"):
            raise ValueError(f"{name}: thousands_comma and decimal_comma are mutually exclusive")
        if kind != "number":
            continue
        by, unit = rule.get("by"), rule.get("unit_field")
        if unit is not None:
            require(isinstance(unit, str) and unit in fields
                    and fields[unit]["type"] == "text" and unit not in keys and unit not in targets,
                    "use a distinct text unit column outside the key")
            targets.add(unit)
        if by is not None:
            require(isinstance(by, str) and by in fields
                    and fields[by]["type"] in ("text", "id")
                    and isinstance(rule.get("metrics"), dict) and rule["metrics"]
                    and by != unit, "expected metric dictionary")
        else:
            require("metrics" not in rule, "by required")
        metric_entries = rule["metrics"].items() if by is not None else [("<default>", {})]
        for metric_key, sub in metric_entries:
            require(isinstance(metric_key, str) and isinstance(sub, dict), "metric rule must be object")
            require(not set(sub) - NUMERIC_RULE_KEYS, "unknown metric option")
            merged = dict(rule, **sub)
            if "missing" in rule and "missing" in sub:
                check_string_map(sub["missing"], f"{name}.metrics.{metric_key}.missing", allow_empty_key=True)
                merged["missing"] = dict(rule["missing"], **sub["missing"])
            has_units = "units" in merged
            has_target = "target" in merged
            require(has_units == has_target, "unit rule incomplete")
            if unit and not has_units:
                raise ValueError("unit rule incomplete")
            has_units_row = bool(cfg.get("input_options", {}).get("units_row"))
            has_unit_source = bool(unit or merged.get("extract_inline_unit") or merged.get("source_unit") or has_units_row)
            if not has_unit_source and has_units:
                # Preserve strict v0.3 check when units specified without unit_field / inline / source_unit / units_row.
                require(False, "unit rule incomplete")
            if not has_unit_source:
                require("invalid_units" not in merged, "unit_field required for invalid_units")
            check_rule(merged)
            if unit and fields[unit].get("casefold", False):
                units_dict = merged.get("units", {})
                inv_set = set(merged.get("invalid_units", []))
                all_u = set(units_dict) | inv_set | ({merged["target"]} if "target" in merged else set())
                seen_cf = {}
                for u in sorted(all_u):
                    cf = u.casefold()
                    role = ("invalid", None) if u in inv_set else (
                        ("unit", parse_unit_spec(units_dict[u], allow_negative=(merged.get("value_mode") == "scientific")))
                        if u in units_dict else ("target", None)
                    )
                    if cf in seen_cf:
                        prev_u, prev_role = seen_cf[cf]
                        # Allow pure micro-sign alias (µ <-> μ) with identical spec, or target vs identity unit (e.g. mg/L vs mg/l).
                        same_spec = (role[0] == prev_role[0] == "unit"
                                     and role[1]["factor"] == prev_role[1]["factor"]
                                     and role[1]["pre_offset"] == prev_role[1]["pre_offset"]
                                     and role[1]["offset"] == prev_role[1]["offset"])
                        micro_only = (apply_micro_alias(u).casefold() == apply_micro_alias(prev_u).casefold()
                                      and ("\u00b5" in u or "\u00b5" in prev_u))
                        target_identity = (
                            {role[0], prev_role[0]} == {"target", "unit"}
                            and ((role[0] == "unit" and role[1]["factor"] == 1 and not role[1]["is_affine"])
                                 or (prev_role[0] == "unit" and prev_role[1]["factor"] == 1 and not prev_role[1]["is_affine"]))
                        )
                        require((same_spec and micro_only) or target_identity,
                                f"casefold on unit_field {unit!r} causes unit key collision: {prev_u!r} vs {u!r}")
                    seen_cf[cf] = (u, role)
                si_case_sensitive = {
                    "M", "mM", "μM", "µM", "nM", "pM", "fM",
                    "MPa", "mPa", "mS", "MS", "S", "pS", "nS",
                    "MA", "mA", "PA", "pA", "MW", "mW", "MJ", "mJ",
                    "MN", "mN", "MV", "mV", "MT", "mT", "MF", "mF", "K", "mK",
                }
                clash = sorted(u for u in all_u if u in si_case_sensitive)
                require(not clash,
                        f"casefold forbidden on unit_field {unit!r} for case-sensitive SI unit(s) {clash}")
    require(not targets.intersection(r.get("by") for r in fields.values()), "unit used as metric")


def check_unit(name, r, values, issues, allow_blank, unit_override=None, units_row_val=None):
    """Validate unit value against conversion table / invalid_units.

    Preserves v0.3 invariant: when allow_blank is True (missing/invalid/excel_error value),
    never convert and never overwrite issues[name], but still flag non-empty invalid/unknown units.
    """
    unit = r.get("unit_field")
    micro = bool(r.get("micro_alias", False))
    norm = apply_micro_alias if micro else (lambda x: x)
    unit_map = {norm(u): parse_unit_spec(sp, allow_negative=(r.get("value_mode") == "scientific"))
                for u, sp in r["units"].items()}
    invalid_set = {norm(u) for u in r.get("invalid_units", [])}

    raw_u = unit_override
    if raw_u is None and unit:
        raw_u = values[unit]
    elif raw_u is None and units_row_val:
        raw_u = units_row_val
    elif raw_u is None and r.get("source_unit"):
        raw_u = r["source_unit"]

    if raw_u is None:
        raw_u = ""
    uval = norm(raw_u)

    if uval in invalid_set:
        if not allow_blank:
            values[name] = ""
            issues[name] = "invalid_unit"
        if unit:
            issues[unit] = "invalid_unit"
        return None, raw_u
    spec = unit_map.get(uval)
    if allow_blank:
        if unit and unit in issues:
            return None, raw_u
        if uval and spec is None:
            if unit:
                issues[unit] = "unknown_unit"
            else:
                issues.setdefault(name + "_unit", "unknown_unit")
        return None, raw_u
    if spec is None or (unit and unit_override is None and unit in issues):
        values[name] = ""
        issues[name] = "unknown_unit"
        if unit:
            issues.setdefault(unit, "unknown_unit")
        return None, raw_u
    return spec, raw_u


def _merge_metric_rule(base_rule, sub_rule):
    merged = dict(base_rule, **sub_rule)
    if "missing" in base_rule and "missing" in sub_rule:
        merged["missing"] = dict(base_rule["missing"], **sub_rule["missing"])
    return merged


def normalize(raw, fields, units_row_values=None, default_excel_epoch="1900"):
    values, issues, actions, meta = {}, {}, defaultdict(list), {}
    units_row_values = units_row_values or {}

    def flag(name, reason):
        values[name] = ""
        issues[name] = reason

    for name, r in fields.items():
        s = raw[name]
        if r.get("strip_invisible") and INVISIBLE_RE.search(s):
            s = INVISIBLE_RE.sub("", s)
            actions[name].append("strip_invisible")
        if r.get("trim", True) and s != s.strip():
            s = s.strip()
            actions[name].append("trim")
        if not s:
            flag(name, "missing:" + r.get("missing", {}).get("", "blank"))
            continue
        if r.get("excel_errors") and s.upper() in EXCEL_ERRORS:
            flag(name, "excel_error:" + s.lower())
            continue
        if r["type"] != "number" and s in r.get("missing", {}):
            flag(name, "missing:" + r["missing"][s])
            continue
        if s in r.get("map", {}):
            s = r["map"][s]
            actions[name].append("map")
            if r["type"] != "number" and s in r.get("missing", {}):
                flag(name, "missing:" + r["missing"][s])
                continue
        if r.get("casefold") and s != s.casefold():
            s = s.casefold()
            actions[name].append("casefold")
        if r["type"] in ("date", "datetime"):
            fmts = r.get("input_formats") or [r["format"]]
            try:
                s = parse_date_value(
                    s,
                    input_formats=fmts,
                    target_format=r.get("target_format"),
                    is_datetime=(r["type"] == "datetime"),
                    parse_excel_serial=bool(r.get("parse_excel_serial", False)),
                    excel_epoch=r.get("excel_epoch") or default_excel_epoch,
                )
                actions[name].append("iso8601")
            except (ValueError, OverflowError):
                flag(name, "invalid_date")
                continue
        values[name] = s

    for name, r in fields.items():
        if r["type"] != "number":
            continue
        if "by" in r:
            sub = r["metrics"].get(values[r["by"]])
            if sub is None:
                if name in issues:
                    actions[name].append(issues[name])
                flag(name, "unknown_metric")
                continue
            r = _merge_metric_rule(r, sub)
        s = values[name]
        if s and r.get("missing") and s in r["missing"]:
            flag(name, "missing:" + r["missing"][s])
            if "units" in r:
                check_unit(name, r, values, issues, allow_blank=True, units_row_val=units_row_values.get(name))
            continue
        if not s:
            if "units" in r:
                check_unit(name, r, values, issues, allow_blank=True, units_row_val=units_row_values.get(name))
            continue
        # Handle Unicode-minus sentinel (e.g., "−999" with missing: {"-999": "sentinel"}).
        if r.get("normalize_minus") and s[0] in ("\u2212", "\uff0d"):
            s_minus = "-" + s[1:]
            if r.get("missing") and s_minus in r["missing"]:
                actions[name].append("normalize_minus")
                flag(name, "missing:" + r["missing"][s_minus])
                if "units" in r:
                    check_unit(name, r, values, issues, allow_blank=True, units_row_val=units_row_values.get(name))
                continue

        vmode = r.get("value_mode", "scalar")
        unit_col = r.get("unit_field")
        micro = bool(r.get("micro_alias", False))
        norm_u = apply_micro_alias if micro else (lambda x: x)
        inline_u = None
        body = s
        if r.get("extract_inline_unit") and "units" in r:
            known_u = {norm_u(u) for u in r["units"]} | {norm_u(r["target"])} | {norm_u(u) for u in r.get("invalid_units", [])}
            body, inline_u = _extract_inline_unit(s, known_u, micro_alias=micro)
            if inline_u is not None:
                meta.setdefault(name, {})["inline_unit"] = inline_u
            if inline_u is not None and unit_col and values[unit_col]:
                if norm_u(inline_u) != norm_u(values[unit_col]):
                    values[name] = ""
                    issues[name] = "unit_conflict"
                    meta[name] = dict(inline_unit=inline_u, unit_field_value=values[unit_col])
                    continue

        if vmode == "scientific":
            try:
                expr = _parse_expr(
                    body,
                    normalize_minus=bool(r.get("normalize_minus", False)),
                    thousands_comma=bool(r.get("thousands_comma", False)),
                    decimal_comma=bool(r.get("decimal_comma", False)),
                    parse_scientific_unicode=bool(r.get("parse_scientific_unicode", False)),
                )
            except ValueError:
                flag(name, "invalid_number")
                if "units" in r:
                    check_unit(name, r, values, issues, allow_blank=True,
                               unit_override=inline_u, units_row_val=units_row_values.get(name))
                continue
            actions[name].extend(expr["actions"])
            if expr["category"]:
                meta.setdefault(name, {})["category"] = expr["category"]
            if expr["kind"] == "interval" and expr["values"][0] > expr["values"][1]:
                actions[name].append("candidate:" + body)
                flag(name, "invalid_interval")
                continue
            # Unit conversion
            converted_expr = expr
            if "units" in r:
                spec, used_u = check_unit(
                    name, r, values, issues, allow_blank=False,
                    unit_override=inline_u, units_row_val=units_row_values.get(name),
                )
                if spec is None:
                    continue
                if expr["kind"] == "uncertainty":
                    cvals = [apply_unit_spec(expr["values"][0], spec, False),
                             apply_unit_spec(expr["values"][1], spec, True)]
                elif expr["kind"] == "interval":
                    lo = apply_unit_spec(expr["values"][0], spec, False)
                    hi = apply_unit_spec(expr["values"][1], spec, False)
                    cvals = [hi, lo] if spec["factor"] < 0 else [lo, hi]
                else:
                    cvals = [apply_unit_spec(expr["values"][0], spec, False)]
                converted_expr = dict(expr, values=cvals)
                if norm_u(used_u) != norm_u(r["target"]):
                    actions[name].append("convert:" + spec["label"])
                    if unit_col and r.get("update_unit_field", True):
                        actions[unit_col].append("convert_to:" + r["target"])
                        values[unit_col] = r["target"]
            try:
                formatted = _format_expr(
                    converted_expr,
                    precision_digits=r.get("precision_digits"),
                    rounding=r.get("rounding", "ROUND_HALF_UP"),
                )
            except (Inexact, DecimalException, ValueError) as err:
                raise ValueError(f"{name}: exact conversion formatting failed: {err}") from err
            if r.get("keep_unit_suffix") and "target" in r:
                formatted = f"{formatted} {r['target']}"
            values[name] = formatted
            if formatted != s:
                actions[name].append("canonical_decimal")
            if converted_expr["kind"] == "scalar" and converted_expr["values"][0] == 0 and not r.get("allow_zero", True):
                if r.get("qc_action", "quarantine") == "nullify_with_audit":
                    actions[name].append("candidate:" + formatted)
                    flag(name, "zero_not_allowed")
                else:
                    issues[name] = "zero_not_allowed"
                    if r.get("qc_action", "quarantine") == "quarantine":
                        actions[name].append("candidate:" + formatted)
                        values[name] = ""
                continue
            out_bound = None
            if "min" in r:
                mn = parse_rational(r["min"])
                if converted_expr["kind"] == "interval":
                    if converted_expr["values"][0] < mn:
                        out_bound = "out_of_range:min"
                elif converted_expr["values"][0] < mn:
                    out_bound = "out_of_range:min"
            if out_bound is None and "max" in r:
                mx = parse_rational(r["max"])
                if converted_expr["kind"] == "interval":
                    if converted_expr["values"][1] > mx:
                        out_bound = "out_of_range:max"
                elif converted_expr["values"][0] > mx:
                    out_bound = "out_of_range:max"
            if out_bound:
                actions[name].append("candidate:" + values[name])
                if r.get("qc_action", "quarantine") == "flag_only":
                    issues[name] = out_bound
                else:
                    flag(name, out_bound)
            continue

        # Classic strict scalar path (v0.3 compatible + opt-in numeric preprocessors & precision_digits)
        try:
            tok, p_acts = _preprocess_numeric_token(
                body,
                normalize_minus=bool(r.get("normalize_minus", False)),
                thousands_comma=bool(r.get("thousands_comma", False)),
                decimal_comma=bool(r.get("decimal_comma", False)),
                parse_scientific_unicode=bool(r.get("parse_scientific_unicode", False)),
            )
            x_q = Fraction(decimal(tok))
            actions[name].extend(p_acts)
        except ValueError:
            flag(name, "invalid_number")
            if "units" in r:
                check_unit(name, r, values, issues, allow_blank=True,
                           unit_override=inline_u, units_row_val=units_row_values.get(name))
            continue

        if "units" in r:
            spec, used_u = check_unit(
                name, r, values, issues, allow_blank=False,
                unit_override=inline_u, units_row_val=units_row_values.get(name),
            )
            if spec is None:
                continue
            try:
                x_q = apply_unit_spec(x_q, spec, is_delta=False)
                converted, out_d = format_fraction(
                    x_q,
                    precision_digits=r.get("precision_digits"),
                    rounding=r.get("rounding", "ROUND_HALF_UP"),
                )
            except (Inexact, DecimalException, ValueError) as err:
                raise ValueError(
                    f"{name}: exact decimal conversion failed for unit {used_u!r} "
                    f"(factor {spec['label']}): {err}"
                ) from err
            if norm_u(used_u) != norm_u(r["target"]):
                tag = "multiply:" + spec["label"] if not spec["is_affine"] else "convert:" + spec["label"]
                actions[name].append(tag)
                if unit_col and r.get("update_unit_field", True):
                    actions[unit_col].append("convert_to:" + r["target"])
                    values[unit_col] = r["target"]
            values[name] = converted
        else:
            converted, out_d = format_fraction(
                x_q,
                precision_digits=r.get("precision_digits"),
                rounding=r.get("rounding", "ROUND_HALF_UP"),
            )
            values[name] = converted

        if values[name] != tok:
            actions[name].append("canonical_decimal")
        if x_q == 0 and not r.get("allow_zero", True):
            actions[name].append("candidate:" + values[name])
            if r.get("qc_action", "quarantine") == "flag_only":
                issues[name] = "zero_not_allowed"
            else:
                flag(name, "zero_not_allowed")
            continue
        for bound in ("min", "max"):
            if bound in r and (x_q < parse_rational(r[bound]) if bound == "min" else x_q > parse_rational(r[bound])):
                actions[name].append("candidate:" + values[name])
                if r.get("qc_action", "quarantine") == "flag_only":
                    issues[name] = "out_of_range:" + bound
                else:
                    flag(name, "out_of_range:" + bound)
                break
    return values, issues, dict(actions), meta


def _has_blocking_issue(row, fields):
    for name, issue in row["issues"].items():
        if issue.startswith("missing:") and not fields[name].get("required"):
            continue
        if fields.get(name, {}).get("qc_action") in ("flag_only", "nullify_with_audit"):
            if not issue.startswith(("unit_conflict",)):
                continue
        return True
    return False


def _completeness_score(row, fields):
    score = 0
    for name, val in row["values"].items():
        if val and (name not in row["issues"] or row["issues"][name].startswith("missing:")):
            if name not in row["issues"]:
                score += 1
    return score


def _canonical_row_tie(row):
    return dump(dict(values=row["values"], issues=row["issues"]))


def _pick_winner(group, policy, fields):
    tb = policy.get("tie_breaker", "keep_most_complete")
    if tb == "keep_first":
        return group[0]
    if tb == "keep_last":
        return group[-1]
    if tb in ("keep_latest_timestamp", "keep_earliest_timestamp"):
        tc = policy["timestamp_column"]
        reverse = (tb == "keep_latest_timestamp")
        def key_fn(r):
            ts = r["values"].get(tc, "")
            has_ts = 1 if ts else 0
            # Order-invariant: timestamp -> completeness -> canonical row dump
            return (has_ts, ts, _completeness_score(r, fields), _canonical_row_tie(r))
        return max(group, key=key_fn) if reverse else min(
            group, key=lambda r: (0 if r["values"].get(tc, "") else 1, r["values"].get(tc, ""), -_completeness_score(r, fields), _canonical_row_tie(r))
        )
    # keep_most_complete (order-invariant)
    return max(group, key=lambda r: (_completeness_score(r, fields), _canonical_row_tie(r)))


def deduplicate_rows(rows, keys, policy=None, fields=None):
    """Public library helper: classify & deduplicate rows with optional order-invariant tie-breakers."""
    policy = policy or {}
    fields = fields or {}
    action = policy.get("action", "quarantine_conflicts")
    key_cols = policy.get("key_columns") or keys
    groups = defaultdict(list)
    for row in rows:
        key = tuple(row["values"][k] for k in key_cols)
        if not all(key) or any(k in row["issues"] for k in key_cols):
            row["status"] = "invalid_key"
        else:
            groups[key].append(row)

    duplicates = []
    conflicts_detail = []
    for key, group in groups.items():
        first = group[0]
        if len(group) == 1:
            first["status"] = "review" if _has_blocking_issue(first, fields) else "kept"
            continue
        is_conflict = any(
            r["values"] != first["values"]
            or r["issues"] != first["issues"]
            or any(r["raw"][k] != first["raw"][k] for k in r["issues"])
            for r in group
        )
        duplicates.append(dict(key=key, conflict=is_conflict, rows=[r["ref"] for r in group]))
        if not is_conflict:
            for r in group[1:]:
                r.update(status="duplicate", duplicate_of=first["ref"])
            first["status"] = "review" if _has_blocking_issue(first, fields) else "kept"
            continue
        if action == "flag_only" or policy.get("on_conflict") == "keep_all_and_flag":
            for r in group:
                r["status"] = "review" if _has_blocking_issue(r, fields) else "kept"
                r.setdefault("flags", []).append("duplicate_conflict")
            conflicts_detail.append(dict(key=key, resolution="keep_all_and_flag", rows=[r["ref"] for r in group]))
            continue
        if action == "deduplicate" and policy.get("on_conflict", "apply_tie_breaker") == "apply_tie_breaker" and policy.get("tie_breaker") != "flag_conflict":
            winner = _pick_winner(group, policy, fields)
            differing = sorted({
                k for k in winner["values"]
                if len({r["values"][k] for r in group}) > 1
            })
            for r in group:
                if r is winner:
                    r["status"] = "review" if _has_blocking_issue(r, fields) else "kept"
                else:
                    r.update(status="duplicate", duplicate_of=winner["ref"])
            conflicts_detail.append(dict(
                key=key,
                resolution=policy.get("tie_breaker", "keep_most_complete"),
                winner_ref=winner["ref"],
                loser_refs=[r["ref"] for r in group if r is not winner],
                differing_fields=differing,
            ))
            continue
        for r in group:
            r["status"] = "conflict"
    return duplicates, conflicts_detail


def classify(rows, cfg):
    return deduplicate_rows(rows, cfg["keys"], cfg.get("duplicate_policy"), cfg["fields"])


def profile(rows, names):
    result = {}
    for name in names:
        issues = Counter(r["issues"][name] for r in rows if name in r["issues"])
        missing = sum(v for k, v in issues.items() if k.startswith("missing:"))
        result[name] = dict(
            issues=issues,
            missing=missing,
            missing_rate=missing / len(rows) if rows else None,
            blank=sum(not r["values"][name] for r in rows),
            changed=sum(r["raw"][name] != r["values"][name] for r in rows),
            actions=Counter(a.split(":")[0] for r in rows for a in r["actions"].get(name, [])),
        )
    return result


def formula_risk_cells(rows, fields):
    """Advisory detection of spreadsheet formula-like prefixes in kept text/id cells."""
    risks = []
    for row in rows:
        for name, rule in fields.items():
            if rule["type"] not in ("text", "id"):
                continue
            val = row["values"][name]
            if not val:
                continue
            stripped = val.lstrip(" \t\r")
            if val[0] in ("=", "@", "\t", "\r") or (stripped and stripped[0] in ("=", "@")) or FORMULA_PREFIX_RE.match(stripped):
                risks.append(dict(ref=row["ref"], field=name, prefix=val[0]))
    return risks


def unresolved_items(rows, sources, cfg):
    decisions = []
    pending = [dict(ref=s["snapshot"], reason="empty_table") for s in sources if not s["rows"]]
    number_fields = [(name, rule) for name, rule in cfg["fields"].items() if rule["type"] == "number"]
    for row in rows:
        if row["status"] == "conflict":
            pending.append(dict(ref=row["ref"], reason="conflicting_key",
                                key={k: row["values"][k] for k in cfg["keys"]}))
        for name, rule in number_fields:
            if "by" in rule and row["issues"].get(name) == "unknown_metric":
                if row["status"] != "duplicate":
                    field = rule["by"]
                    pending.append(dict(ref=row["ref"], reason="unknown_metric", field=name,
                                        metric_field=field, raw_metric=row["raw"][field]))
                continue
            sub = rule.get("metrics", {}).get(row["values"].get(rule.get("by")), {})
            effective = _merge_metric_rule(rule, sub)
            unit_field = effective.get("unit_field")
            num_issue = row["issues"].get(name)
            if num_issue == "unit_conflict":
                item = dict(
                    ref=row["ref"], field=name, unit_field=unit_field,
                    raw_unit=row["raw"][unit_field] if unit_field else "",
                    normalized_unit=row["values"][unit_field] if unit_field else "",
                    target=effective.get("target"), action="quarantine", unresolved=True,
                    reason="unit_conflict", basis="inline_vs_unit_field_disagree",
                    source=effective.get("source", cfg.get("source")),
                )
                decisions.append(item)
                if row["status"] != "duplicate":
                    pending.append(dict(item, needed="resolve conflicting inline vs unit column"))
                continue
            if not unit_field:
                if num_issue in ("unknown_unit", "invalid_unit") and "units" in effective:
                    final = num_issue == "invalid_unit"
                    inline_u = row.get("meta", {}).get(name, {}).get("inline_unit")
                    item = dict(
                        ref=row["ref"], field=name, unit_field=None,
                        raw_unit=inline_u if inline_u is not None else row["raw"][name],
                        normalized_unit="",
                        target=effective["target"], action="quarantine", unresolved=not final,
                        reason=num_issue,
                        basis="explicit_invalid_units" if final else "no_conversion_rule",
                        source=effective.get("source", cfg.get("source")),
                    )
                    decisions.append(item)
                    if not final and row["status"] != "duplicate":
                        pending.append(dict(item, allowed_units=sorted(effective["units"]),
                                            needed="documented conversion or explicit final exclusion"))
                continue
            unit_issue = num_issue if num_issue in ("unknown_unit", "invalid_unit") else (
                row["issues"].get(unit_field)
                if row["issues"].get(unit_field) in ("unknown_unit", "invalid_unit") else None
            )
            if not unit_issue:
                continue
            final = unit_issue == "invalid_unit"
            item = dict(
                ref=row["ref"], field=name, unit_field=unit_field,
                raw_unit=row["raw"][unit_field],
                normalized_unit=row["values"][unit_field],
                target=effective["target"],
                action="quarantine" if row["status"] != "kept" else "flag_only",
                unresolved=not final, reason=unit_issue,
                basis="explicit_invalid_units" if final else "no_conversion_rule",
                source=effective.get("source", cfg.get("source")),
            )
            decisions.append(item)
            if not final and row["status"] != "duplicate":
                pending.append(dict(item, allowed_units=sorted(effective["units"]),
                                    needed="documented conversion or explicit final exclusion"))
    return pending, decisions


def contract_status_enum(contract):
    if not isinstance(contract, dict):
        return None
    props = contract.get("properties", contract)
    if not isinstance(props, dict):
        return None
    options = props.get("status")
    if isinstance(options, dict):
        options = options.get("enum")
    if not isinstance(options, list) or not all(isinstance(v, str) for v in options):
        return None
    return options


def status_literal(contract, partial, mapping):
    options = contract_status_enum(contract)
    if options is None:
        return None
    for v in mapping.values():
        require(v in options, "status_values contradicts contract enum")
    key = "partial" if partial else "complete"
    if key in mapping:
        return mapping[key]
    labels = ({"partial", "partial_success", "partially_completed", "部分完成"} if partial else
              {"ok", "success", "complete", "completed", "succeeded", "完成", "成功"})
    matches = [v for v in options if v.casefold() in labels]
    return matches[0] if len(matches) == 1 else None


def _json_value_to_str(val):
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (dict, list)):
        return dump(val)
    return str(val)


def _read_source_table(path, data, cfg, index):
    opts = cfg.get("input_options", {})
    names = list(cfg["fields"])
    ext = path.suffix.lower()
    fmt = opts.get("input_format", "auto")
    if fmt == "auto":
        if ext in (".xlsx", ".xlsm"):
            fmt = "xlsx"
        elif ext == ".xls":
            raise ValueError(".xls binary format unsupported by stdlib; convert to .xlsx or CSV first")
        elif ext == ".json":
            fmt = "json"
        elif ext == ".jsonl":
            fmt = "jsonl"
        elif ext == ".tsv":
            fmt = "tsv"
        else:
            fmt = "csv"

    enc_audit = {}
    extra_meta = {}
    skipped_lines = []
    units_row_values = {}
    dropped_columns = []

    date_styled_serials = {}
    if fmt == "xlsx":
        raw_rows, xlsx_meta = load_xlsx_sheet(
            data,
            sheet_name=opts.get("sheet_name"),
            sheet_index=opts.get("sheet_index"),
            excel_epoch=opts.get("excel_epoch", "auto"),
        )
        date_styled_serials = xlsx_meta.pop("_date_styled_serials", {})
        snapshot = f"input{index}{ext if ext in ('.xlsx', '.xlsm') else '.xlsx'}"
        enc = "xlsx-xml"
        sep = ""
        extra_meta["xlsx_audit"] = xlsx_meta
        records = raw_rows
    elif fmt in ("json", "jsonl"):
        enc_cfg = cfg.get("encoding", "utf-8-sig")
        if enc_cfg == "auto":
            enc, det = detect_encoding(data)
            enc_audit = det
        else:
            enc = enc_cfg
        decoded = data.decode(enc)
        enc_audit.update(audit_decoded_text(decoded, enc))
        require(enc_audit["nul_count"] == 0 and enc_audit["replacement_char_count"] == 0, "suspect encoding")
        snapshot = f"input{index}.{fmt}"
        sep = ""
        if fmt == "json":
            obj = json.loads(decoded, object_pairs_hook=unique, parse_float=str,
                             parse_constant=lambda x: require(False, "nonfinite JSON"))
            if opts.get("json_records_path"):
                for part in opts["json_records_path"].split("."):
                    require(isinstance(obj, dict) and part in obj, f"json_records_path segment missing: {part!r}")
                    obj = obj[part]
            require(isinstance(obj, list) and all(isinstance(r, dict) for r in obj),
                    "JSON table must be list of objects")
            raw_objs = [(i, r) for i, r in enumerate(obj, 1)]
        else:
            raw_objs = []
            for ln, line in enumerate(decoded.splitlines(), 1):
                if not line.strip():
                    if opts.get("skip_blank_rows"):
                        skipped_lines.append(dict(ref=f"{snapshot}:{ln}", reason="blank"))
                        continue
                    continue
                obj = json.loads(line, object_pairs_hook=unique, parse_float=str,
                                 parse_constant=lambda x: require(False, "nonfinite JSON"))
                require(isinstance(obj, dict), f"JSONL line {ln} must be object")
                raw_objs.append((ln, obj))
        hdr = []
        seen = set()
        for _, obj in raw_objs:
            for k in obj:
                if k not in seen:
                    seen.add(k)
                    hdr.append(k)
        records = [(0, hdr)] + [(ln, [_json_value_to_str(obj.get(k)) for k in hdr]) for ln, obj in raw_objs]
    else:
        enc_cfg = cfg.get("encoding", "utf-8-sig")
        if enc_cfg == "auto":
            enc, det = detect_encoding(data)
            enc_audit = det
        else:
            enc = enc_cfg
        sep = cfg.get("delimiter", "\t" if fmt == "tsv" else ",")
        decoded = data.decode(enc)
        if enc.lower().replace("_", "-") in ("utf-16-le", "utf-16-be") and decoded.startswith("\ufeff"):
            decoded = decoded[1:]
        enc_audit.update(audit_decoded_text(decoded, enc))
        require(enc_audit["nul_count"] == 0 and enc_audit["replacement_char_count"] == 0, "suspect encoding")
        snapshot = f"input{index}" + (".tsv" if sep == "\t" else ".csv")
        reader = csv.reader(io.StringIO(decoded, newline=""), delimiter=sep, strict=True)
        records = []
        for rec in reader:
            records.append((reader.line_num, rec))

    if not records:
        raise ValueError(f"{path}: absent, empty, duplicate or unmatched header; expected {names}")

    # Resolve header row(s)
    combine_rows = opts.get("combine_header_rows")
    units_row_num = opts.get("units_row")
    renames = opts.get("column_renames", {})
    extra_mode = opts.get("extra_columns", "error")
    footer_res = [re.compile(p) for p in opts.get("footer_patterns", [])]
    comment_prefix = opts.get("comment_prefix")
    skip_blank = bool(opts.get("skip_blank_rows", False))

    if combine_rows:
        row_by_num = {rn: rec for rn, rec in records}
        for cr in combine_rows:
            require(cr in row_by_num, f"{path}: combine_header_rows row {cr} missing")
        width = max(len(row_by_num[cr]) for cr in combine_rows)
        join_sep = opts.get("header_join_sep", " ")
        header = []
        for c in range(width):
            parts = [row_by_num[cr][c].strip() for cr in combine_rows if c < len(row_by_num[cr]) and row_by_num[cr][c].strip()]
            header.append(join_sep.join(parts))
        data_start_rn = max(combine_rows)
        for rn, rec in records:
            if rn <= data_start_rn and rn not in combine_rows:
                skipped_lines.append(dict(ref=f"{snapshot}:{rn}", reason="preamble", raw=sep.join(rec)[:120]))
    elif "header_row" in opts:
        hr = opts["header_row"]
        idx_h = next((i for i, (rn, _) in enumerate(records) if rn == hr), None)
        require(idx_h is not None, f"{path}: header_row {hr} missing")
        for rn, rec in records[:idx_h]:
            skipped_lines.append(dict(ref=f"{snapshot}:{rn}", reason="preamble", raw=sep.join(rec)[:120]))
        header = records[idx_h][1]
        data_start_rn = records[idx_h][0]
    elif "skip_rows" in opts:
        sk = opts["skip_rows"]
        require(sk < len(records), f"{path}: skip_rows exceeds row count")
        for rn, rec in records[:sk]:
            skipped_lines.append(dict(ref=f"{snapshot}:{rn}", reason="preamble", raw=sep.join(rec)[:120]))
        header = records[sk][1]
        data_start_rn = records[sk][0]
    else:
        header = records[0][1]
        data_start_rn = records[0][0]

    # Apply column_renames
    renamed_header = [renames.get(h, h) for h in header]
    require(renamed_header and all(h for h in renamed_header) and len(set(renamed_header)) == len(renamed_header),
            f"{path}: absent, empty, duplicate or unmatched header; expected {names}")
    if extra_mode == "drop_with_audit":
        keep_indices = [i for i, h in enumerate(renamed_header) if h in names]
        dropped_columns = [h for h in renamed_header if h not in names]
        kept_header = [renamed_header[i] for i in keep_indices]
        require(set(kept_header) == set(names),
                f"{path}: missing required fields after rename; expected {names}, got {kept_header}")
    else:
        require(len(renamed_header) == len(names) and set(renamed_header) == set(names),
                f"{path}: absent, empty, duplicate or unmatched header; expected {names}")
        keep_indices = list(range(len(renamed_header)))
        kept_header = renamed_header

    data_rows = []
    for rn, rec in records:
        if rn <= data_start_rn:
            continue
        if units_row_num is not None and rn == units_row_num:
            require(len(rec) == len(renamed_header), f"{path}:{rn}: units_row wrong width")
            units_row_values = {renamed_header[i]: rec[i].strip() for i in keep_indices if rec[i].strip()}
            skipped_lines.append(dict(ref=f"{snapshot}:{rn}", reason="units_row", raw=sep.join(rec)[:120]))
            continue
        if skip_blank and all(not c.strip() for c in rec):
            skipped_lines.append(dict(ref=f"{snapshot}:{rn}", reason="blank"))
            continue
        joined = (sep if sep else ",").join(rec)
        if comment_prefix and (rec[0].lstrip().startswith(comment_prefix) if rec else False):
            skipped_lines.append(dict(ref=f"{snapshot}:{rn}", reason="comment", raw=joined[:120]))
            continue
        if footer_res and any(rx.search(joined.strip()) for rx in footer_res):
            skipped_lines.append(dict(ref=f"{snapshot}:{rn}", reason="footer", raw=joined[:120]))
            continue
        if fmt == "json" or fmt == "jsonl":
            raw = {kept_header[j]: rec[keep_indices[j]] for j in range(len(keep_indices))}
        else:
            require(len(rec) == len(renamed_header), f"{path}:{rn}: wrong width")
            raw = {kept_header[j]: rec[keep_indices[j]] for j in range(len(keep_indices))}
        if fmt == "xlsx" and date_styled_serials:
            for j, orig_col in enumerate(keep_indices):
                fname = kept_header[j]
                frule = cfg["fields"][fname]
                if frule["type"] in ("date", "datetime") and frule.get("parse_excel_serial") and frule.get("excel_epoch"):
                    if (rn, orig_col) in date_styled_serials:
                        raw[fname] = date_styled_serials[(rn, orig_col)]
        ref_loc = f"{snapshot}:{extra_meta['xlsx_audit']['sheet_name']}!{rn}" if fmt == "xlsx" else f"{snapshot}:{rn}"
        data_rows.append((ref_loc, raw))

    source_epoch = (
        extra_meta["xlsx_audit"]["excel_epoch"]
        if fmt == "xlsx"
        else (opts.get("excel_epoch") if opts.get("excel_epoch") in ("1900", "1904") else "1900")
    )
    source_meta = dict(
        input=str(path), snapshot=snapshot, sha256=digest(data),
        encoding=enc, delimiter=sep, format=fmt, rows=len(data_rows),
    )
    return snapshot, source_meta, data_rows, dict(
        enc_audit=enc_audit,
        skipped_lines=skipped_lines,
        units_row_values=units_row_values,
        dropped_columns=dropped_columns,
        excel_epoch=source_epoch,
        **extra_meta,
    )


def run(args):
    rule_bytes = args.rules.read_bytes()
    cfg = load(rule_bytes, str)
    validate(cfg)
    _set_csv_limit(cfg.get("input_options", {}).get("max_field_size", DEFAULT_MAX_FIELD_SIZE))

    names = list(cfg["fields"])
    out_cols = list(cfg.get("output_column_order", names))
    case_bytes = args.case.read_bytes() if args.case else None
    case = load(case_bytes) if args.case else {}
    require(isinstance(case, dict), "case.json must be a JSON object")
    contract = case.get("output_contract")
    status_literal(contract, False, cfg.get("status_values", {}))

    rows, sources, files = [], [], {"rules.json": rule_bytes, "clean.py": Path(__file__).read_bytes()}
    if case_bytes is not None:
        files["case.json"] = case_bytes

    all_skipped, all_dropped, units_row_merged, xlsx_audits = [], [], {}, {}
    combined_enc_audit = dict(
        nul_count=0, replacement_char_count=0, embedded_bom_count=0,
        surrogate_count=0, control_char_count=0, invisible_char_count=0,
        mojibake_hits=0, per_source={},
    )

    for i, path in enumerate(args.input, 1):
        data = path.read_bytes()
        snapshot, source_meta, data_rows, info = _read_source_table(path, data, cfg, i)
        files[snapshot] = data
        sources.append(source_meta)
        all_skipped.extend(info["skipped_lines"])
        for dc in info["dropped_columns"]:
            if dc not in all_dropped:
                all_dropped.append(dc)
        units_row_merged.update(info["units_row_values"])
        if "xlsx_audit" in info:
            xlsx_audits[snapshot] = info["xlsx_audit"]
        ea = info["enc_audit"]
        if ea:
            combined_enc_audit["per_source"][snapshot] = ea
            for k in ("nul_count", "replacement_char_count", "embedded_bom_count",
                      "surrogate_count", "control_char_count", "invisible_char_count", "mojibake_hits"):
                combined_enc_audit[k] += ea.get(k, 0)
        for ref_loc, raw in data_rows:
            values, issues, actions, meta = normalize(
                raw, cfg["fields"], info["units_row_values"],
                default_excel_epoch=info.get("excel_epoch", "1900"),
            )
            rec = dict(ref=ref_loc, raw=raw, values=values, issues=issues, actions=actions)
            if meta:
                rec["meta"] = meta
            rows.append(rec)

    groups, conflict_details = classify(rows, cfg)
    kept = [r for r in rows if r["status"] == "kept"]
    review = [r for r in rows if r["status"] != "kept"]

    # Optional sort_output for order-invariant clean.csv SHA-256
    if cfg.get("duplicate_policy", {}).get("sort_output"):
        kept.sort(key=lambda r: (tuple(r["values"][k] for k in cfg["keys"]), _canonical_row_tie(r)))

    # Advisory distribution QC (never deletes, caps, or imputes)
    dist_outliers = {}
    dist_flag_refs = defaultdict(set)
    for name, rule in cfg["fields"].items():
        if rule["type"] != "number" or "distribution_qc" not in rule:
            continue
        dq = rule["distribution_qc"]
        pairs = []
        for r in kept:
            v = r["values"][name]
            if not v or (name in r["issues"] and r["issues"][name].startswith(("missing:", "excel_error:"))):
                continue
            try:
                pairs.append((r["ref"], Fraction(decimal(v))))
            except ValueError:
                continue
        res = compute_distribution_outliers(pairs, method=dq["method"], threshold=dq.get("threshold"))
        dist_outliers[name] = res["outliers"]
        for o in res["outliers"]:
            dist_flag_refs[(o["ref"], name)].add(f"outlier:{dq['method']}")

    # Optional inline QC flag columns
    flag_cols = []
    flag_col_sources = defaultdict(list)
    for name, rule in cfg["fields"].items():
        efc = rule.get("emit_flag_column", False)
        if efc:
            fc = f"{name}__qc_flag" if efc is True else efc
            require(fc not in out_cols, f"flag column collides with data column: {fc}")
            if fc not in flag_cols:
                flag_cols.append(fc)
            flag_col_sources[fc].append(name)
    csv_cols = out_cols + flag_cols

    def row_csv_values(r):
        out = dict(r["values"])
        for fc in flag_cols:
            tags = set()
            for col in flag_col_sources[fc]:
                if col in r["issues"]:
                    tags.add(r["issues"][col])
                cat = r.get("meta", {}).get(col, {}).get("category")
                if cat:
                    tags.add(cat)
                tags.update(dist_flag_refs.get((r["ref"], col), ()))
            if r.get("flags"):
                tags.update(r["flags"])
            out[fc] = ";".join(sorted(tags))
        return out

    counts = Counter(r["status"] for r in rows)
    pending, decisions = unresolved_items(rows, sources, cfg)
    literal = status_literal(contract, bool(pending), cfg.get("status_values", {}))
    warnings = sorted({item["reason"] for item in pending})
    zero_values = {
        name: sum(1 for r in kept if is_zero_text(r["values"][name]))
        for name in names if cfg["fields"][name]["type"] == "number"
    }
    report = dict(
        input_rows=len(rows),
        clean_rows=len(kept),
        review_rows=len(review),
        accounting_ok=(len(kept) + len(review) == len(rows)),
        statuses=counts,
        duplicate_groups=groups,
        conflict_groups=sum(1 for g in groups if g["conflict"]),
        input_fields=profile(rows, names),
        clean_fields=profile(kept, names),
        zero_values=zero_values,
        formula_risk_cells=formula_risk_cells(kept, cfg["fields"]),
        encoding_audit=combined_enc_audit,
        source_hashes=[
            {k: s[k] for k in ("snapshot", "sha256", "encoding", "delimiter", "rows")}
            for s in sources
        ],
        warnings=warnings,
        unresolved=pending,
        unit_decisions=decisions,
    )
    if conflict_details:
        report["duplicate_conflicts"] = conflict_details
    if dist_outliers:
        report["distribution_outliers"] = dist_outliers
    if all_skipped:
        report["skipped_lines"] = all_skipped
    if all_dropped:
        report["dropped_columns"] = all_dropped
    if units_row_merged:
        report["units_row_values"] = units_row_merged
    if xlsx_audits:
        report["xlsx_audit"] = xlsx_audits

    out = args.out
    out.mkdir(parents=True, exist_ok=False)
    try:
        for filename, data in files.items():
            (out / filename).write_bytes(data)

        def save(filename, obj):
            (out / filename).write_text(dump(obj) + "\n", encoding="utf8")

        with (out / "audit.jsonl").open("w", encoding="utf8") as f:
            for r in rows:
                f.write(dump(r) + "\n")
        for filename, subset in (("clean.csv", kept), ("review.csv", review)):
            with (out / filename).open("w", encoding="utf8", newline="") as f:
                writer = csv.writer(f)
                if subset is kept:
                    writer.writerow(csv_cols)
                    for r in kept:
                        rv = row_csv_values(r)
                        writer.writerow([rv[n] for n in csv_cols])
                else:
                    writer.writerow(["ref", "status", "issues", "raw"])
                    writer.writerows([r["ref"], r["status"], dump(r["issues"]), dump(r["raw"])] for r in review)
        save("report.json", report)
        audit = [load(s) for s in (out / "audit.jsonl").read_bytes().splitlines()]
        recorded = load((out / "report.json").read_bytes())
        with (out / "clean.csv").open(encoding="utf8", newline="") as f:
            actual = list(csv.DictReader(f, strict=True))
        with (out / "review.csv").open(encoding="utf8", newline="") as f:
            refs = [r["ref"] for r in csv.DictReader(f, strict=True)]
        expected_kept = [r for r in audit if r["status"] == "kept"]
        if cfg.get("duplicate_policy", {}).get("sort_output"):
            expected_kept.sort(key=lambda r: (tuple(r["values"][k] for k in cfg["keys"]), _canonical_row_tie(r)))
        expected_clean = [{n: r["values"][n] for n in out_cols} for r in expected_kept]
        actual_core = [{n: r[n] for n in out_cols} for r in actual]
        require(actual_core == expected_clean
                and refs == [r["ref"] for r in audit if r["status"] != "kept"]
                and len(actual) + len(refs) == recorded["input_rows"] == len(audit)
                and len(actual) == recorded["clean_rows"] and len(refs) == recorded["review_rows"]
                and recorded["accounting_ok"] is True
                and (cfg.get("duplicate_policy", {}).get("action") == "flag_only"
                     or cfg.get("duplicate_policy", {}).get("on_conflict") == "keep_all_and_flag"
                     or len({tuple(r[k] for k in cfg["keys"]) for r in actual}) == len(actual))
                and all(sum(not r[n] for r in actual) == recorded["clean_fields"][n]["blank"] for n in names)
                and all(sum(is_zero_text(r[n]) for r in actual) == recorded["zero_values"][n]
                        for n in recorded["zero_values"]),
                "output reconciliation failed")
        replay = ["python3", "clean.py", "--rules", "rules.json", "--out", "repeat"]
        for s in sources:
            replay.extend(["--input", s["snapshot"]])
        if args.case:
            replay.extend(["--case", "case.json"])
        save("run.json", dict(python=platform.python_version(), replay=replay, verified=True,
            sha256={p.name: digest(p.read_bytes()) for p in sorted(out.iterdir()) if p.is_file()}))
        result = dict(
            case_id=case.get("case_id"), execution_succeeded=True,
            has_unresolved=bool(pending), unresolved=pending, unit_decisions=decisions,
            sources=sources, uncertainty=warnings, changes="audit.jsonl", quality="report.json",
            main_result="clean.csv", review="review.csv", reproduction="run.json",
            clean_rows=len(actual), input_rows=len(rows),
        )
        if literal is not None:
            result["status"] = literal
        if contract is not None:
            result["pending_contract"] = contract
        save("result.json", result)
        print(dump(result))
    except Exception:
        shutil.rmtree(out, ignore_errors=True)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, action="append", required=True)
    parser.add_argument("--rules", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", type=Path)
    try:
        run(parser.parse_args())
    except Exception as error:
        print(dump(dict(execution_succeeded=False, status="failed", reason=f"{type(error).__name__}: {error}")), file=sys.stderr)
        sys.exit(2)
