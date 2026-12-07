import os
from pathlib import Path
import tempfile
import unittest

from aecs import AECS

class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)/'project'; self.root.mkdir(); self.db=Path(self.tmp.name)/'state.db'
        self.a=AECS.init(self.db,self.root,'Create result',[{'id':'R','text':'result exists'}],[{'id':'T','description':'write result','requirements':['R'],'criteria':[{'id':'C','description':'result exists','kind':'artifact','spec':{'path':'result.txt'}}]}])
    def tearDown(self): self.a.close(); self.tmp.cleanup()
    def test_final_answer_does_not_end_unfinished_work(self):
        from aecs.controller import Controller
        calls=[]
        def agent(context):
            calls.append(context)
            if len(calls)==2: (self.root/'result.txt').write_text('done')
            return {'message':'done','implemented':len(calls)==2}
        c=Controller(self.a,agent,limits={'iterations':3,'model_calls':3})
        result=c.run()
        self.assertEqual(result['result'],'PASS'); self.assertEqual(len(calls),2)
    def test_reserve_token_budget_before_call(self):
        from aecs.controller import Controller
        class Agent:
            calls=0
            def reserve_usage(self): return {'tokens':4}
            def __call__(self,context): self.calls+=1; return {'implemented':False,'usage':{'tokens':4}}
        agent=Agent(); result=Controller(self.a,agent,{'iterations':3,'model_calls':3,'tokens':5}).run()
        self.assertEqual(result['result'],'BLOCKED'); self.assertEqual(agent.calls,1)
    def test_unknown_token_reservation_fails_closed(self):
        from aecs.controller import Controller
        calls=[]
        def agent(context): calls.append(1); return {'usage':{'tokens':1}}
        result=Controller(self.a,agent,{'iterations':2,'model_calls':2,'tokens':10}).run()
        self.assertEqual(result['result'],'BLOCKED'); self.assertEqual(calls,[])
    def test_wall_budget_stops_agent_call(self):
        import sys,time
        from aecs.controller import Controller
        from aecs.adapters import CommandAgent
        script=self.root/'slow.py'; script.write_text("import time;time.sleep(5)\n")
        agent=CommandAgent([sys.executable,str(script)],str(self.root),timeout=10)
        begin=time.monotonic(); result=Controller(self.a,agent,{'iterations':2,'model_calls':2,'wall_seconds':0.3}).run(); elapsed=time.monotonic()-begin
        self.assertEqual(result['result'],'BLOCKED'); self.assertLess(elapsed,2); self.assertIn('wall',result['reason'])
    def test_budget_survives_restart(self):
        from aecs.controller import Controller
        calls=[]
        def agent(context): calls.append(context); return {'message':'done'}
        c=Controller(self.a,agent,limits={'iterations':1,'model_calls':1})
        self.assertEqual(c.run()['result'],'BLOCKED'); self.a.close(); self.a=AECS(self.db)
        c=Controller(self.a,agent,limits={'iterations':1,'model_calls':1})
        self.assertEqual(c.run()['result'],'BLOCKED'); self.assertEqual(len(calls),1)
    def test_controller_concurrent_lock(self):
        import fcntl
        from aecs.controller import Controller
        lock=open(str(self.db)+'.controller.lock','a+')
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            result=Controller(self.a,lambda ctx: {},{'iterations':1,'model_calls':1}).run()
            self.assertEqual(result['result'],'BLOCKED'); self.assertEqual(result['reason'],'controller already running')
        finally: lock.close()
    def test_crash_between_external_effect_and_commit(self):
        import subprocess,sys
        from aecs.operations import Operations
        code="from aecs import AECS\nfrom aecs.operations import Operations\nimport sys,pathlib,time\na=AECS(sys.argv[1]);o=Operations(a);i=o.prepare('write','stable',True);o.begin(i);pathlib.Path(sys.argv[2]).write_text('done');print('ready',flush=True);time.sleep(30)\n"
        p=subprocess.Popen([sys.executable,'-c',code,str(self.db),str(self.root/'remote')],stdout=subprocess.PIPE,text=True)
        try:
            self.assertEqual(p.stdout.readline().strip(),'ready'); p.kill(); p.wait(timeout=5)
        finally:
            if p.poll() is None: p.kill(); p.wait(timeout=5)
            p.stdout.close()
        result=Operations(self.a).recover({'write':lambda key:{'status':'SUCCEEDED' if (self.root/'remote').exists() else 'UNKNOWN','evidence':'remote file checked'}})
        self.assertEqual(result,[]); self.assertEqual(self.a.db.execute('SELECT state FROM operations').fetchone()['state'],'RECONCILED')
    def test_operation_reconciles_against_external_state(self):
        from aecs.operations import Operations
        ops=Operations(self.a); op=ops.prepare('publish','key1',irreversible=True); ops.begin(op)
        external=self.root/'external-key1'; external.write_text('created')
        def check(key):
            path=self.root/('external-'+key)
            return {'status':'SUCCEEDED' if path.exists() else 'UNKNOWN','evidence':'artifact observed'}
        unknown=ops.recover({'publish':check})
        self.assertEqual(unknown,[])
        row=self.a.db.execute('SELECT state,result FROM operations WHERE id=?',(op,)).fetchone()
        self.assertEqual(row['state'],'RECONCILED'); self.assertIn('SUCCEEDED',row['result'])
        with self.assertRaises(Exception): ops.begin(op)
    def test_unknown_operation_allows_independent_task(self):
        from aecs.operations import Operations
        from aecs.scope import Scope
        from aecs.controller import Controller
        Scope(self.a).add_tasks([{'id':'T2','description':'independent','requirements':['R'],'criteria':[{'id':'C2','description':'out exists','kind':'artifact','spec':{'path':'out'}}]}],reason='test')
        ops=Operations(self.a); self.a.start('T'); op=ops.prepare('publish','key-independent',True,task_id='T'); ops.begin(op)
        def agent(context):
            self.assertEqual(context['task']['id'],'T2'); (self.root/'out').write_text('done'); return {'implemented':True}
        result=Controller(self.a,agent,{'iterations':2,'model_calls':2}).run()
        self.assertEqual(self.a._task('T2')['status'],'DONE'); self.assertEqual(self.a._task('T')['status'],'BLOCKED'); self.assertEqual(result['result'],'BLOCKED')
    def test_operation_prepare_is_idempotent(self):
        from aecs.operations import Operations
        ops=Operations(self.a); first=ops.prepare('publish','key-1',True)
        self.assertEqual(first,ops.prepare('publish','key-1',True))
        with self.assertRaises(Exception): ops.prepare('different','key-1',True)
        self.assertEqual(self.a.db.execute('SELECT COUNT(*) FROM operations').fetchone()[0],1)
    def test_external_unknown_not_replayed(self):
        from aecs.operations import Operations
        ops=Operations(self.a); op=ops.prepare('publish','stable-key',irreversible=True); ops.begin(op)
        ops2=Operations(self.a); self.assertEqual(ops2.recover()[0]['state'],'UNKNOWN')
        with self.assertRaises(Exception): ops2.begin(op)
    def test_provider_adapter_parses_simulated_response(self):
        import io,json
        from unittest.mock import patch
        from aecs.provider import OpenAIResponses
        body={'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':'hello'}]}],'usage':{'total_tokens':11}}
        with patch.dict(os.environ,{'OPENAI_API_KEY':'test-only'}), patch('urllib.request.urlopen',return_value=io.BytesIO(json.dumps(body).encode())):
            answer=OpenAIResponses('test-model')({'task':'example'})
        self.assertEqual(answer['usage']['tokens'],11); self.assertFalse(answer['implemented']); self.assertEqual(answer['message'],'hello')
    def test_provider_error_classification(self):
        from aecs.provider import classify_error
        self.assertEqual(classify_error(401,{}),'AUTH')
        self.assertEqual(classify_error(429,{'error':{'code':'insufficient_quota'}}),'QUOTA')
        self.assertEqual(classify_error(429,{'error':{'code':'rate_limit_exceeded'}}),'RATE_LIMIT')
        self.assertEqual(classify_error(400,{'error':{'code':'context_length_exceeded'}}),'CONTEXT_LIMIT')
        self.assertEqual(classify_error(503,{}),'UNAVAILABLE')
    def test_known_secrets_are_rejected_before_initialization(self):
        from unittest.mock import patch
        from aecs import AECSError
        other=self.db.with_name('new.db')
        with patch.dict(os.environ,{'TEST_PASSWORD':'unique-secret-value'}):
            with self.assertRaises(AECSError): AECS.init(other,self.root,'unique-secret-value',[{'id':'R','text':'r'}],[{'id':'T','description':'t','criteria':[{'id':'C','description':'c','kind':'artifact','spec':{'path':'x'}}]}])
        self.assertFalse(other.exists())
    def test_checkpoint_does_not_store_known_secret(self):
        from unittest.mock import patch
        with patch.dict(os.environ,{'TEST_PASSWORD':'known-sensitive-pass'}): self.a.checkpoint('observed known-sensitive-pass','continue')
        row=self.a.db.execute('SELECT note FROM checkpoints ORDER BY seq DESC LIMIT 1').fetchone()
        self.assertNotIn('known-sensitive-pass',row['note']); self.assertIn('[REDACTED]',row['note'])
    def test_verification_output_captured_and_known_secret_redacted(self):
        import sys
        from unittest.mock import patch
        self.a.close(); self.db.unlink()
        code="import os,sys; print(os.environ['TEST_PASSWORD']); print('warning', file=sys.stderr)"
        self.a=AECS.init(self.db,self.root,'run',[{'id':'R','text':'test'}],[{'id':'T','description':'run test','requirements':['R'],'criteria':[{'id':'C','description':'test','kind':'test','spec':{'argv':[sys.executable,'-c',code]}}]}])
        self.a.start('T'); self.a.transition('T','IMPLEMENTED'); self.a.transition('T','VERIFYING')
        with patch.dict(os.environ,{'TEST_PASSWORD':'sensitive-test-value'}): result=self.a.verify('C')
        row=self.a.db.execute('SELECT stdout,stderr FROM evidence_outputs WHERE evidence_id=?',(result['id'],)).fetchone()
        self.assertNotIn('sensitive-test-value',row['stdout']); self.assertIn('[REDACTED]',row['stdout']); self.assertIn('warning',row['stderr'])
    def test_cli_run_adapter(self):
        import sys, subprocess, json
        script=self.root/'worker.py'; script.write_text("import json,sys,pathlib\njson.load(sys.stdin)\npathlib.Path('result.txt').write_text('done')\nprint(json.dumps({'implemented':True}))\n")
        result=subprocess.run([sys.executable,'-m','aecs','--db',str(self.db),'run','--iterations','2','--calls','2','--',sys.executable,str(script)],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr); self.assertEqual(json.loads(result.stdout)['result'],'PASS')
    def test_subprocess_adapter_executes_real_task(self):
        from aecs.controller import Controller
        from aecs.adapters import CommandAgent
        import sys
        script=self.root/'worker.py'; script.write_text("import json,sys,pathlib\njson.load(sys.stdin)\npathlib.Path('result.txt').write_text('done')\nprint(json.dumps({'implemented':True}))\n")
        agent=CommandAgent([sys.executable,str(script)],cwd=str(self.root),timeout=5)
        self.assertEqual(Controller(self.a,agent,{'iterations':3,'model_calls':3}).run()['result'],'PASS')
    def test_approved_scope_change_invalidates_evidence(self):
        from aecs.scope import Scope
        (self.root/'result.txt').write_text('done'); self.a.start('T'); self.a.transition('T','IMPLEMENTED'); self.a.transition('T','VERIFYING'); self.a.verify('C'); self.a.transition('T','DONE')
        s=Scope(self.a); proposal=s.propose('R','result exists and is readable','Clarify requirement')
        self.assertEqual(self.a.gate()['result'],'PASS')
        with self.assertRaises(Exception): s.apply(proposal,approval='')
        s.apply(proposal,approval='User approved')
        self.assertNotEqual(self.a.gate()['result'],'PASS'); self.assertEqual(self.a._task('T')['status'],'VERIFYING')
        self.assertEqual(len(s.history()),2)
        # Scope amendments now require an explicit updated acceptance criterion.
        self.a.verify('C')
        with self.assertRaises(Exception): self.a.transition('T','DONE')
        s.revise_criteria(proposal,[{'id':'C','description':'result is readable','kind':'test',
            'spec':{'argv':[__import__('sys').executable,'-c',"from pathlib import Path; Path('result.txt').read_text()"]}}],approval='User approved criterion')
        self.a.verify('C'); self.a.transition('T','DONE'); self.assertEqual(self.a.gate()['result'],'PASS')
    def test_forged_evidence_missing_metadata_cannot_pass(self):
        self.a.db.execute("INSERT INTO evidence VALUES ('fake','C','T','automatic',1,0,'[]',?,0,'fake')",(__import__('aecs.core',fromlist=['project_hash']).project_hash(self.root),))
        self.a.db.execute("UPDATE tasks SET status='DONE' WHERE id='T'")
        self.assertNotEqual(self.a.gate()['result'],'PASS')
    def test_evidence_contains_test_file_version(self):
        import hashlib,sys
        self.a.close(); self.db.unlink(); check=self.root/'check.py'; check.write_text('print(42)')
        self.a=AECS.init(self.db,self.root,'test',[{'id':'R','text':'check'}],[{'id':'T','description':'check','requirements':['R'],'criteria':[{'id':'C','description':'run','kind':'test','spec':{'argv':[sys.executable,'check.py']}}]}])
        self.a.start('T'); self.a.transition('T','IMPLEMENTED'); self.a.transition('T','VERIFYING'); ev=self.a.verify('C')
        row=self.a.db.execute('SELECT test_files FROM evidence_metadata WHERE evidence_id=?',(ev['id'],)).fetchone()
        self.assertIn(hashlib.sha256(check.read_bytes()).hexdigest(),row['test_files'])
    def test_stale_evidence_cannot_be_resurrected_by_reverting_source(self):
        path=self.root/'result.txt'; path.write_text('original'); self.a.start('T'); self.a.transition('T','IMPLEMENTED'); self.a.transition('T','VERIFYING'); self.a.verify('C'); self.a.transition('T','DONE')
        path.write_text('changed'); self.assertEqual(self.a.gate()['result'],'FAIL')
        path.write_text('original'); self.assertEqual(self.a.gate()['result'],'FAIL')
        self.a.transition('T','VERIFYING'); self.a.verify('C'); self.a.transition('T','DONE'); self.assertEqual(self.a.gate()['result'],'PASS')
    def test_evidence_has_criterion_and_artifact_hashes(self):
        import hashlib
        (self.root/'result.txt').write_text('done'); self.a.start('T'); self.a.transition('T','IMPLEMENTED'); self.a.transition('T','VERIFYING')
        result=self.a.verify('C')
        meta=self.a.db.execute('SELECT * FROM evidence_metadata WHERE evidence_id=?',(result['id'],)).fetchone()
        self.assertEqual(meta['artifact_sha256'],hashlib.sha256(b'done').hexdigest()); self.assertTrue(meta['criterion_sha256'])
    def test_gate_cli_invalid_on_corruption(self):
        import json,subprocess,sys
        self.a.close(); self.db.write_bytes(b'broken')
        result=subprocess.run([sys.executable,'-m','aecs','--db',str(self.db),'gate'],capture_output=True,text=True)
        self.assertEqual(result.returncode,1); self.assertEqual(json.loads(result.stdout)['result'],'INVALID')
        self.a=AECS.init(self.db.with_name('replacement.db'),self.root,'request',[{'id':'R','text':'x'}],[{'id':'T','description':'x','requirements':['R'],'criteria':[{'id':'C','description':'x','kind':'artifact','spec':{'path':'x'}}]}])
    def test_cli_isolated_agent(self):
        import sys,subprocess,json
        script=self.root/'worker.py'; script.write_text("import json,sys,pathlib\njson.load(sys.stdin)\npathlib.Path('result.txt').write_text('done')\nprint(json.dumps({'implemented':True}))\n")
        result=subprocess.run([sys.executable,'-m','aecs','--db',str(self.db),'run','--iterations','2','--calls','2','--isolated','--','/usr/bin/python3','/workspace/worker.py'],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr); self.assertEqual(json.loads(result.stdout)['result'],'PASS')
    def test_isolated_agent_cannot_read_controller_database(self):
        from aecs.controller import Controller
        from aecs.adapters import IsolatedCommandAgent
        script=self.root/'worker.py'
        script.write_text("import json,sys,pathlib,os\njson.load(sys.stdin)\np=pathlib.Path("+repr(str(self.db))+")\nassert not p.exists(), 'database visible'\nassert 'AECS_DB' not in os.environ\npathlib.Path('result.txt').write_text('isolated')\nprint(json.dumps({'implemented':True}))\n")
        agent=IsolatedCommandAgent(['/usr/bin/python3','/workspace/worker.py'],cwd=str(self.root),timeout=5)
        result=Controller(self.a,agent,{'iterations':2,'model_calls':2}).run()
        self.assertEqual(result['result'],'PASS',result)
        self.assertEqual((self.root/'result.txt').read_text(),'isolated')
    def test_isolated_agent_cannot_change_protected_checks(self):
        from aecs.adapters import IsolatedCommandAgent
        protected=self.root/'checks'; protected.mkdir(); (protected/'test.py').write_text('original')
        script=self.root/'probe.py'; script.write_text("import json,sys,pathlib\njson.load(sys.stdin)\ntry:\n pathlib.Path('checks/test.py').write_text('weakened')\nexcept OSError:\n print(json.dumps({'blocked':True}))\nelse:\n print(json.dumps({'blocked':False}))\n")
        agent=IsolatedCommandAgent(['/usr/bin/python3','/workspace/probe.py'],str(self.root),5,protected=['checks'])
        self.assertTrue(agent({})['blocked']); self.assertEqual((protected/'test.py').read_text(),'original')
    def test_isolated_agent_memory_limit(self):
        from aecs.adapters import IsolatedCommandAgent
        script=self.root/'memory.py'; script.write_text("import json,sys\njson.load(sys.stdin)\ntry:\n x=bytearray(256*1024*1024)\nexcept MemoryError:\n print(json.dumps({'limited':True}))\nelse:\n print(json.dumps({'limited':False}))\n")
        agent=IsolatedCommandAgent(['/usr/bin/python3','/workspace/memory.py'],str(self.root),5,memory_bytes=96*1024*1024)
        self.assertTrue(agent({})['limited'])
    def test_isolated_agent_cpu_limit(self):
        from aecs.adapters import IsolatedCommandAgent
        from aecs import AECSError
        script=self.root/'cpu.py'; script.write_text("import json,sys\njson.load(sys.stdin)\nwhile True: pass\n")
        agent=IsolatedCommandAgent(['/usr/bin/python3','/workspace/cpu.py'],str(self.root),5,cpu_seconds=1)
        with self.assertRaisesRegex(AECSError,'agent adapter exited'): agent({})
    def test_missing_project_root_is_invalid(self):
        import shutil
        shutil.rmtree(self.root)
        self.assertEqual(self.a.gate()['result'],'INVALID')
    def test_isolated_agent_has_no_host_approval_tty(self):
        from aecs.adapters import IsolatedCommandAgent
        script=self.root/'tty.py'; script.write_text("import json,sys\njson.load(sys.stdin)\ntry:\n f=open('/dev/tty','r+')\nexcept OSError:\n print(json.dumps({'blocked':True}))\nelse:\n f.close();print(json.dumps({'blocked':False}))\n")
        agent=IsolatedCommandAgent(['/usr/bin/python3','/workspace/tty.py'],str(self.root),5)
        self.assertTrue(agent({})['blocked'])
    def test_scope_approval_through_real_terminal(self):
        import errno,pty,select,sys,time
        from aecs.scope import Scope
        proposal=Scope(self.a).propose('R','approved requirement','user request')
        pid,master=pty.fork()
        if pid==0:
            os.execv(sys.executable,[sys.executable,'-m','aecs','--db',str(self.db),'scope-approve',proposal])
        output=b''; sent=False; deadline=time.monotonic()+5
        try:
            while time.monotonic()<deadline:
                if not select.select([master],[],[],0.2)[0]: continue
                try: chunk=os.read(master,4096)
                except OSError as e:
                    if e.errno==errno.EIO: break
                    raise
                if not chunk: break
                output+=chunk
                if not sent and b'to approve:' in output:
                    os.write(master,('APPROVE '+proposal+'\n').encode()); sent=True
            done,status=os.waitpid(pid,os.WNOHANG)
            if not done: os.kill(pid,9); os.waitpid(pid,0); self.fail('terminal approval timed out')
            self.assertTrue(sent,output.decode(errors='replace')); self.assertEqual(os.waitstatus_to_exitcode(status),0,output.decode(errors='replace'))
            self.assertEqual(self.a.requirements()[0]['text'],'approved requirement')
        finally:
            os.close(master)
    def test_scope_confirmation_rejects_nonterminal(self):
        from aecs.scope import Scope, confirm_on_terminal
        from io import StringIO
        scope=Scope(self.a); proposal=scope.propose('R','new request','user requested')
        with self.assertRaises(Exception): confirm_on_terminal(scope,proposal,StringIO('APPROVE '+proposal+'\n'))
        self.assertEqual(self.a.requirements()[0]['text'],'result exists')
    def test_scope_adds_work_without_changing_requirements(self):
        from aecs.scope import Scope
        original=self.a.requirements(); scope=Scope(self.a)
        task={'id':'T2','description':'additional check','parent':'T','priority':5,'requirements':['R'],'dependencies':['T'],'criteria':[{'id':'C2','description':'output exists','kind':'artifact','spec':{'path':'output'}}]}
        scope.add_tasks([task],reason='User requested additional work')
        self.assertEqual(self.a.requirements(),original); self.assertEqual(self.a._task('T2')['parent'],'T'); self.assertEqual(self.a.gate()['result'],'FAIL')
        self.assertEqual(len(scope.history()),2)
    def test_invalid_corrupted_scope(self):
        self.a.db.execute("UPDATE requirements SET text='changed'")
        from aecs.controller import checked_gate
        self.assertEqual(checked_gate(self.a)['result'],'INVALID')
