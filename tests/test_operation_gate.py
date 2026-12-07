"""External operation acceptance invariants; no external service is used."""
import tempfile
import unittest
from pathlib import Path
from aecs import AECS,AECSError
from aecs.operations import Operations

class OperationGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)/'p'; root.mkdir(); (root/'ok').write_text('yes')
        self.a=AECS.init(Path(self.tmp.name)/'a.db',root,'work',
          [{'id':'R','text':'work'}], [{'id':'T','description':'work','requirements':['R'],
          'criteria':[{'id':'C','description':'ok','kind':'artifact','spec':{'path':'ok'}}]}])
        self.addCleanup(self.a.close)
    def test_pending_operation_blocks_done(self):
        self.a.start('T'); op=Operations(self.a).prepare('publish','key',task_id='T')
        self.a.transition('T','IMPLEMENTED'); self.a.transition('T','VERIFYING'); self.a.verify('C')
        with self.assertRaises(AECSError): self.a.transition('T','DONE')
        self.assertNotEqual(self.a.gate()['result'],'PASS')
    def test_prepared_operation_prevents_agent_reexecution(self):
        from aecs.controller import Controller
        self.a.start('T'); Operations(self.a).prepare('publish','key',task_id='T')
        calls=[]
        def agent(ctx): calls.append(ctx['task']['id']); return {'implemented':True}
        result=Controller(self.a,agent,{'iterations':1,'model_calls':1}).run()
        self.assertEqual(calls,[])
        self.assertEqual(result['result'],'BLOCKED')
    def test_unscoped_pending_operation_blocks_pass(self):
        self.a.start('T'); self.a.transition('T','IMPLEMENTED'); self.a.transition('T','VERIFYING')
        self.a.verify('C'); self.a.transition('T','DONE')
        Operations(self.a).prepare('publish','key')
        self.assertNotEqual(self.a.gate()['result'],'PASS')
