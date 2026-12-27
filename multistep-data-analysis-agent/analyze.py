"""Traceable analysis of one numeric outcome, Python 3.9+."""
import argparse, collections, csv, hashlib, html, json, math, platform, shutil
import sqlite3, statistics as st, sys
from pathlib import Path
from decimal import Decimal, InvalidOperation

def read(p):
    return json.loads(p.read_text(encoding='utf-8-sig'))

def save(p, obj):
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False)+'\n', encoding='utf8')
    tmp.replace(p)

def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()

def src(name):
    p = (root/name).resolve()
    if root not in p.parents or not p.is_file():
        raise ValueError('Missing or outside input: '+name)
    return p

def db(p):
    c = sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)
    c.execute('PRAGMA query_only=ON')
    c.execute('PRAGMA trusted_schema=OFF')
    return c

def table(c,t):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(t,)).fetchone():
        raise ValueError('Unknown table '+t)
    return '"'+t.replace('"','""')+'"'

def inspect():
    for p in sorted(root.rglob('*')):
        if not p.is_file() or p.is_symlink(): continue
        print(p.relative_to(root), p.stat().st_size)
        if p.suffix.lower() in ('.sqlite','.db','.sqlite3'):
            with db(p) as c:
                for t, in c.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                    print(t, list(c.execute('PRAGMA table_info('+table(c,t)+')')))
        elif p.suffix.lower() in ('.csv','.tsv'):
            with p.open(encoding='utf-8-sig',errors='replace') as f:
                print(f.readline()[:1000])
        elif p.name in ('case.json','task.md'):
            print(p.read_text(encoding='utf-8-sig'))

def load(spec):
    p=src(spec['file'])
    if 'table' in spec:
        with db(p) as c:
            q='SELECT * FROM '+table(c,spec['table'])
            cur=c.execute(q)
            head=[v[0] for v in cur.description]
            rows=cur.fetchall()
            result['queries'].append(dict(sql=q,file=spec['file'],rows=len(rows)))
    else:
        with p.open(encoding=spec.get('encoding','utf-8-sig'),newline='') as f:
            it=csv.reader(f,delimiter=spec.get('delimiter','\t' if p.suffix.lower()=='.tsv' else ','),strict=True)
            head=next(it,[]) if 'header' not in spec else spec['header']
            rows=list(it)
    if not rows or not head or len(set(head))!=len(head) or not all(head):
        raise ValueError('Empty table or invalid header: '+p.name)
    if any(len(row)!=len(head) for row in rows):
        raise ValueError('Inconsistent row width: '+p.name)
    return [dict(zip(head,r)) for r in rows]

def numeric(s):
    try:
        x=float(s)
        if math.isfinite(x): return x
    except (TypeError,ValueError,OverflowError): pass
    return None

def missing_measurement(value, markers):
    if value is None or str(value).strip() in markers:
        return True
    # Measurement sentinels are numeric in the data dictionary; SQLite REAL may
    # return -999.0 where CSV or plan describes -999. IDs must NOT use this rule.
    try:
        v=Decimal(str(value).strip())
    except InvalidOperation:
        return False
    if not v.is_finite():
        return False
    for marker in markers:
        try:
            m=Decimal(str(marker).strip())
            if m.is_finite() and v==m:
                return True
        except InvalidOperation:
            continue
    return False

def stats(xs):
    d=dict(n=len(xs))
    if xs:
        d.update(mean=st.mean(xs),median=st.median(xs),minimum=min(xs),maximum=max(xs),
                 sample_sd=st.stdev(xs) if len(xs)>1 else None)
    return d

def reconcile(rows,other,mapping,nums,missing=None):
    if not mapping or len(set(mapping.values()))!=len(mapping):
        raise ValueError('Need one-to-one field mapping')
    def canon(x,num):
        if missing is not None and (x is None or str(x).strip() in missing or (num and missing_measurement(x,missing))):
            return None
        n=numeric(x) if num else None
        return n if n is not None else (None if x is None else str(x))
    def bag(data,side):
        return collections.Counter(tuple(canon(r[b if side else a],a in nums)
            for a,b in mapping.items()) for r in data)
    a,b=bag(rows,False),bag(other,True)
    diffs={}
    for key,c in [('primary_only',a-b),('secondary_only',b-a)]:
        diffs[key]=sum(c.values())
        diffs[key+'_examples']=list(c.items())[:5]
    result['comparison']=diffs
    if a!=b: warn('Sources disagree on mapped fields. Statistics use primary only.')

def warn(msg):
    result['uncertainty'].append(msg)

def analyze(plan):
    primary=plan['primary']
    rows=load(primary)
    save(out/'raw.json',rows)
    y=plan['value']
    g=plan.get('group')
    keys=plan.get('key',[])
    cols=set(rows[0])
    if not ({y}|({g} if g else set())|set(keys))<=cols:
        raise ValueError('Check column names against '+str(sorted(cols)))
    missing=plan.get('missing',[''])
    if not isinstance(missing,list) or not all(isinstance(x,str) for x in missing):
        raise ValueError('missing must be a list of strings')
    if 'compare' in plan:
        s=plan['compare']
        reconcile(rows,load(s),s['map'],s.get('numeric',[y]),missing if s.get('missing_equal') is True else None)
        if s.get('missing_equal') is True:
            warn('Comparison treats only configured missing codes and NULL as equivalent; raw values remain in source files.')
    def blank(x): return x is None or str(x).strip() in missing
    policy=plan.get('duplicates','keep')
    if policy not in ('keep','drop_exact'): raise ValueError('Invalid duplicates policy')
    bykey=collections.defaultdict(set)
    for r in rows:
        if keys and not any(blank(r[k]) for k in keys):
            bykey[tuple(r[k] for k in keys)].add(tuple(r.values()))
    seen={}
    audit=[]
    for i,r in enumerate(rows,1):
        flags=[]
        x=numeric(r[y])
        label=str(r[g]) if g else 'All'
        if missing_measurement(r[y],missing): flags.append('missing_value')
        elif x is None: flags.append('invalid_number')
        if g and blank(r[g]): flags.append('missing_group')
        k=tuple(r[a] for a in keys)
        if keys and any(map(blank,k)): flags.append('missing_key')
        elif keys and len(bykey[k])>1: flags.append('conflicting_key')
        first=seen.setdefault(tuple(r.values()),i)
        use=not any(f in flags for f in ('missing_value','invalid_number','missing_group'))
        if first!=i:
            flags.append('exact_repeat')
            if policy=='drop_exact': use=False
        audit.append(dict(record=i,first=first,value=x,group=label,flags=flags,included=use))
    groups=collections.defaultdict(list)
    for r in audit:
        if r['included']: groups[r['group']].append(r['value'])
    summary={}
    for label,xs in sorted(groups.items()):
        d=summary[label]=stats(xs)
        if len(xs)>=4:
            lo,_,hi=st.quantiles(xs,n=4,method='inclusive')
            delta=1.5*(hi-lo)
            d['fences']=[lo-delta,hi+delta]
            for r in audit:
                if r['included'] and r['group']==label and not lo-delta<=r['value']<=hi+delta:
                    r['flags'].append('iqr_flag')
        else: d['fences']=None
    counts=collections.Counter(f for r in audit for f in r['flags'])
    kept=[dict(record=r['record'],raw=rows[r['record']-1],value=r['value'],group=r['group'])
          for r in audit if r['included']]
    assert len(kept)==sum(d['n'] for d in summary.values())
    result.update(groups=summary,quality=dict(total=len(rows),used=len(kept),
        excluded=len(rows)-len(kept),flags=counts,
        before=stats([r['value'] for r in audit if r['value'] is not None and 'missing_value' not in r['flags']]),
        after=stats([r['value'] for r in kept])))
    save(out/'audit.json',audit)
    save(out/'clean.json',kept)
    save(out/'statistics.json',summary)
    if counts: warn('Review flagged records in audit.json. Key conflicts and IQR flags alone never remove rows.')
    if not kept: raise ValueError('No usable observations')
    if any(d['n']<4 for d in summary.values()): warn('n<4: IQR screen unavailable. n=1: sample SD undefined.')
    draw(groups,summary,y,plan.get('unit',''))
    report=['# '+y+' ('+plan.get('unit','')+')',plan['basis'],
            'Primary: '+primary['file'], 'Records: '+str(result['quality']),
            'Group | n | Mean | Median | Sample SD','---|---:|---:|---:|---:']
    for label,d in summary.items():
        report.append(' | '.join([label.replace('|','&#124;')]+[str(d[k]) for k in ('n','mean','median','sample_sd')]))
    report+=['','![observations](plot.svg)','', 'Each dot is one included observation. Red tick = median.',
             'Descriptive only. No independence, significance or causality assumed.',
             'See plan.json for rules and audit.json for 1-based raw.json record positions.',
             *result['uncertainty']]
    (out/'report.md').write_text('\n\n'.join(report[:4])+'\n\n'+'\n'.join(report[4:]),encoding='utf8')

def draw(groups,summary,y,unit):
    low,high=sorted([min(map(min,groups.values())),max(map(max,groups.values()))])
    def pos(v): return 500 if low==high else 240+520*(v-low)/(high-low)
    lines=[f'<svg xmlns="http://www.w3.org/2000/svg" width="900" height="{95+55*len(groups)}">',
           f'<text x="240" y="24">{html.escape(y+" "+unit)} | raw observations • red median</text>',
           f'<text x="240" y="48">{low}</text><text x="760" y="48" text-anchor="end">{high}</text>']
    for i,(name,d) in enumerate(summary.items()):
        h=85+55*i
        lines.append(f'<text x="10" y="{h}">{html.escape(name)} (n={d["n"]})</text>')
        for j,v in enumerate(groups[name]):
            lines.append(f'<circle cx="{pos(v)}" cy="{h+j%15-7}" r="3" fill="#007583" opacity=".45"/>')
        lines.append(f'<path d="M{pos(d["median"])} {h-16}v32" stroke="#c23223" stroke-width="3"/>')
    (out/'plot.svg').write_text('\n'.join(lines+['</svg>']),encoding='utf8')

def run():
    global result
    result=dict(status='failed',sources={},uncertainty=[],queries=[],changes=[],case_id=None)
    try:
        case=read(src('case.json'))
        result['case_id']=case['case_id']
        contract=case['output_contract']
        fields=contract.get('properties',contract) if isinstance(contract,dict) else contract
        if isinstance(fields,dict): fields=list(fields)
        if not isinstance(fields,list) or not all(isinstance(k,str) for k in fields):
            fields=[]
            warn('Interpret complex output_contract manually')
        for k in fields: result.setdefault(k,None)
        result['original_contract']=contract
        plan=read(Path(args.plan))
        save(out/'plan.json',plan)
        shutil.copyfile(__file__,out/'analyze.py')
        result['versions']=dict(python=platform.python_version(),sqlite=sqlite3.sqlite_version,script=digest(Path(__file__)))
        for f in ['case.json','task.md',*plan['dictionary'],plan['primary']['file']]+([plan['compare']['file']] if 'compare' in plan else []):
            result['sources'][f]=digest(src(f))
        result['changes']=['Exclude missing outcome/group and invalid numbers; no imputation',
            'Exact repeats: '+plan.get('duplicates','keep'),'Within-group inclusive 1.5 IQR, flag only']
        analyze(plan)
        result['status']='partial'
        result['pending']='Agent must check task requirements, resolve contract fields and review flags before finalizing.'
        result['unfilled']=[f for f in fields if result[f] is None]
    except Exception as exc:
        result['error']=type(exc).__name__+': '+str(exc)
    save(out/'result.json',result)
    print(result['status'],result.get('error',''),out)
    return int(result['status']=='failed')

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--input',default='/input')
    parser.add_argument('--plan')
    parser.add_argument('--out',default='/app/output')
    args=parser.parse_args()
    root=Path(args.input).resolve()
    if not args.plan:
        inspect()
    else:
        out=Path(args.out).resolve()
        if out==root or root in out.parents: parser.error('Keep output outside input')
        out.mkdir(parents=True,exist_ok=True)
        if any(out.iterdir()): parser.error('Use a fresh output directory to preserve earlier evidence')
        sys.exit(run())

