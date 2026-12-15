"""Source-bound linear procedures. Python 3.9+, standard library."""
import argparse, hashlib, json, re, sys
from pathlib import Path
import xml.etree.ElementTree as ET

NS = "http://www.w3.org/2000/svg"
ET.register_namespace("", NS)

def check(condition, message):
    if not condition:
        raise ValueError(message)

def plain(s):
    return isinstance(s, str) and s.isprintable() and s == s.strip() and bool(s)

def validate(g):
    nodes, edges, facts = g["nodes"], g["edges"], g["facts"]
    check(plain(g["case_id"]) and isinstance(facts, dict), "invalid case or facts")
    check(isinstance(nodes, list) and nodes and isinstance(edges, list), "invalid graph")
    ids = set()
    for item in nodes + edges:
        i = item["id"]
        check(plain(i) and re.fullmatch("[A-Za-z][A-Za-z0-9_-]*", i) and i not in ids,
              f"invalid or duplicate id {i}")
        ids.add(i)
        ref = item.get("source")
        check(plain(ref) and ref in facts, f"{i}: missing or unknown source")
        f = facts[ref]
        check(plain(f.get("locator")) and plain(f.get("quote")), f"{i}: incomplete evidence")
        check(item["status"] in ("supported", "uncertain") and item["status"] == f["status"],
              f"{i}: unsupported certainty")
        check(item["kind"] == f["kind"], f"{i}: kind mismatch")
    order = [n["id"] for n in nodes]
    for n in nodes:
        f = facts[n["source"]]
        check(n["kind"] == "step" and n["id"] == f["step"], "step mismatch")
        check(plain(n["label"]) and len(n["label"]) <= 20 and n["label"] in f["quote"],
              f"{n['id']}: label must be a short verbatim span")
    pairs = set()
    for e in edges:
        f = facts[e["source"]]
        pair = e["from"], e["to"]
        check(all(x in order for x in pair), f"{e['id']}: unknown node")
        check("label" not in e and e["kind"] == "next" and pair == (f["from"], f["to"]),
              f"{e['id']}: relation or direction differs from evidence")
        check(pair not in pairs, "duplicate link")
        pairs.add(pair)
    check(pairs == set(zip(order, order[1:])), "expected one forward chain in node order")

def caption(item):
    return ("待确认 · " if item["status"] == "uncertain" else "") + item.get("label", "下一步")

def render(g):
    root = ET.Element("{%s}svg" % NS, viewBox=f"0 0 600 {140*len(g['nodes'])}", 
                      width="600", height=str(140*len(g["nodes"])))
    positions = {n["id"]: 38 + j*140 for j,n in enumerate(g["nodes"])}
    for item in g["nodes"] + g["edges"]:
        i = item["id"]
        unsure = item["status"] == "uncertain"
        ink = "#984713" if unsure else "#154560"
        group = ET.SubElement(root, "g", id=i, **{"data-source":item["source"],
                              "data-status":item["status"], "data-kind":item["kind"]})
        def add(tag, suffix, **attrs):
            return ET.SubElement(group, tag, id=i+"."+suffix, **{k:str(v) for k,v in attrs.items()})
        style = {"stroke":ink, "stroke-width":2, "stroke-dasharray":"6 4" if unsure else "none"}
        if item["kind"] == "step":
            y = positions[i]
            add("rect", "box", x=24, y=y-28, width=552, height=56, rx=9, fill="#f6fafb", **style)
            x, anchor = 300, "middle"
        else:
            a,b = positions[item["from"]]+28, positions[item["to"]]-28
            add("line", "shaft", x1=300, y1=a, x2=300, y2=b-9, **style)
            add("polygon", "tip", points=f"294,{b-12} 306,{b-12} 300,{b}", fill=ink)
            x,y,anchor = 316,(a+b)//2,"start"
        add("text","label",x=x,y=y+6,fill=ink,**{"font-size":18,"font-family":"sans-serif",
                                                "text-anchor":anchor}).text = caption(item)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)

def audit(g, data):
    root = ET.fromstring(data)
    def tag(s):
        return "{%s}%s" % (NS,s)
    items = {x["id"]:x for x in g["nodes"]+g["edges"]}
    groups = {x.get("id"):x for x in root}
    check(root.tag == tag("svg") and len(root)==len(items) and groups.keys()==items.keys(),
          "SVG inventory mismatch")
    boxes, evidence = {}, {}
    for i,item in items.items():
        group = groups[i]
        check(group.tag == tag("g") and all(group.get("data-"+k)==item[k] for k in
              ("kind","source","status")), f"{i}: metadata mismatch")
        step = item["kind"]=="step"
        layout = [("rect","box")] if step else [("line","shaft"),("polygon","tip")]
        layout.append(("text","label"))
        check(len(group)==len(layout), f"{i}: unexpected objects")
        for obj,(name,suffix) in zip(group,layout):
            check(obj.tag==tag(name) and obj.get("id")==i+"."+suffix and not len(obj),
                  f"{i}: incorrect object or ID")
        shape = group[0]
        check(shape.get("stroke-dasharray")==("6 4" if item["status"]=="uncertain" else "none"),
              f"{i}: certainty style mismatch")
        label = group[-1].text
        check(label==caption(item), f"{i}: text mismatch")
        evidence[i] = dict(source=item["source"], fact=g["facts"][item["source"]],
                           objects=[obj.get("id") for obj in group], text=label)
        if step:
            x,y,w,h = (int(shape.get(k)) for k in ("x","y","width","height"))
            check(w>0 and h>0, "invalid box")
            boxes[i]=(x+w/2,y,y+h)
        else:
            shaft,tip,_ = group
            x,a,x2,end = (int(shaft.get(k)) for k in ("x1","y1","x2","y2"))
            left,right,point = [tuple(map(int,p.split(","))) for p in tip.get("points").split()]
            b = point[1]
            check(x==x2==point[0] and left[0]<x<right[0] and a<left[1]==right[1]<=end<b,
                  f"{i}: invalid arrow")
            starts = [k for k,(cx,top,bot) in boxes.items() if (cx,bot)==(x,a)]
            ends = [k for k,(cx,top,bot) in boxes.items() if (cx,top)==point]
            check(starts==[item["from"]] and ends==[item["to"]], f"{i}: direction mismatch")
            evidence[i].update(read_from=starts[0], read_to=ends[0])
    return dict(case_id=g["case_id"], status="svg_checked", svg_sha256=hashlib.sha256(data).hexdigest(),
                uncertain=[k for k,v in items.items() if v["status"]=="uncertain"], elements=evidence)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("mode",choices=["draw","verify","edit"])
    parser.add_argument("graph",type=Path)
    parser.add_argument("target",type=Path)
    parser.add_argument("--label",nargs=2,metavar=("ID","TEXT"))
    args=parser.parse_args()
    raw=args.graph.read_bytes()
    g=json.loads(raw)
    validate(g)
    check(bool(args.label)==(args.mode=="edit"), "use --label only with edit")
    if args.mode=="edit":
        i,label=args.label
        node=next((n for n in g["nodes"] if n["id"]==i),None)
        check(node is not None,"unknown node")
        change=dict(id=i,before=node["label"],after=label,parent_sha256=hashlib.sha256(raw).hexdigest())
        node["label"]=label
        validate(g)
        g.setdefault("changes",[]).append(change)
        with args.target.open("x",encoding="utf8") as stream:
            json.dump(g,stream,ensure_ascii=False,indent=2)
        print(json.dumps(change,ensure_ascii=False))
        return
    if args.mode=="draw":
        data=render(g)
        audit(g,data)
        with args.target.open("xb") as stream:
            stream.write(data)
    result=audit(g,args.target.read_bytes())
    result.update(graph_sha256=hashlib.sha256(raw).hexdigest(),changes=g.get("changes",[]))
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=="__main__":
    try:
        main()
    except (ValueError,KeyError,TypeError,AttributeError,IndexError,OSError,ET.ParseError) as exc:
        print(json.dumps(dict(status="error",error=str(exc)),ensure_ascii=False),file=sys.stderr)
        sys.exit(2)

