"""Synthetic illustration. Run with Python 3.9+ from a writable working directory."""
from pathlib import Path
import tempfile,sys,json,subprocess,sqlite3,csv
skill=Path(__file__).resolve().parents[1]
base=Path(tempfile.mkdtemp(prefix='analysis-example-',dir='.')).resolve()
root=base/'input'
root.mkdir()
def put(name,value):
    name.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf8')
put(root/'case.json',dict(case_id='synthetic-example',output_contract=['groups','quality','interpretation']))
(root/'task.md').write_text('Compare the medians of batch A and B. Verify SQL copy. Remove exact repeats.',encoding='utf8')
(root/'dictionary.md').write_text('ID is the sample ID, batch the group, mass in g. NA means missing.',encoding='utf8')
rows=[('1','A','2'),('2','A','4'),('3','B','5'),('4','B','7'),('4','B','7'),('5','A','NA')]
with (root/'samples.csv').open('w',newline='',encoding='utf8') as f:
    w=csv.writer(f)
    w.writerow(['ID','batch','mass'])
    w.writerows(rows)
with sqlite3.connect(root/'mirror.db') as c:
    c.execute('create table samples(ID text,batch text,mass text)')
    c.executemany('insert into samples values(?,?,?)',rows)
put(base/'plan.json',dict(primary={'file':'samples.csv'},dictionary=['dictionary.md'],basis='Per task.md; compare batches by mass in g.',value='mass',unit='g',group='batch',key=['ID'],missing=['','NA'],duplicates='drop_exact',compare={'file':'mirror.db','table':'samples','map':{x:x for x in ['ID','batch','mass']}}))
out=base/'output'
def run(name,*args):
    subprocess.run([sys.executable,str(skill/name),'--input',str(root),*map(str,args)],check=True)
run('analyze.py')
run('analyze.py','--plan',base/'plan.json','--out',out)
r=json.loads((out/'result.json').read_text(encoding='utf8'))
assert r['quality']['used']==4 and r['comparison']['primary_only']==r['comparison']['secondary_only']==0
a,b=[r['groups'][x]['median'] for x in 'AB']
assert (a,b)==(3,6)
put(out/'draft.json',r)
r['interpretation']=f'Median A {a} g, B {b} g. Descriptive only; two usable samples per batch.'
r['status']='ok'
for key in ('unfilled','pending'): r.pop(key)
put(base/'candidate.json',r)
run('verify.py','--out',out,'--final',base/'candidate.json')
put(out/'result.json',r)
print('Synthetic example verified',out)
