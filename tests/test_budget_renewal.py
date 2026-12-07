"""Authorised renewal preserves history and never reopens ambiguous work."""
import tempfile
import time
import unittest
from pathlib import Path

from aecs import AECS, AECSError
from aecs.controller import Controller
from aecs.hermes_single import GatewaySingleAgent


class BudgetRenewalTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)/'work'; root.mkdir()
        a=AECS.init(Path(tmp.name)/'state.db',root,'work',[{'id':'R','text':'work'}],
                    [{'id':'T','description':'work','requirements':['R'],'criteria':[
                        {'id':'C','description':'result','kind':'artifact','spec':{'path':'result'}}]}])
        self.a=a; self.addCleanup(a.close)
        class Agent(GatewaySingleAgent):
            def __init__(self):
                self.a=a
                self.response={'completed':False,'status':'terminal','outcome':'failed','provider_rejection':'rate_limit', 'before_tools':True}
            def _worker(self,payload,timeout):
                if payload.get('mode')!='receipt': raise AssertionError('must not submit')
                return self.response
        self.agent=Agent()
        self.old={'model_calls':3,'iterations':3,'wall_seconds':2}
        self.new={'model_calls':4,'iterations':4,'wall_seconds':100}
        self.controller=Controller(a,self.agent,self.old)
        a.start('T'); a.transition('T','FAILED','AECSError')
        a.db.execute('INSERT INTO agent_invocations VALUES (?,?,?,?)',('old','T','STARTED',time.time()-12))
        a.db.execute('CREATE TABLE gateway_executions(invocation_id TEXT PRIMARY KEY,session_id TEXT,input_id TEXT,admission_id TEXT,state TEXT,outcome TEXT)')
        a.db.execute("INSERT INTO gateway_executions VALUES ('old','s','i','a','TERMINAL','failed')")
        a.db.execute('UPDATE controller_budget SET started=started-15,calls=3,iterations=3,tokens=4,unknown_usage=1')
        self.started=a.db.execute('SELECT started FROM controller_budget').fetchone()[0]

    def renew(self):
        method=getattr(self.controller,'renew_expired_window',None)
        self.assertTrue(callable(method),'no authorised renewal path for the persisted expired window')
        return method(self.new,expected_started=self.started,approval='authorised E2E continuation',rejected_invocation='old')

    def test_exact_terminal_rejection_allows_new_window_and_preserves_old_accounting(self):
        scope=self.a._meta('scope_hash'); self.renew()
        self.assertEqual(tuple(self.a.db.execute('SELECT calls,iterations,tokens,unknown_usage FROM controller_budget_history').fetchone()),(3,3,4,1))
        self.assertEqual(self.a.db.execute('SELECT calls FROM controller_budget').fetchone()[0],0)
        self.assertEqual(self.a._task('T')['status'],'IN_PROGRESS')
        self.assertEqual(self.a.db.execute('SELECT state FROM agent_invocations').fetchone()[0],'REJECTED')
        self.assertEqual(self.a.db.execute('SELECT outcome FROM gateway_executions').fetchone()[0],'failed')
        self.assertEqual(self.a._meta('scope_hash'),scope)
        with self.assertRaises(AECSError): self.renew()

    def test_ambiguous_or_tool_using_receipt_does_not_renew(self):
        self.agent.response['before_tools']=False
        with self.assertRaises(AECSError): self.renew()
        self.assertEqual(tuple(self.a.db.execute('SELECT started,calls FROM controller_budget').fetchone()),(self.started,3))
        self.assertEqual(self.a.db.execute('SELECT state FROM agent_invocations').fetchone()[0],'STARTED')
        self.assertEqual(self.a._task('T')['status'],'FAILED')
