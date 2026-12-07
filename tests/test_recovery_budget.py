import tempfile,time,unittest
from pathlib import Path
from aecs import AECS
from aecs.controller import Controller
from aecs.operations import Operations

class RecoveryBudgetTests(unittest.TestCase):
 def test_wall_budget_does_not_call_unbounded_reconciler(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)/'work'; root.mkdir()
   a=AECS.init(Path(d)/'state.db',root,'work',[{'id':'R','text':'work'}],
     [{'id':'T','description':'work','requirements':['R'],'criteria':[{'id':'C','description':'out','kind':'artifact','spec':{'path':'out'}}]}])
   a.start('T'); ops=Operations(a); op=ops.prepare('external','key',task_id='T'); ops.begin(op)
   calls=[]
   def checker(key): calls.append(key); time.sleep(.7); return {'status':'SUCCEEDED','evidence':'checked'}
   class Agent:
    timeout=1
    def __call__(self,ctx): return {'implemented':True}
   start=time.monotonic(); result=Controller(a,Agent(),{'iterations':1,'model_calls':1,'wall_seconds':.2},reconcilers={'external':checker}).run(); elapsed=time.monotonic()-start
   self.assertEqual(calls,[])
   self.assertLess(elapsed,.6)
   self.assertNotEqual(result['result'],'PASS')
   a.close()
