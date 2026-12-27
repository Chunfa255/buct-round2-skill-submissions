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
import subprocess
import tempfile
from xml.etree import ElementTree as ET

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


def load(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            check(key not in result, f"duplicate JSON key {key}")
            result[key] = value
        return result
    return json.loads(path.read_text(encoding="utf8"), object_pairs_hook=unique)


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


def image_info(blob):
    from PIL import Image
    with Image.open(io.BytesIO(blob)) as img:
        check(img.format == "PNG", "not PNG")
        img.load()
        rgba = img.convert("RGBA")
        check(rgba.getbbox() and any(lo != hi for lo,hi in rgba.getextrema()), "blank PNG")
        return list(img.size)


def canvas_ratio(path):
    root = ET.fromstring(path.read_bytes())
    # A pair of explicit physical lengths determines the viewport, not viewBox.
    scales = {"": 1, "px": 1, "pt": 96/72, "pc": 16, "in": 96,
              "cm": 96/2.54, "mm": 96/25.4}
    def length(value):
        m = re.fullmatch(r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(px|pt|pc|in|cm|mm)?", value or "")
        return float(m[1])*scales[m[2] or ""] if m else None
    w, h = length(root.get("width")), length(root.get("height"))
    if w and h:
        return h/w
    # viewBox alone determines the intrinsic aspect ratio; mixed/percentage
    # sizes are renderer-dependent and may require manual assessment.
    if root.get("width") is None and root.get("height") is None:
        values = (root.get("viewBox") or "").replace(",", " ").split()
        if len(values)==4 and float(values[2])>0 and float(values[3])>0:
            return float(values[3])/float(values[2])
    return None


def render(dst, png, width, log, probe=False):
    if shutil.which("inkscape"):
        cmd = ["inkscape",str(dst),"-o",str(png)]
        if width is not None:
            check(type(width) is int and width > 0, "bad PNG width")
            cmd.extend(["-w",str(width)])
        r = subprocess.run(cmd,capture_output=True,text=True,timeout=60)
        log.update(renderer="inkscape",messages=r.stderr.strip())
        check(not r.returncode, r.stderr)
    else:
        import cairosvg
        cairosvg.svg2png(bytestring=dst.read_bytes(),write_to=str(png),output_width=width)
        log.update(renderer="cairosvg")
    if probe:
        return
    log["pixels"] = image_info(png.read_bytes())
    check(width is None or log["pixels"][0] == width, "incorrect preview width")
    ratio = canvas_ratio(dst)
    if ratio is not None:
        w, h = log["pixels"]
        expected = w * ratio
        check(abs(h - expected) < 1, "incorrect preview height")
    log["png_sha256"] = sha(png.read_bytes())


def check_visible(dst, preview, target_width, slots, report):
    # Compare the actual preview to the same SVG with each inserted child removed.
    # Retry at higher resolution only for features that are subpixel at preview size.
    if not slots:
        return
    from PIL import Image
    def pixels(path):
        with Image.open(path) as img:
            rgba = img.convert("RGBA")
            return (rgba.size, sha(rgba.tobytes()))
    root, nodes = xml(dst.read_bytes())
    with tempfile.TemporaryDirectory(dir=dst.parent.parent) as work:
        probe_svg = Path(work)/"probe.svg"
        probe_png = Path(work)/"probe.png"
        def draw(width):
            ET.ElementTree(root).write(probe_svg, encoding="utf8")
            render(probe_svg,probe_png,width,{},probe=True)
            return pixels(probe_png)
        pending = list(slots)
        evidence = {}
        for width, full in ((target_width, pixels(preview)), (1600, None)):
            if not pending:
                break
            if full is None:
                full = draw(width)
            for uid in pending[:]:
                node = nodes[uid]
                child = node[0]
                node.remove(child)
                try:
                    without = draw(width)
                finally:
                    node.insert(0,child)
                if without != full:
                    evidence[uid] = {"width": full[0][0], "full": full[1], "without": without[1]}
                    pending.remove(uid)
        check(not pending, f"{dst.name}: no visible contribution: {pending}")
        report["visibility"] = evidence



def insert(slot, meta, blob):
    check(slot.tag == SVG+"g" and not len(slot) and not (slot.text or "").strip(), "need empty SVG g slot")
    if meta["file"].lower().endswith(".png"):
        image_info(blob)
        box = meta["box"]
        check(len(box)==4 and all(math.isfinite(x) for x in box) and min(box[2:])>0, "bad image box")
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
        check_visible(target,dst/item["preview"],item.get("width"),slots,report)
    audit.append(report)


def verify_ledger(job, base, path):
    ledger = load(path)
    expected = ledger["figures"]
    names = [item["name"] for item in job["figures"]]
    check(sorted(names)==sorted(expected), "ledger figure set mismatch")
    for item in job["figures"]:
        name = item["name"]
        row = expected[name]
        for key in ("source","orientation","slots","roles","locked","preview"):
            check(row.get(key)==item.get(key), f"ledger {name}: {key} mismatch")
        check(sha(read(base,row["source"]))==row["source_sha256"], f"ledger {name}: input changed")
    for key in ("mapping","registry"):
        check(job[key]==ledger[key],f"ledger {key} filename mismatch")
    for key, value in ledger["refs"].items():
        check(key in job["result"] and job["result"][key]==value, f"ledger result reference mismatch: {key}")


def carry_mapping(previous, ledger, job, output, registry, blobs, mapping):
    # Only inherit independently enumerated, unmodified figures.
    rows = load(previous)
    carry = load(ledger)["carry"]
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


def verify_artwork(job):
    # Only bind the familiar nested artwork schema; custom contracts still
    # receive schema validation and require explicit semantic review.
    delivery = job["result"].get("delivery")
    if not isinstance(delivery,dict) or "artwork" not in delivery:
        return
    rows = delivery["artwork"]
    if not isinstance(rows,list) or not all(isinstance(r,dict) and
            isinstance(r.get("files"),dict) and "vector" in r["files"] for r in rows):
        return
    figures = {f["name"]:f for f in job["figures"]}
    seen, ids = set(), set()
    for row in rows:
        vector = row["files"]["vector"]
        check(isinstance(vector,str) and vector in figures and vector not in seen,
              "unknown or duplicate artwork vector")
        seen.add(vector)
        if "id" in row:
            uid = row["id"]
            check(isinstance(uid,(str,int)) and not isinstance(uid,bool) and uid not in ids,
                  "invalid or duplicate artwork id")
            ids.add(uid)
        check(row["files"].get("preview") == figures[vector].get("preview"),
              f"{vector}: wrong or missing preview reference")
    check(seen == set(figures),"result omits assembled artwork")
    resources = delivery.get("resources")
    if isinstance(resources,dict):
        for key, expected in (("style",job["registry"]),("links",job["mapping"])):
            if key in resources:
                check(resources[key]==expected,f"wrong {key} resource reference")


def assemble(plan, dest, reuse, case, ledger=None, previous=None):
    base = plan.resolve().parent
    job = load(plan)
    if ledger:
        verify_ledger(job, base, ledger)
    result = job["result"]
    check(result["case_id"] == case["case_id"],"case_id mismatch")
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
    carry = load(ledger).get("carry") if ledger else None
    check(bool(previous)==bool(carry) and (not previous or reuse), "need matching carry ledger, previous map and reuse")
    # A pure re-render may have intentionally unmapped, frozen figures.
    # Require evidence from the prior manifest or explicit non-mapped inventory.
    untouched = {f["name"] for f in job["figures"] if not f.get("slots") and not f.get("roles")}
    if not previous and not reuse and untouched:
        # Rendered symbols inserted by this assembler are nested groups or images.
        for f in job["figures"]:
            if f["name"] not in untouched:
                continue
            _, nodes = xml(read(base,f["source"]))
            existing = any(el.tag==SVG+"g" and len(el)==1 and el[0].tag in (SVG+"g",SVG+"image")
                           for el in nodes.values())
            if existing:
                declared = load(ledger).get("unmapped",[]) if ledger else []
                check(f["name"] in declared,"ambiguous inheritance: audit existing groups before assembly")
    if reuse and untouched and not previous:
        manifest = reuse.parent / job["mapping"]
        check(Path(job["mapping"]).name==job["mapping"], "invalid mapping name")
        declared = load(ledger).get("unmapped",[]) if ledger else []
        check(set(declared)<=untouched, "invalid unmapped declaration")
        if manifest.is_file():
            prior = load(manifest)
            check(not any(r["figure"] in untouched for r in prior),
                  "inheritance required: provide carry and --previous-map")
        else:
            check(set(declared)==untouched, "ambiguous inheritance: need prior map or explicit unmapped inventory")
    if reuse:
        registry = load(reuse)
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
    names = ["result.json",job["registry"],job["mapping"]]
    check(job["figures"] and all(n.endswith(".json") for n in names),"bad JSON name or empty series")
    for f in job["figures"]:
        check(f["name"].endswith(".svg"), "SVG filename")
        names.append(f["name"])
        if f.get("preview"):
            check(f["preview"].endswith(".png"),"PNG filename")
            names.append(f["preview"])
    verify_artwork(job)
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
        write(work/"audit.json",audit)
        write(output/"result.json",result)
        check(sorted(p.name for p in output.iterdir()) == sorted(names),"file manifest mismatch")
        for filename in names:
            if filename.endswith(".json"):
                load((output/filename))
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
    assemble(opts.plan,opts.dest,opts.reuse,load(opts.case),opts.ledger,opts.previous_map)
