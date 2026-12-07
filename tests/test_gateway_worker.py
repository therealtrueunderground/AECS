import asyncio, sqlite3, tempfile, unittest
from pathlib import Path

class FakeGateway:
 def __init__(self, slow=False): self.slow=slow; self.submits=0; self.cancelled=0; self.receipts=0
 async def rpc(self,method,**kwargs):
  if method=='session.create': return {'stored_session_id':'session-1'}
  if method=='prompt.submit': self.submits+=1; return {'admission_id':'admission-1'}
  if method=='prompt.cancel': self.cancelled+=1; return {'status':'started'}
  if method=='prompt.receipt':
   self.receipts+=1
   if self.slow and not self.cancelled: return {'status':'started'}
   if self.cancelled: return {'status':'terminal','outcome':'interrupted'}
   return {'status':'terminal','outcome':'completed','result':{'final_response':'done'}}
  raise AssertionError(method)

class GatewayWorkerTests(unittest.TestCase):
 def test_pinned_route_and_delegation_tool_not_exposed(self):
  from contextlib import closing
  from aecs.gateway_worker import execute
  class Routed(FakeGateway):
   def __init__(self,provider,preflight):
    super().__init__(); self.provider=provider; self.preflight=preflight; self.params={}
   async def rpc(self,method,**kwargs):
    if method=='session.create':
     self.params=kwargs
     return {'stored_session_id':'session-1','info':{'model':'gpt-6.2-sol','provider':self.preflight}}
    if method=='prompt.receipt':
     return {'status':'terminal','outcome':'completed','result':{'final_response':'done','model':'gpt-6.2-sol','provider':self.provider}}
    return await super().rpc(method,**kwargs)
  titles=set()
  for provider, preflight, success, submits in (('openai-codex','openai-codex',True,1),('other','openai-codex',False,1),('openai-codex','other',False,0)):
   with self.subTest(provider=provider,preflight=preflight), closing(sqlite3.connect(':memory:',isolation_level=None)) as db:
    db.execute('CREATE TABLE gateway_executions(invocation_id TEXT PRIMARY KEY, session_id TEXT, input_id TEXT, admission_id TEXT, state TEXT, outcome TEXT)')
    c=Routed(provider,preflight)
    result=asyncio.run(execute(c,db,'i','/workspace','work',5,pin_route=True))
    self.assertEqual(result['completed'],success)
    self.assertEqual(c.submits,submits)
    self.assertEqual(c.params['toolsets'],['file','terminal'])
    self.assertEqual((c.params['model'],c.params['provider']),('gpt-6.2-sol','openai-codex'))
    self.assertIs(c.params['follow_profile_config'],False)
    self.assertNotIn(c.params['title'],titles); titles.add(c.params['title'])
 def test_provider_rejection_is_classified_without_forwarding_raw_result(self):
  from contextlib import closing
  from aecs.gateway_worker import execute

  class Rejected(FakeGateway):
   def __init__(self, result):
    super().__init__(); self.result=result
   async def rpc(self, method, **kwargs):
    if method=='prompt.receipt':
     return {'status':'terminal','outcome':'failed','result':self.result}
    return await super().rpc(method,**kwargs)

  cases=[({'failed':True,'failure_reason':'rate_limit','error':'HTTP 429: raw provider detail'},'rate_limit'),
         ({'failed':True,'error':'HTTP 401: raw provider detail'},'authentication'),
         ({'failed':True,'final_response':'HTTP 429: model-written text'},None)]
  for value, expected in cases:
   with self.subTest(expected=expected), closing(sqlite3.connect(':memory:',isolation_level=None)) as db:
    db.execute('CREATE TABLE gateway_executions(invocation_id TEXT PRIMARY KEY, session_id TEXT, input_id TEXT, admission_id TEXT, state TEXT, outcome TEXT)')
    gateway=Rejected(value); result=asyncio.run(execute(gateway,db,'i','/workspace','work',5))
    self.assertEqual(result.get('provider_rejection'),expected)
    self.assertFalse(result['completed']); self.assertEqual(gateway.submits,1)
    self.assertNotIn('raw provider detail',str(result))
    self.assertEqual(db.execute('select state,outcome from gateway_executions').fetchone(),('TERMINAL','failed'))
 def test_recorded_receipt_and_result(self):
  from aecs.gateway_worker import execute
  with tempfile.TemporaryDirectory() as d:
   db=sqlite3.connect(Path(d)/'state.db',isolation_level=None)
   db.execute('CREATE TABLE gateway_executions(invocation_id TEXT PRIMARY KEY, session_id TEXT, input_id TEXT, admission_id TEXT, state TEXT, outcome TEXT)')
   c=FakeGateway(); result=asyncio.run(execute(c,db,'i',d,'work',5))
   self.assertEqual(result['text'],'done'); self.assertEqual(c.submits,1)
   self.assertEqual(db.execute('select state,outcome from gateway_executions').fetchone(),('TERMINAL','completed')); db.close()
 def test_lost_submit_receipt_does_not_retry_admission(self):
  from aecs.gateway_worker import execute
  class Lost(FakeGateway):
   async def rpc(self,method,**kwargs):
    if method=='prompt.submit': self.submits+=1; raise ConnectionError('receipt lost')
    return await super().rpc(method,**kwargs)
  with tempfile.TemporaryDirectory() as d:
   db=sqlite3.connect(Path(d)/'state.db',isolation_level=None)
   db.execute('CREATE TABLE gateway_executions(invocation_id TEXT PRIMARY KEY, session_id TEXT, input_id TEXT, admission_id TEXT, state TEXT, outcome TEXT)')
   c=Lost()
   with self.assertRaises(ConnectionError): asyncio.run(execute(c,db,'i',d,'work',5))
   self.assertEqual(c.submits,1)
   self.assertEqual(db.execute('select state from gateway_executions').fetchone()[0],'SUBMITTING'); db.close()
 def test_timeout_cancels_and_confirms_terminal_without_resubmit(self):
  from aecs.gateway_worker import execute
  with tempfile.TemporaryDirectory() as d:
   db=sqlite3.connect(Path(d)/'state.db',isolation_level=None)
   db.execute('CREATE TABLE gateway_executions(invocation_id TEXT PRIMARY KEY, session_id TEXT, input_id TEXT, admission_id TEXT, state TEXT, outcome TEXT)')
   c=FakeGateway(True); result=asyncio.run(execute(c,db,'i',d,'work',.5))
   self.assertFalse(result['completed']); self.assertEqual(c.submits,1); self.assertEqual(c.cancelled,1)
   self.assertEqual(db.execute('select state,outcome from gateway_executions').fetchone(),('TERMINAL','interrupted')); db.close()
