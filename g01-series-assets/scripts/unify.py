"""Deterministic assembly of explicitly mapped, flat SVG figures. See references/plan.md."""
import argparse
import base64
import copy
import hashlib
import io
import json
import math
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
from xml.etree import ElementTree as ET
import zlib

SVG = "{http://www.w3.org/2000/svg}"
LINK = "{http://www.w3.org/1999/xlink}"
ET.register_namespace("", SVG[1:-1])
ET.register_namespace("xlink", LINK[1:-1])
PAINT = {"fill","stroke","stroke-width","stroke-linecap","stroke-linejoin",
         "font-family","font-size","font-weight","font-style"}
TAGS = set("svg g defs marker title desc metadata path line rect circle ellipse polygon polyline text tspan image".split())


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


def json_equal(a, b):
    if type(a) is bool or type(b) is bool:
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    return a == b


def write(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf8")


def read(base, rel):
    p = (base / rel).resolve()
    check(not Path(rel).is_absolute() and base in p.parents, f"outside input: {rel}")
    return p.read_bytes()


def xml(blob):
    raw = blob.decode("utf-8")
    check("<!" not in raw and "<?xml-stylesheet" not in raw, "unsupported XML declaration, comment or stylesheet")
    root = ET.fromstring(raw)
    ids = {}
    for el in root.iter():
        check(el.tag.startswith(SVG) and el.tag[len(SVG):] in TAGS, f"unsupported tag {el.tag}")
        for key, val in el.items():
            attr = key.split("}")[-1].lower()
            check(not attr.startswith("on") and attr not in {"class","style","base"}, f"flatten first: {key}")
            if attr == "href":
                check(el.tag == SVG+"image" and val.startswith("data:image/png;base64,"), "linked image")
            elif "url" in val.lower():
                check(re.fullmatch(r"url\(#[\w.-]+\)",val), "non-local paint")
        if "id" in el.attrib:
            uid = el.get("id")
            check(uid and uid not in ids, f"duplicate/empty id {uid}")
            ids[uid] = el
    return root, ids


def _png_info_stdlib(blob, allow_uniform=False):
    check(blob.startswith(b"\x89PNG\r\n\x1a\n"), "not PNG")
    pos, ihdr, plte, trns, idat, saw_iend = 8, None, None, None, [], False
    while pos + 12 <= len(blob):
        length = struct.unpack(">I", blob[pos:pos + 4])[0]
        ctype = blob[pos + 4:pos + 8]
        end = pos + 8 + length
        check(end + 4 <= len(blob), "not PNG")
        cdata = blob[pos + 8:end]
        crc = struct.unpack(">I", blob[end:end + 4])[0]
        check((zlib.crc32(ctype + cdata) & 0xFFFFFFFF) == crc, "not PNG")
        pos = end + 4
        if ctype == b"IHDR":
            check(ihdr is None and len(cdata) == 13, "not PNG")
            ihdr = cdata
        elif ctype == b"PLTE":
            plte = cdata
        elif ctype == b"tRNS":
            trns = cdata
        elif ctype == b"IDAT":
            idat.append(cdata)
        elif ctype == b"IEND":
            saw_iend = True
            break
    check(ihdr is not None and idat and saw_iend, "not PNG")
    w, h, depth, ctype, comp, filt, interlace = struct.unpack(">IIBBBBB", ihdr)
    check(w > 0 and h > 0 and comp == 0 and filt == 0, "not PNG")
    check(interlace == 0, "unsupported interlaced PNG without Pillow")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    check(channels is not None and depth in (1, 2, 4, 8, 16), "not PNG")
    if ctype == 3:
        check(depth in (1, 2, 4, 8) and plte is not None and len(plte) % 3 == 0, "not PNG")
    elif ctype in (2, 4, 6):
        check(depth in (8, 16), "not PNG")
    stride = (w * channels * depth + 7) // 8
    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error:
        raise ValueError("not PNG")
    check(len(raw) == h * (stride + 1), "not PNG")
    bpp = max(1, (channels * depth + 7) // 8)
    prev = bytearray(stride)
    lo = [255, 255, 255, 255]
    hi = [0, 0, 0, 0]
    trns_gray = struct.unpack(">H", trns)[0] if ctype == 0 and trns and len(trns) == 2 else None
    trns_rgb = struct.unpack(">HHH", trns) if ctype == 2 and trns and len(trns) == 6 else None
    scale = 255 // ((1 << depth) - 1) if depth < 8 else 1
    for y in range(h):
        off = y * (stride + 1)
        ftype = raw[off]
        row = bytearray(raw[off + 1:off + 1 + stride])
        if ftype == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 255
        elif ftype == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 255
        elif ftype == 3:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((a + prev[i]) >> 1)) & 255
        elif ftype == 4:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 255
        elif ftype != 0:
            raise ValueError("not PNG")
        prev = row
        if ctype == 6 and depth == 8:
            for ch in range(4):
                band = row[ch::4]
                lo[ch] = min(lo[ch], min(band))
                hi[ch] = max(hi[ch], max(band))
        elif ctype == 2 and depth == 8 and trns_rgb is None:
            for ch in range(3):
                band = row[ch::3]
                lo[ch] = min(lo[ch], min(band))
                hi[ch] = max(hi[ch], max(band))
            lo[3] = min(lo[3], 255)
            hi[3] = max(hi[3], 255)
        else:
            for x in range(w):
                if ctype == 6:
                    r, g, b, a = row[x * 8], row[x * 8 + 2], row[x * 8 + 4], row[x * 8 + 6]
                elif ctype == 2:
                    if depth == 8:
                        rv, gv, bv = row[x * 3], row[x * 3 + 1], row[x * 3 + 2]
                        r, g, b = rv, gv, bv
                    else:
                        rv, gv, bv = struct.unpack_from(">HHH", row, x * 6)
                        r, g, b = rv >> 8, gv >> 8, bv >> 8
                    a = 0 if trns_rgb == (rv, gv, bv) else 255
                elif ctype == 4:
                    if depth == 8:
                        v, a = row[x * 2], row[x * 2 + 1]
                    else:
                        v, a = row[x * 4], row[x * 4 + 2]
                    r = g = b = v
                elif ctype == 0:
                    if depth == 16:
                        raw_v = struct.unpack_from(">H", row, x * 2)[0]
                        v = raw_v >> 8
                    elif depth == 8:
                        raw_v = v = row[x]
                    else:
                        per_byte = 8 // depth
                        shift = 8 - depth * ((x % per_byte) + 1)
                        raw_v = (row[x // per_byte] >> shift) & ((1 << depth) - 1)
                        v = raw_v * scale
                    r = g = b = v
                    a = 0 if trns_gray == raw_v else 255
                else:
                    if depth == 8:
                        idx = row[x]
                    else:
                        per_byte = 8 // depth
                        shift = 8 - depth * ((x % per_byte) + 1)
                        idx = (row[x // per_byte] >> shift) & ((1 << depth) - 1)
                    check(idx * 3 + 3 <= len(plte), "not PNG")
                    r, g, b = plte[idx * 3], plte[idx * 3 + 1], plte[idx * 3 + 2]
                    a = trns[idx] if trns and idx < len(trns) else 255
                for ch, val in enumerate((r, g, b, a)):
                    if val < lo[ch]:
                        lo[ch] = val
                    if val > hi[ch]:
                        hi[ch] = val
    extrema = list(zip(lo, hi))
    check(extrema[3][1] > 0, "blank PNG")
    if not allow_uniform:
        check(any(a != b for a, b in extrema), "blank PNG")
    return [w, h]


def image_info(blob, allow_uniform=False):
    try:
        from PIL import Image
    except ModuleNotFoundError:
        return _png_info_stdlib(blob, allow_uniform=allow_uniform)
    with Image.open(io.BytesIO(blob)) as img:
        check(img.format == "PNG", "not PNG")
        img.load()
        rgba = img.convert("RGBA")
        extrema = rgba.getextrema()
        check(extrema[3][1] > 0, "blank PNG")
        if not allow_uniform:
            check(any(lo != hi for lo, hi in extrema), "blank PNG")
        return list(img.size)


def render(dst, png, width, log, probe=False):
    if width is not None:
        check(type(width) is int and width > 0, "bad PNG width")
    if shutil.which("inkscape"):
        cmd = ["inkscape", str(dst), "-o", str(png)]
        if width is not None:
            cmd.extend(["-w", str(width)])
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        log.update(renderer="inkscape", messages=r.stderr.strip())
        check(not r.returncode, r.stderr)
    else:
        try:
            import cairosvg
        except ModuleNotFoundError:
            rsvg = shutil.which("rsvg-convert")
            check(rsvg, "no SVG renderer available")
            cmd = [rsvg, "-o", str(png)]
            if width is not None:
                cmd.extend(["-w", str(width)])
            cmd.append(str(dst))
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            log.update(renderer="rsvg-convert", messages=r.stderr.strip())
            check(not r.returncode, r.stderr)
        else:
            cairosvg.svg2png(bytestring=dst.read_bytes(), write_to=str(png), output_width=width)
            log.update(renderer="cairosvg")
    if probe:
        return
    log["pixels"] = image_info(png.read_bytes(), allow_uniform=False)
    check(width is None or log["pixels"][0] == width, "incorrect preview width")
    log["png_sha256"] = sha(png.read_bytes())


def visible_slots(target, slots, report):
    """Ablate each filled slot; unchanged pixels mean it contributes nothing."""
    if not slots:
        return
    if not (shutil.which("rsvg-convert") or shutil.which("inkscape")):
        try:
            import cairosvg
        except (ImportError, OSError):
            report["visibility"] = "not tested: renderer unavailable; inspect manually"
            return
    root, nodes = xml(target.read_bytes())
    with tempfile.TemporaryDirectory(dir=target.parent.parent) as td:
        svg, png = Path(td)/"probe.svg", Path(td)/"probe.png"
        def raster(width):
            ET.ElementTree(root).write(svg, encoding="utf-8")
            # A blank comparison after hiding the only object is valid.
            render(svg, png, width, {}, probe=True)
            blob = png.read_bytes()
            try:
                from PIL import Image
            except ImportError:
                # Identical decoded scanlines guarantee identical pixels with
                # this deterministic renderer. Ignore metadata like timestamps.
                i, chunks, scan = 8, [], []
                while i+12 <= len(blob):
                    size, kind = struct.unpack_from(">I4s",blob,i)
                    part = blob[i+8:i+8+size]
                    if kind in (b"IHDR",b"PLTE",b"tRNS"): chunks.append(part)
                    if kind == b"IDAT": scan.append(part)
                    i += 12+size
                return sha(b"".join(chunks)+zlib.decompress(b"".join(scan)))
            with Image.open(io.BytesIO(blob)) as img:
                return sha(img.convert("RGBA").tobytes())
        pending = list(slots)
        evidence = {}
        for width in (800, 2400):
            full = raster(width)
            for key in pending[:]:
                node = nodes[key]
                child = node[0]
                node.remove(child)
                try:
                    without = raster(width)
                finally:
                    node.insert(0,child)
                if without != full:
                    evidence[key] = dict(width=width,full=full,without=without)
                    pending.remove(key)
            if not pending:
                break
        check(not pending, f"{target.name}: no visible contribution at two scales; inspect slots {pending}")
        report["visibility"] = evidence


def insert(slot, meta, blob):
    check(slot.tag == SVG+"g" and not len(slot) and not (slot.text or "").strip(), "need empty SVG g slot")
    if meta["file"].lower().endswith(".png"):
        image_info(blob, allow_uniform=True)
        box = meta["box"]
        check(len(box)==4 and all(isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x) for x in box) and min(box[2:])>0, "bad image box")
        attrs = dict(zip(("x","y","width","height"),map(str,box)))
        attrs[LINK+"href"] = "data:image/png;base64,"+base64.b64encode(blob).decode()
        ET.SubElement(slot, SVG+"image",attrs)
    else:
        group, ids = xml(blob)
        check(group.tag == SVG+"g" and len(group) and not ids, "asset must be an id-free SVG group")
        slot.append(group)


def project(root, spec):
    # Strip only the *declared* edits, never all style attributes or data paths.
    clone = copy.deepcopy(root)
    for el in clone.iter():
        uid = el.get("id")
        if uid in spec["slots"]:
            del el[:]
        for attr in spec["allowed"].get(uid,[]):
            el.attrib.pop(attr,None)
    return sha(ET.tostring(clone))


def process(base, dst, item, registry, blobs, mapping, audit):
    raw = read(base,item["source"])
    root, nodes = xml(raw)
    check(root.tag==SVG+"svg","expected SVG root")
    slots = item.get("slots",{})
    roles = item.get("roles",{})
    locks = item.get("locked",[])
    check(set(slots).isdisjoint(roles),"slot role conflict")
    check(set(slots) | set(roles) | set(locks) <= nodes.keys(), "unknown element ID")
    targets = {nodes[uid] for uid in [*roles,*slots]}
    for uid in locks:
        check(targets.isdisjoint(nodes[uid].iter()),f"protected subtree {uid}")
    check(sorted(slots.values()) == sorted(item["expected_assets"]), "asset count/key mismatch")
    for node in root.iter(SVG+"defs"):
        check(targets.isdisjoint(node.iter()), "target in defs")
    spec = dict(slots=slots,allowed={uid:registry["styles"][role] for uid,role in roles.items()})
    before = project(root,spec)
    report = dict(source=item["source"],source_sha256=sha(raw),figure=item["name"],
                  declared_orientation=item["orientation"],asset_slots=len(slots),protected=locks,changes=[])
    for uid,role in roles.items():
        el = nodes[uid]
        check(el.tag[len(SVG):] in {"path","line","rect","circle","ellipse","polygon","polyline","text","tspan"}
              and not len(el), f"style target must be leaf: {uid}")
        attrs = registry["styles"][role]
        check(attrs and attrs.keys() <= PAINT,"geometry or unsupported style key")
        for key,val in attrs.items():
            check(isinstance(val,str) and val and not re.search(r"[();{}\\]",val), "invalid presentation attribute")
            if key in ("stroke-width","font-size"):
                check(re.fullmatch(r"(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:px|pt)?",val)
                      and float(val.rstrip("pxt"))>0, "bad size")
            if el.get(key)!=val:
                report["changes"].append(dict(id=uid,role=role,attribute=key,old=el.get(key),new=val))
                el.set(key,val)
    for uid,key in slots.items():
        meta = registry["assets"][key]
        insert(nodes[uid],meta,blobs[key])
        mapping.append(dict(figure=item["name"],stage=uid,asset=key,sha256=meta["sha256"],
                            transform=nodes[uid].get("transform","")))
    target = dst/item["name"]
    if roles or slots:
        ET.ElementTree(root).write(target,encoding="utf-8")
    else:
        target.write_bytes(raw)
    rendered, found = xml(target.read_bytes())
    after = project(rendered,spec)
    check(before == after and nodes.keys()==found.keys(), "unplanned structural change")
    for uid in slots:
        check(len(found[uid])==1 and ET.tostring(found[uid][0])==ET.tostring(nodes[uid][0]), "incorrect asset")
    for uid,attrs in spec["allowed"].items():
        check(all(found[uid].get(k)==v for k,v in attrs.items()), "style readback failed")
    report.update(roles=roles,projection_before=before,projection_after=after,svg_sha256=sha(target.read_bytes()))
    if item.get("preview"):
        render(target, dst/item["preview"],item.get("width"),report)
    visible_slots(target, slots, report)
    audit.append(report)


def verify_ledger(job, base, path):
    ledger = json.loads(path.read_text(encoding="utf8"))
    expected = ledger["figures"]
    names = [item["name"] for item in job["figures"]]
    check(sorted(names)==sorted(expected), "ledger figure set mismatch")
    for item in job["figures"]:
        name = item["name"]
        row = expected[name]
        for key in ("source","orientation","slots","roles","locked","preview"):
            check(json_equal(row.get(key), item.get(key)), f"ledger {name}: {key} mismatch")
        check(sha(read(base,row["source"]))==row["source_sha256"], f"ledger {name}: input changed")
    for key in ("mapping","registry"):
        check(job[key]==ledger[key],f"ledger {key} filename mismatch")
    for key, value in ledger["refs"].items():
        check(key in job["result"] and json_equal(job["result"][key], value), f"ledger result reference mismatch: {key}")


def carry_mapping(previous, ledger, job, output, registry, blobs, mapping):
    # Only inherit independently enumerated, unmodified figures.
    rows = json.loads(previous.read_text(encoding="utf8"))
    carry = json.loads(ledger.read_text(encoding="utf8"))["carry"]
    retained = {x["name"] for x in job["figures"] if not x.get("slots") and not x.get("roles")}
    check(set(carry)==retained, "carry must list every untouched figure")
    for filename, expected in carry.items():
        f = next(x for x in job["figures"] if x["name"] == filename)
        check(not f.get("slots") and not f.get("roles"), "cannot inherit edited figure")
        target = output/filename
        check(target.read_bytes()==(previous.parent/filename).read_bytes(), "prior figure differs")
        _, nodes = xml(target.read_bytes())
        subset = [r for r in rows if r["figure"]==filename]
        check(len(subset)==len(expected) and {r["stage"]:r["asset"] for r in subset}==expected,
              "prior stage mapping mismatch")
        for row in subset:
            el = nodes[row["stage"]]
            key = row["asset"]
            check(row["sha256"]==sha(blobs[key]) and row["transform"]==el.get("transform",""),
                  "prior asset or transform differs")
            probe = ET.Element(SVG+"g")
            insert(probe,registry["assets"][key],blobs[key])
            check(len(el)==1 and ET.tostring(el[0])==ET.tostring(probe[0]), "prior symbol differs")
            mapping.append(row)


def prior_mapped_figures(directory, exclude, targets, registry):
    found = set()
    assets = registry["assets"]
    for path in sorted(directory.glob("*.json")):
        if path.resolve() == exclude.resolve():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(data, list) and all(
            isinstance(r, dict) and isinstance(r.get("figure"), str)
            and isinstance(r.get("stage"), str) and isinstance(r.get("asset"), str)
            for r in data
        ):
            for r in data:
                if r["figure"] in targets and r["asset"] in assets:
                    expected_sha = assets[r["asset"]].get("sha256")
                    if "sha256" not in r or r["sha256"] == expected_sha:
                        found.add(r["figure"])
    return found


def verify_artifact_references(result, job, output):
    """For documented layouts, bind result references to produced files."""
    figures = {item["name"]: item.get("preview") for item in job["figures"]}
    expected_names = set(figures) | {p for p in figures.values() if p}
    layout = job.get("artifact_layout","auto")
    check(layout in ("auto","custom"), "unknown artifact_layout")
    if layout=="custom":
        return "custom layout: check references manually"
    grouped = result.get("delivery")
    if (isinstance(grouped,dict) and isinstance(grouped.get("resources"),dict)
            and {"style","links"} <= grouped["resources"].keys()
            and isinstance(grouped.get("artwork"),list)
            and all(isinstance(row,dict) and isinstance(row.get("files"),dict)
                    and "vector" in row["files"] for row in grouped["artwork"])):
        rows, resources = grouped["artwork"], grouped["resources"]
        check(isinstance(rows,list) and isinstance(resources,dict), "invalid delivery references")
        seen = set()
        for row in rows:
            check(isinstance(row,dict) and isinstance(row.get("files"),dict), "invalid artwork files")
            files = row["files"]
            svg, preview = files.get("vector"), files.get("preview")
            check(isinstance(svg,str) and svg in figures and svg not in seen,
                  "unknown or duplicate artwork vector")
            check(preview == figures[svg], f"{svg}: wrong or missing preview reference")
            seen.add(svg)
        check(seen == set(figures), "result omits assembled artwork")
        style, mapping = resources.get("style"), resources.get("links")
    elif {"figures", "style", "map"} <= result.keys() and all(isinstance(result[k],str) for k in ("style","map")) and isinstance(result["figures"],list) and all(
            isinstance(ref,str) for ref in result["figures"]):
        refs = result["figures"]
        check(len(refs)==len(expected_names) and set(refs)==expected_names,
              "result figure list differs from assembled artwork")
        style,mapping = result["style"],result["map"]
    else:
        return "custom layout: check references manually"
    check(style==job["registry"] and mapping==job["mapping"], "result points to wrong style or mapping")
    check(all((output/p).is_file() for p in expected_names | {style,mapping}),
          "result references missing artifact")
    return "standard references verified"


def assemble(plan, dest, reuse, case, ledger=None, previous=None):
    base = plan.resolve().parent
    job = json.loads(plan.read_text(encoding="utf8"))
    if ledger:
        verify_ledger(job, base, ledger)
    result = job["result"]
    check("case_id" in result and "case_id" in case and json_equal(result["case_id"], case["case_id"]),
          "case_id mismatch")
    check(set(job["required"]) <= result.keys(), "missing mapped result keys")
    contract = case.get("output_contract")
    if isinstance(contract,dict):
        required = contract.get("required")
        if isinstance(required,list) and all(isinstance(k,str) for k in required):
            check(set(required) <= result.keys(),"contract requires more result keys")
    if isinstance(contract,dict) and ("$schema" in contract or "properties" in contract):
        from jsonschema import Draft7Validator, Draft201909Validator, Draft202012Validator
        from referencing import Registry
        uri = contract.get("$schema")
        validators = {"http://json-schema.org/draft-07/schema": Draft7Validator,
                      "https://json-schema.org/draft-07/schema": Draft7Validator,
                      "https://json-schema.org/draft/2019-09/schema": Draft201909Validator,
                      "https://json-schema.org/draft/2020-12/schema": Draft202012Validator}
        check(isinstance(uri,str) and uri.removesuffix("#") in validators,
              "unsupported or missing schema dialect; verify contract before assembly")
        validator = validators[uri.removesuffix("#")]
        validator.check_schema(contract)
        validator(contract,registry=Registry()).validate(result)
    elif not (isinstance(contract,dict) and set(contract)=={"required"} and
              isinstance(required,list) and all(isinstance(k,str) for k in required)):
        raise ValueError("unsupported output contract; verify its fields before assembly")
    ledger_data = json.loads(ledger.read_text(encoding="utf8")) if ledger else {}
    carry = ledger_data.get("carry")
    check(bool(previous)==bool(carry) and (not previous or reuse), "need matching carry ledger, previous map and reuse")
    if reuse:
        registry = json.loads(reuse.read_text(encoding="utf8"))
        check("assets" not in job and "styles" not in job,"reuse cannot override registry")
    else:
        registry = dict(styles=job["styles"],assets=job["assets"],reference=job["reference"])
    blobs = {}
    for key,meta in registry["assets"].items():
        if reuse and "content_base64" in meta:
            blobs[key] = base64.b64decode(meta["content_base64"],validate=True)
        else:
            check("content_base64" not in meta, "embedded content only allowed in reuse registry")
            blobs[key] = read(base,meta["file"])
            if job.get("portable"):
                meta["content_base64"] = base64.b64encode(blobs[key]).decode("ascii")
        digest = sha(blobs[key])
        check(meta.get("sha256",digest)==digest and (not reuse or "sha256" in meta), f"asset drift: {key}")
        meta["sha256"] = digest
    # A pure re-render may have intentionally unmapped, frozen figures.
    # Require evidence from the prior manifest or explicit non-mapped inventory.
    untouched = {f["name"] for f in job["figures"] if not f.get("slots") and not f.get("roles")}
    if not previous and untouched:
        declared = ledger_data.get("unmapped",[])
        check(isinstance(declared,list) and all(isinstance(x,str) for x in declared), "invalid unmapped declaration")
        check(set(declared)<=untouched, "invalid unmapped declaration")
        asset_xmls = set()
        if reuse:
            check(Path(job["mapping"]).name==job["mapping"], "invalid mapping name")
            for key,meta in registry["assets"].items():
                probe = ET.Element(SVG+"g")
                insert(probe,meta,blobs[key])
                asset_xmls.add(ET.tostring(probe[0]))
            check(not prior_mapped_figures(reuse.parent, reuse, untouched, registry),
                  "inheritance required: provide carry and --previous-map")
        for f in job["figures"]:
            if f["name"] not in untouched:
                continue
            _, nodes = xml(read(base,f["source"]))
            if asset_xmls and any(el.tag==SVG+"g" and len(el)==1 and ET.tostring(el[0]) in asset_xmls
                                  for el in nodes.values()):
                raise ValueError("inheritance required: provide carry and --previous-map")
            existing = any(el.tag==SVG+"g" and len(el)==1 and el[0].tag in (SVG+"g",SVG+"image")
                           for el in nodes.values())
            if existing:
                check(f["name"] in declared,"ambiguous inheritance: audit existing groups before assembly")
        if reuse:
            check(set(declared)==untouched, "ambiguous inheritance: need prior map or explicit unmapped inventory")
    names = ["result.json",job["registry"],job["mapping"]]
    check(job["figures"] and all(n.endswith(".json") for n in names),"bad JSON name or empty series")
    for f in job["figures"]:
        check(f["name"].endswith(".svg"), "SVG filename")
        names.append(f["name"])
        if f.get("preview"):
            check(f["preview"].endswith(".png"),"PNG filename")
            names.append(f["preview"])
    check(len(set(names))==len(names) and all(Path(n).name==n and n not in (".","..","") for n in names),"duplicate/unsafe filename")
    check(not dest.exists(), "use a fresh work directory")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        work = Path(temp)
        output = work/"output"
        output.mkdir()
        mapping, audit = [], []
        for f in job["figures"]:
            process(base,output,f,registry,blobs,mapping,audit)
        if previous:
            carry_mapping(previous, ledger, job, output, registry, blobs, mapping)
        stages = case.get("stages")
        if isinstance(stages,dict) and stages and all(isinstance(m,dict) and
                all(isinstance(k,str) and isinstance(v,str) for k,v in m.items()) for m in stages.values()):
            wanted = {(key if key.endswith(".svg") else key+".svg",stage,asset)
                      for key,items in stages.items() for stage,asset in items.items()}
            actual = {(r["figure"],r["stage"],r["asset"]) for r in mapping}
            check(actual==wanted and len(mapping)==len(wanted), "incomplete inheritance or wrong stage mapping")
        write(output/job["registry"],registry)
        write(output/job["mapping"],mapping)
        reference_status = verify_artifact_references(result,job,output)
        for report in audit:
            report["artifact_references"] = reference_status
        write(work/"audit.json",audit)
        write(output/"result.json",result)
        check(sorted(p.name for p in output.iterdir()) == sorted(names),"file manifest mismatch")
        for filename in names:
            if filename.endswith(".json"):
                json.loads((output/filename).read_text(encoding="utf8"))
        work.rename(dest)
    print(json.dumps(dict(figures=len(audit),instances=len(mapping),files=names),ensure_ascii=False))


if __name__=="__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("plan",type=Path)
    ap.add_argument("dest",type=Path)
    ap.add_argument("--case",type=Path,required=True)
    ap.add_argument("--reuse",type=Path)
    ap.add_argument("--ledger",type=Path)
    ap.add_argument("--previous-map",type=Path)
    opts = ap.parse_args()
    assemble(opts.plan,opts.dest,opts.reuse,json.loads(opts.case.read_text(encoding="utf8")),opts.ledger,opts.previous_map)
