import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from aecs import AECS, AECSError

class CrashTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.base=Path(self.temp.name); self.root=self.base/'project'; self.root.mkdir(); (self.root/'source').write_text('v1'); self.path=self.base/'state.db'
    def tearDown(self): self.temp.cleanup()
    def make(self,n=1,kind='test',argv=None):
        req=[{'id':f'r{i}','text':f'requirement {i}'} for i in range(n)]
        tasks=[{'id':f't{i}','description':f'task {i}','priority':n-i,'requirements':[f'r{i}'],'criteria':[{'id':f'c{i}','description':'check','kind':kind,'spec':{'argv':argv or [sys.executable,'-c','pass']}}]} for i in range(n)]
        return AECS.init(self.path,self.root,'original request',req,tasks)
    def finish(self,a,i):
        t=f't{i}'; a.start(t); a.transition(t,'IMPLEMENTED'); a.transition(t,'VERIFYING'); result=a.verify(f'c{i}'); self.assertTrue(result['passed']); a.transition(t,'DONE')
    def test_01_partial_seven_of_ten(self):
        a=self.make(10)
        for i in range(7): self.finish(a,i)
        self.assertEqual(a.gate()['result'],'FAIL'); self.assertEqual(a.next()['id'],'t7'); a.close()
    def test_02_claim_is_not_evidence(self):
        a=self.make(); a.start('t0'); a.transition('t0','IMPLEMENTED'); a.transition('t0','VERIFYING')
        with self.assertRaises(AECSError): a.transition('t0','DONE')
        self.assertEqual(a.gate()['result'],'FAIL'); a.close()
    def test_03_missing_integration(self):
        a=self.make(2); self.finish(a,0)
        self.assertEqual(a.gate()['result'],'FAIL'); a.close()
    def test_04_requirement_loss(self):
        a=self.make(); a.db.execute('DELETE FROM links');
        self.assertEqual(a.gate()['result'],'INVALID')
        a.close()
    def test_05_process_kill(self):
        a=self.make(); a.start('t0'); a.checkpoint('started','inspect in progress'); a.close()
        script='from aecs import AECS; import time,sys; a=AECS(sys.argv[1]); print("ready",flush=True); time.sleep(60)'
        proc=subprocess.Popen([sys.executable,'-c',script,str(self.path)],stdout=subprocess.PIPE,text=True)
        self.assertEqual(proc.stdout.readline().strip(),'ready'); proc.kill(); proc.wait(timeout=5); proc.stdout.close()
        a=AECS(self.path); self.assertEqual(a.resume()['unfinished'][0]['status'],'IN_PROGRESS'); a.close()
    def test_06_empty_context_recovery(self):
        a=self.make(); a.checkpoint('last checkpoint','do task'); a.close(); a=AECS(self.path)
        r=a.resume(); self.assertEqual(r['goal'],'original request'); self.assertEqual(r['checkpoint']['next_action'],'do task'); a.close()
    def test_07_blocked_independent(self):
        a=self.make(2); a.start('t0'); a.transition('t0','BLOCKED','missing resource','obtain resource')
        self.assertEqual(a.next()['id'],'t1'); self.finish(a,1); self.assertEqual(a.gate()['result'],'BLOCKED'); a.close()
    def test_08_retries(self):
        a=self.make(argv=[sys.executable,'-c','raise SystemExit(1)']); a.start('t0'); a.transition('t0','IMPLEMENTED'); a.transition('t0','VERIFYING'); self.assertFalse(a.verify('c0')['passed'])
        a.retry('t0','approach A','failure'); a.transition('t0','FAILED')
        with self.assertRaises(AECSError): a.retry('t0','approach A','failure')
        self.assertEqual(a.retry('t0','approach B','failure')['status'],'IN_PROGRESS'); a.transition('t0','FAILED')
        self.assertEqual(a.retry('t0','approach C','failure'),{'status':'IN_PROGRESS','attempts':3}); a.transition('t0','FAILED')
        self.assertEqual(a.retry('t0','approach D','failure'),{'status':'BLOCKED','attempts':3})
        self.assertEqual(a.db.execute('SELECT count(*) FROM attempts').fetchone()[0],3); a.close()
    def test_09_weaken_criteria(self):
        a=self.make(); a.db.execute("UPDATE criteria SET description='always pass'")
        self.assertEqual(a.status()['gate'],'INVALID')
        a.close()
    def test_10_stale_result(self):
        a=self.make(); self.finish(a,0); self.assertEqual(a.gate()['result'],'PASS'); (self.root/'source').write_text('v2')
        self.assertEqual(a.gate()['result'],'FAIL'); a.transition('t0','VERIFYING'); a.verify('c0'); a.transition('t0','DONE'); self.assertEqual(a.gate()['result'],'PASS'); a.close()
    def test_11_corrupted_db(self):
        a=self.make(); a.close(); self.path.write_bytes(b'not sqlite')
        with self.assertRaises(AECSError): AECS(self.path)
    def test_12_concurrent_processes(self):
        a=self.make(2); a.close()
        script='from aecs import AECS; import sys; a=AECS(sys.argv[1]); a.start(sys.argv[2]); a.close()'
        ps=[subprocess.Popen([sys.executable,'-c',script,str(self.path),f't{i}']) for i in range(2)]
        self.assertEqual([p.wait(timeout=15) for p in ps],[0,0]); a=AECS(self.path); self.assertEqual([x['status'] for x in a.list_tasks()],['IN_PROGRESS','IN_PROGRESS']); a.close()
    def test_13_replay_done(self):
        a=self.make(); self.finish(a,0)
        with self.assertRaises(AECSError): a.start('t0')
        a.close()
    def test_14_timeout(self):
        a=self.make(argv=[sys.executable,'-c','import time; time.sleep(10)']); a.start('t0'); a.transition('t0','IMPLEMENTED'); a.transition('t0','VERIFYING'); self.assertFalse(a.verify('c0',timeout=1)['passed']); self.assertEqual(a.list_tasks()[0]['status'],'FAILED'); a.close()
    def test_15_all_completed(self):
        a=self.make(2); self.finish(a,0); self.finish(a,1); self.assertEqual(a.gate()['result'],'PASS'); a.close()
    def test_hermes_hook_adapter(self):
        from unittest.mock import patch
        from aecs import hermes_hook
        a=self.make()
        with patch.dict(os.environ,{'AECS_DB':str(self.path)}):
            self.assertEqual(hermes_hook.check()['action'],'continue')
            self.finish(a,0)
            self.assertIsNone(hermes_hook.check())
        class Context:
            def register_hook(self,name,callback): self.name=name; self.callback=callback
        ctx=Context(); hermes_hook.register(ctx); self.assertEqual(ctx.name,'pre_verify'); self.assertIs(ctx.callback,hermes_hook.check)
        a.close()
    def test_dependencies_cycle_rejected(self):
        r=[{'id':'r','text':'x'}]; c=[{'id':'c','description':'x','kind':'artifact','spec':{'path':'source'}}]; t=[{'id':'a','description':'a','criteria':c,'dependencies':['a']}]
        with self.assertRaises(AECSError): AECS.init(self.path,self.root,'request',r,t)
    def test_cli_e2e(self):
        plan={'request':'goal','requirements':[{'id':'r','text':'requirement'}],'tasks':[{'id':'t','description':'task','requirements':['r'],'criteria':[{'id':'c','description':'artifact','kind':'artifact','spec':{'path':'source'}}]}]}; path=self.base/'plan.json'; path.write_text(json.dumps(plan))
        def run(*args):
            p=subprocess.run([sys.executable,'-m','aecs','--db',str(self.path),*args],capture_output=True,text=True); self.assertEqual(p.returncode,0,p.stderr); return json.loads(p.stdout)
        run('init','--root',str(self.root),'--plan',str(path)); run('start','t'); run('transition','t','IMPLEMENTED'); run('transition','t','VERIFYING'); self.assertTrue(run('verify','c')['passed']); run('transition','t','DONE'); self.assertEqual(run('gate')['result'],'PASS')

if __name__=='__main__': unittest.main()
