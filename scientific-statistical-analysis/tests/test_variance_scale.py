import csv,json,pathlib,subprocess,sys,tempfile,math
import numpy as np
import scipy.stats as st
program=pathlib.Path(__file__).resolve().parents[1] / 'analyze.py'
with tempfile.TemporaryDirectory(prefix='regression-') as home:
 d=pathlib.Path(home)
 def run(name, groups, flags={}):
  dat=d/(name+'.csv')
  with dat.open('w') as f:
   w=csv.writer(f);w.writerow(['id','g','v'])
   for g,a in groups.items():
    for i,x in enumerate(a):w.writerow([g+str(i),g,x])
  cfg=d/(name+'.json')
  cfg.write_text(json.dumps(dict(case_id=name,id='id',group='g',value='v',unit='V',design='independent')|flags))
  out=d/name
  p=subprocess.run([sys.executable,'-B',str(program),str(dat),str(cfg),str(out)],capture_output=True,text=True)
  assert p.returncode==0,(name,p.returncode,p.stdout,p.stderr)
  return json.loads((out/'result.json').read_text())
 def near(a,b):return math.isclose(a,b,abs_tol=2e-12,rel_tol=2e-11)
 z=np.arange(4,dtype=float)
 p=st.ttest_ind(z,z+1,equal_var=False).pvalue
 for scale in (1e-100,1.,1e100):
  r=run(f'scale{scale}',{'A':z*scale,'B':(z+1)*scale})
  assert r['status']=='ok' and near(r['results'][0]['p'],p)
 x=np.arange(6)*.03+1e12
 r=run('offset',{'A':x,'B':x+.1})
 assert r['status']=='ok' and not any(k['zero_variance'] for k in r['summary'].values())
 r=run('constant',{'A':np.ones(5),'B':z})
 assert r['status']=='undetermined' and len(r['results'])==0
 print('5 numeric CLI regressions passed')
