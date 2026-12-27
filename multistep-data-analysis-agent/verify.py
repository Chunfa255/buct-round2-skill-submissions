"""Read-only replay checks. Exit 0=checked, 1=inconsistent, 2=needs review."""
import argparse, collections, hashlib, json, math, statistics, sys
import xml.etree.ElementTree as ET
from pathlib import Path

def read(p):
    return json.loads(p.read_text(encoding='utf-8-sig'))

def require(test, message):
    if not test:
        raise ValueError(message)

def contract(v,s,path):
    if not isinstance(s,dict):
        return
    types={'integer':(int,), 'number':(int,float),'boolean':(bool,), 'object':(dict,),
           'string':(str,), 'array':(list,), 'null':(type(None),)}
    kind=s.get('type')
    if isinstance(kind,str) and kind in types:
        require(type(v) in types[kind],path+' expected '+kind)
    if 'enum' in s: require(v in s['enum'],path+' outside enum')
    if isinstance(v,dict):
        props=s.get('properties',{})
        for k in s.get('required',[]):
            require(k in v,path+' missing '+k)
        for k,sub in props.items():
            if k in v: contract(v[k],sub,path+'.'+k)
        if s.get('additionalProperties') is False:
            require(set(v)<=set(props),path+' unexpected keys '+str(set(v)-set(props)))
    elif isinstance(v,list):
        for i,item in enumerate(v): contract(item,s.get('items'),path+f'[{i}]')

def check():
    case=read(root/'case.json')
    draft=read(out/'result.json')
    require(draft['case_id']==case['case_id'],'case_id mismatch')
    require(draft['status']!='failed',draft.get('error','failed'))
    for f,h in draft['sources'].items():
        p=(root/f).resolve()
        require(root in p.parents and hashlib.sha256(p.read_bytes()).hexdigest()==h,'source changed '+f)
    require(hashlib.sha256((out/'analyze.py').read_bytes()).hexdigest()==draft['versions']['script'],'code changed')
    raw,audit,clean,stats=[read(out/(name+'.json')) for name in ['raw','audit','clean','statistics']]
    q=draft['quality']
    require(len(raw)==len(audit)==q['total']==len(clean)+q['excluded'],'row balance')
    require(q['used']==len(clean) and stats==draft['groups'],'summary mismatch')
    expected=[r['record'] for r in audit if r['included']]
    require(expected==[r['record'] for r in clean],'inclusion mismatch')
    by=collections.defaultdict(list)
    plan=read(out/'plan.json')
    for r in clean:
        original=raw[r['record']-1]
        require(original==r['raw'] and float(original[plan['value']])==r['value'],'raw value mismatch')
        label=str(original[plan['group']]) if plan.get('group') else 'All'
        require(label==r['group'],'group mismatch')
        by[label].append(r['value'])
    require(set(by)==set(stats),'groups mismatch')
    svg=ET.parse(out/'plot.svg')
    circles=svg.findall('{*}circle')
    medians=svg.findall('{*}path')
    require(len(circles)==len(clean),'plot count')
    require(len(medians)==len(by),'median marker count')
    all_values=[r['value'] for r in clean]
    low,high=min(all_values),max(all_values)
    def plot_x(x):
        return 500.0 if low==high else 240+520*(x-low)/(high-low)
    offset=0
    for i,label in enumerate(sorted(by)):
        values=by[label]
        h=85+55*i
        for j,v in enumerate(values):
            circle=circles[offset+j]
            require(math.isclose(float(circle.attrib['cx']),plot_x(v),rel_tol=1e-12,abs_tol=1e-8)
                    and math.isclose(float(circle.attrib['cy']),h+j%15-7,abs_tol=1e-8),
                    'plot coordinate '+label+' record '+str(j+1))
        offset+=len(values)
        marker=medians[i].attrib.get('d','')
        import re
        match=re.fullmatch(r'M([^ ]+) ([^v]+)v32',marker)
        require(match is not None and math.isclose(float(match[1]),plot_x(statistics.median(values)),rel_tol=1e-12,abs_tol=1e-8)
                and math.isclose(float(match[2]),h-16,abs_tol=1e-8),'median marker '+label)

    report=(out/'report.md').read_text(encoding='utf8')
    for label,x in by.items():
        d=stats[label]
        require(d['n']==len(x) and d['median']==statistics.median(x),'n or median '+label)
        require(math.isclose(d['mean'],math.fsum(x)/len(x),abs_tol=1e-12),'mean '+label)
        if len(x)>1:
            sd=math.sqrt(math.fsum((a-d['mean'])**2 for a in x)/(len(x)-1))
            require(math.isclose(sd,d['sample_sd'],abs_tol=1e-12),'sample sd '+label)
        else: require(d['sample_sd'] is None,'singleton sd')
        require(' | '.join([label.replace('|','&#124;')]+[str(d[k]) for k in ('n','mean','median','sample_sd')]) in report,'report '+label)
    print('Evidence consistent:',len(clean),'records',len(by),'groups')
    if not args.final:
        print('Draft only. Check task and final contract separately.')
        return 2
    final=read(args.final)
    require(final['case_id']==case['case_id'],'final case_id mismatch')
    s=case['output_contract']
    if isinstance(s,list) and all(isinstance(k,str) for k in s):
        s={'properties':dict.fromkeys(s,{}),'required':s}
    elif isinstance(s,dict) and 'properties' not in s and 'required' not in s:
        s={'properties':s,'required':list(s)}
    if not isinstance(s,dict) or not isinstance(s.get('properties',s.get('required')), (dict,list)):
        print('Unrecognized contract, manual check required')
        return 2
    contract(final,s,'result')
    for k in ('groups','quality'):
        if k in final: require(final[k]==draft[k],'changed '+k)
    if final.get('status') in ('partial','failed') or final.get('pending') or final.get('unfilled'):
        print('Unresolved fields or status')
        return 2
    print('Basic structure checked. Review scientific content and unsupported schema constraints manually.')
    return 0

parser=argparse.ArgumentParser()
parser.add_argument('--input',type=Path,default=Path('/input'))
parser.add_argument('--out',type=Path,default=Path('/app/output'))
parser.add_argument('--final',type=Path)
args=parser.parse_args()
root,out=args.input.resolve(),args.out
try:
    sys.exit(check())
except Exception as e:
    print(type(e).__name__,str(e),file=sys.stderr)
    sys.exit(1)
