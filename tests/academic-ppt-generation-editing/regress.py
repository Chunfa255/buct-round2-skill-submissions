from pathlib import Path as P
import json,subprocess,sys,os,shutil,fitz,hashlib
from pptx import Presentation
from pptx.util import Inches as I
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.dml.color import RGBColor
from PIL import Image,ImageDraw
from zipfile import ZipFile
from copy import deepcopy
cli=P(sys.argv[1]).resolve()/'deck.py'
r=P('repair')/sys.argv[2];r.mkdir();os.chdir(r)
os.environ['PATH']=str(P.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies/bin/override')+':'+os.environ['PATH']
def put(f,d):P(f).write_text(json.dumps(d,indent=2))
def get(f):return json.loads(P(f).read_text())
def run(*a):
 q=subprocess.run([sys.executable,str(cli),*a],capture_output=True,text=True)
 with open('trace.log','a') as f:print(a,q.returncode,q.stdout,q.stderr,file=f)
 return q.returncode
results={}
def test(k,v):results[k]=bool(v);print(k,bool(v),flush=True)
def slide(pr,title):
 s=pr.slides.add_slide(pr.slide_layouts[5]);s.shapes.title.text=title;s.notes_slide.notes_text_frame.text='Bench data only.';return s
src='Bench data only. Rate (Hz): Alpha 6, Beta 9. Images A, B and C are schematic labels.'
P('facts.txt').write_text(src)
pr=Presentation();slide(pr,'Rates');s=pr.slides[0]
cd=CategoryChartData();cd.categories=['Alpha','Beta'];cd.add_series('Rate (Hz)',(6,9))
s.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED,I(1),I(2),I(7),I(4),cd)
s=slide(pr,'Table');t=s.shapes.add_table(3,2,I(1),I(2),I(7),I(3)).table
t.cell(0,0).merge(t.cell(0,1));t.cell(0,0).text='Rate';run2=t.cell(0,0).text_frame.paragraphs[0].add_run();run2.text=' (Hz)';run2.font.italic=True
t.cell(0,0).fill.solid();t.cell(0,0).fill.fore_color.rgb=RGBColor(10,90,110);t.rows[0].height=I(1.5)
for i,(k,v) in enumerate([('Alpha','6'),('Beta','9')],1):t.cell(i,0).text=k;t.cell(i,1).text=v
s=slide(pr,'Schematics')
for j,c in enumerate('ABC'):
 img=Image.new('RGB',(320,160),['navy','teal','purple'][j]);ImageDraw.Draw(img).text((130,40),c,font_size=65);img.save(c+'.png')
 if j<2:s.shapes.add_picture(c+'.png',I(1+j*3),I(2),I(2.5))
pr.save('old.pptx')
w=Presentation();w.slide_width=I(13.33);w.save('wide.pptx')
p=Presentation();slide(p,'Draft');p.save('start.pptx')
row=lambda title:dict(layout=5,role='result',claim=title,slots={'p0':title},reason='new title',sources=[dict(file='facts.txt',quote=src,locator='line 1')])
plan=dict(case_id='synthetic',audience='lab',minutes=2,mode='adapt',deck='wide.pptx',source_deck='old.pptx',count=3,pages=[row('Rates'),row('Table'),row('Images A, B and C')])
plan['pages'][2]['picture']=dict(box=[9,2,3,2],caption='Images A, B and C',file='C.png')
put('case.json',dict(case_id='synthetic',output_contract={'fields':[dict(name='deliverables',type='object',required=['pptx','pdf'],properties={'pptx':{'type':'string'},'pdf':{'type':'string'}}),dict(name='roles',type='array',items={'enum':['result']})]}))
def build(p,v,*args):
 put(v+'.json',p);return run('build',v+'.json',v,'--case','case.json',*args)
assert not build(plan,'build')
a=Presentation('build/deck.pptx')
chart=next((s.chart for s in a.slides[0].shapes if s.has_chart),None)
test('editable-chart',chart and list(chart.series[0].values)==[6,9] and chart.part.chart_workbook.xlsx_part.blob==pr.slides[0].shapes[1].chart.part.chart_workbook.xlsx_part.blob)
tt=next(s.table for s in a.slides[1].shapes if s.has_table)
test('merged-format',tt.cell(0,0).span_width==2 and tt.cell(0,0).text_frame.paragraphs[0].runs[1].font.italic and tt.cell(0,0).fill.fore_color.rgb==RGBColor(10,90,110) and abs(tt.rows[0].height/tt.rows[1].height-1.5)<.001)
def pics(pr):return {s.image.blob for s in pr.slides[2].shapes if hasattr(s,'image')}
test('new-picture',pics(a)=={P(c+'.png').read_bytes() for c in 'ABC'})
rep=deepcopy(plan);rep['pages'][2]['picture']['replace_source']='s3'
test('replace-one',not build(rep,'replace','--no-render') and pics(Presentation('replace/deck.pptx'))=={P(c+'.png').read_bytes() for c in 'BC'})
e=dict(plan,mode='edit',deck='start.pptx',count=1,pages=[row('Bench data only.')]);del e['source_deck']
test('untouched-notes',not build(e,'edit','--no-render') and ZipFile('start.pptx').read('ppt/notesSlides/notesSlide1.xml')==ZipFile('edit/deck.pptx').read('ppt/notesSlides/notesSlide1.xml'))
pr.slides[0].shapes.add_ole_object('facts.txt','Package',I(1),I(1));pr.save('unsupported.pptx')
test('unsupported',build(dict(plan,source_deck='unsupported.pptx'),'ole','--no-render') and 'unsupported' in str(get('ole/result.json')).lower() and not P('ole/deck.pptx').exists())
for k in ['clean','missing','empty','stale','badpdf','badpng','wrongpng','nested','enum','nestedtype','wrongdiff','wrongdeck']:
 d=P(k);shutil.copytree('build',d)
 vals={'deliverables':dict(pptx='deck.pptx',pdf='deck.pdf'),'roles':['result']}
 if k=='missing':(d/'checks.json').unlink()
 if k=='empty':put(d/'checks.json',{})
 if k=='stale':
  ch=get(d/'checks.json');ch['unmatched_numbers']={'1':['9876']};put(d/'checks.json',ch)
 if k=='badpdf':
  doc=fitz.open()
  for i in range(3):doc.new_page().insert_text((20,100),'stale')
  doc.save(d/'deck.pdf')
 if k=='badpng':(d/'page-1.png').write_text('broken')
 if k=='wrongpng':shutil.copyfile(d/'page-2.png',d/'page-1.png')
 if k=='nested':vals['deliverables']={}
 if k=='enum':vals['roles']=['typo']
 if k=='nestedtype':vals['deliverables']['pdf']=2
 if k=='wrongdiff':put(d/'diff.json',[])
 if k=='wrongdeck':shutil.copyfile('old.pptx',d/'deck.pptx')
 put('vals.json',vals)
 rc=run('finalize',k,'--case','case.json','--status','ok','--reviewed-pages','1,2,3','--review-note','synthetic validation probe','--values','vals.json','--acknowledge-warnings')
 test(k,(rc==0 and get(d/'result.json')['status']=='ok') if k=='clean' else (rc!=0 and get(d/'result.json')['status']=='partial'))
put('results.json',results)

