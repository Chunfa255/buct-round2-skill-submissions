import json, sqlite3, subprocess, sys, tempfile, unittest
from pathlib import Path
P = Path(__file__).resolve().parent
class TestSQL(unittest.TestCase):
    def invoke(self, query, **options):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            db = sqlite3.connect(d/'input.sqlite')
            db.executescript("CREATE TABLE units(uid TEXT, grp TEXT); CREATE TABLE readings(uid TEXT, val REAL);"
                "INSERT INTO units VALUES ('a1','A'),('a2','A'),('b1','B'),('b2','B');"
                "INSERT INTO readings VALUES ('a1',1),('a1',2),('a2',2),('a2',3),('b1',5),('b1',6),('b2',6),('b2',7);")
            db.close()
            cfg=dict(case_id='sql-grain', unit='mV', id='id', group='grp', value='val',
                     design='independent', base_table='units', base_unit_key='uid', sql_query=query)
            cfg.update(options)
            (d/'rules.json').write_text(json.dumps(cfg))
            p=subprocess.run([sys.executable,'-B',str(P.parent/'analyze.py'),str(d/'input.sqlite'),
                              str(d/'rules.json'),str(d/'out')],capture_output=True)
            return p.returncode,json.loads((d/'out'/'result.json').read_text())
    def test_preserved_total_with_fanout(self):
        query="SELECT u.uid AS id,grp,val FROM units u JOIN readings r ON u.uid=r.uid WHERE u.uid IN ('a1','b1')"
        _,after=self.invoke(query)
        self.assertIn('join_fanout_blocked',after['issues'])
        self.assertEqual(after['sql_evidence']['repeated_output_units'],2)
    def test_generated_ids_without_base(self):
        query="SELECT uid || '-' || rowid AS id, 'A' AS grp,val FROM readings"
        _,after=self.invoke(query,base_table=None)
        self.assertIn('join_fanout_blocked',after['issues'])
    def test_valid_aggregate(self):
        query="SELECT u.uid AS id,grp,AVG(val) AS val FROM units u JOIN readings r ON u.uid=r.uid GROUP BY u.uid,grp"
        rc,result=self.invoke(query)
        self.assertEqual(rc,0)
        self.assertEqual(result['included'],4)
        self.assertTrue(result['sql_evidence']['grain_verified'])
if __name__=='__main__':
    unittest.main(verbosity=2)
