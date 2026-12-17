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
 def q(n):return st.norm.ppf((np.arange(n)+.5)/n)
 a,b,c=3+8*q(30),q(300),q(300)+.03
 for choice,eq in [('classical_anova',True),('welch_anova',False), (None,False)]:
  r=run(choice or 'default',{'A':a,'B':b,'C':c},{'omnibus_method':choice} if choice else {})
  if eq:
   ref=st.f_oneway(a,b,c)
   assert near(r['omnibus']['f'],ref.statistic) and near(r['omnibus']['p'],ref.pvalue)
  else:
   # Independent SciPy 1.17 Welch reference (production pins SciPy 1.13).
   assert r['omnibus']['method'] == 'Welch one-way ANOVA'
   assert near(r['omnibus']['p'],0.1234457534967559)
  ps=[st.ttest_ind(g,h,equal_var=False).pvalue for g,h in [(a,b),(a,c),(b,c)]]
  order=np.argsort(ps)
  adj=np.maximum.accumulate(np.minimum(1,np.asarray(ps)[order]*[3,2,1]))
  assert all(near(r['results'][i]['p'],ps[i]) and near(r['results'][i]['p_adjusted'],j) for i,j in zip(order,adj))
 print('3 omnibus CLI regressions passed')
