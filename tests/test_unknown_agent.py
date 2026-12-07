import tempfile, unittest
from pathlib import Path
from aecs import AECS
from aecs.controller import Controller

class UnknownAgentTests(unittest.TestCase):
    def test_provider_limit_blocks_run_without_another_model_call(self):
        from aecs.hermes_single import GatewaySingleAgent
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'work'; root.mkdir()
            a=AECS.init(Path(d)/'state.db',root,'work',[{'id':'R','text':'work'}],
                [{'id':tid,'description':'work','requirements':['R'], 'criteria':[
                    {'id':'C'+tid,'description':'result','kind':'artifact','spec':{'path':tid}}]}
                 for tid in ('T1','T2')])
            try:
                calls=[]
                class Rejected(GatewaySingleAgent):
                    def __init__(self): self.a=a; self.timeout=30
                    def __call__(self,ctx): return self._invoke(ctx['task']['id'],'work')
                    def _worker(self, payload, timeout):
                        calls.append(payload['invocation_id'])
                        return {'completed':False,'outcome':'failed','provider_rejection':'rate_limit'}
                limits={'iterations':5,'model_calls':5}
                result=Controller(a,Rejected(),limits).run()
                self.assertEqual(result['result'],'BLOCKED')
                self.assertEqual(result['reason'],'Hermes provider rate limit (HTTP 429)')
                self.assertEqual(Controller(a,Rejected(),limits).run()['reason'],result['reason'])
                self.assertEqual(len(calls),1)
                self.assertEqual(a._task('T1')['status'],'BLOCKED')
                self.assertEqual(a.db.execute('SELECT state FROM agent_invocations').fetchall()[0][0],'STARTED')
                self.assertEqual(a._task('T2')['status'],'PENDING')
            finally: a.close()
    def test_completed_admission_resumes_without_resubmission(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'work'; root.mkdir(); (root/'result').write_text('ok')
            a=AECS.init(Path(d)/'state.db',root,'work',[{'id':'R','text':'work'}],
                [{'id':'T','description':'work','requirements':['R'], 'criteria':[{'id':'C','description':'result','kind':'artifact','spec':{'path':'result'}}]}])
            a.start('T')
            class Agent:
                def recover_started(self,invocation,timeout): return {'implemented':True}
                def __call__(self,ctx): raise AssertionError('must not resubmit')
            controller=Controller(a,Agent(),{'iterations':5,'model_calls':5})
            a.db.execute("INSERT INTO agent_invocations VALUES ('i','T','STARTED',0)")
            result=controller.run()
            self.assertEqual(result['result'],'PASS'); self.assertEqual(a._task('T')['status'],'DONE')
            a.close()
    def test_ambiguous_agent_failure_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'work'; root.mkdir()
            a=AECS.init(Path(d)/'state.db',root,'work',[{'id':'R','text':'work'}],
                [{'id':'T','description':'work','requirements':['R'], 'criteria':[{'id':'C','description':'result','kind':'artifact','spec':{'path':'result'}}]}])
            calls=[]
            def uncertain(context):
                calls.append(context['task']['id']); raise TimeoutError('ambiguous outcome')
            Controller(a,uncertain,{'iterations':5,'model_calls':5}).run()
            Controller(a,uncertain,{'iterations':5,'model_calls':5}).run()
            self.assertEqual(calls,['T'])
            self.assertNotEqual(a.gate()['result'],'PASS')
            a.close()
