"""Single-agent outer loop with persisted, fail-closed execution budgets."""
import json
import math
import sqlite3
import time
from contextlib import contextmanager
from .core import AECSError, canonical, now
from .operations import Operations

class BudgetExceeded(AECSError): pass

class ProviderBlocked(AECSError):
    reasons={'rate_limit':'Hermes provider rate limit (HTTP 429)',
             'authentication':'Hermes provider authentication rejected (HTTP 401)'}

def checked_gate(a):
    try: return a.gate()
    except (AECSError,sqlite3.DatabaseError,OSError) as exc: return {'result':'INVALID','problems':[{'reason':str(exc)}],'next':None}

def _validate_limits(limits):
    allowed={'iterations','model_calls','wall_seconds','tokens','cost'}
    if set(limits)-allowed: raise AECSError('unsupported budget')
    if any(not isinstance(v,(int,float)) or isinstance(v,bool) or not math.isfinite(v) or v<=0 for v in limits.values()): raise AECSError('budgets must be finite and positive')

class Controller:
    def __init__(self, aecs, agent, limits, reconcilers=None, *, pause_requested=None):
        self.a=aecs; self.agent=agent; self.reconcilers=reconcilers or {}
        self.pause_requested=pause_requested or (lambda: False)
        _validate_limits(limits)
        db=self.a.db
        db.execute('CREATE TABLE IF NOT EXISTS agent_invocations (id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), state TEXT NOT NULL, created REAL NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS controller_budget (id INTEGER PRIMARY KEY CHECK(id=1), limits TEXT NOT NULL, started REAL NOT NULL, iterations INTEGER NOT NULL, calls INTEGER NOT NULL, tokens INTEGER NOT NULL, cost REAL NOT NULL, unknown_usage INTEGER NOT NULL)')
        db.execute('BEGIN IMMEDIATE')
        try:
            row=db.execute('SELECT limits FROM controller_budget WHERE id=1').fetchone()
            if row and json.loads(row['limits'])!=limits: raise AECSError('persisted budget cannot be changed through controller')
            if not row: db.execute('INSERT INTO controller_budget VALUES (1,?,?,0,0,0,0,0)',(canonical(limits),now()))
            db.commit()
        except Exception: db.rollback(); raise
    def _reserve(self):
        if self.pause_requested(): raise BudgetExceeded('pause requested')
        db=self.a.db; db.execute('BEGIN IMMEDIATE')
        try:
            row=db.execute('SELECT * FROM controller_budget WHERE id=1').fetchone(); limits=json.loads(row['limits'])
            if row['unknown_usage'] and ('tokens' in limits or 'cost' in limits): raise BudgetExceeded('previous usage unknown')
            for name,column in [('iterations','iterations'),('model_calls','calls'),('tokens','tokens'),('cost','cost')]:
                if name in limits and row[column]>=limits[name]: raise BudgetExceeded(name+' budget exhausted')
            if 'wall_seconds' in limits and now()-row['started']>=limits['wall_seconds']: raise BudgetExceeded('wall budget exhausted')
            reservation={}
            if 'tokens' in limits or 'cost' in limits:
                getter=getattr(self.agent,'reserve_usage',None)
                if not callable(getter): raise BudgetExceeded('usage reservation unavailable')
                try: reservation=getter()
                except Exception as exc: raise BudgetExceeded('usage reservation failed: '+type(exc).__name__) from exc
                if not isinstance(reservation,dict): raise BudgetExceeded('invalid usage reservation')
                for name in ('tokens','cost'):
                    if name not in limits: continue
                    value=reservation.get(name)
                    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or value<0 or (name=='tokens' and not isinstance(value,int)): raise BudgetExceeded('invalid '+name+' reservation')
                    if row[name]+value>limits[name]: raise BudgetExceeded(name+' reservation exceeds remaining budget')
                reservation={key:reservation[key] for key in ('tokens','cost') if key in limits}
            db.execute('UPDATE controller_budget SET iterations=iterations+1,calls=calls+1,unknown_usage=1 WHERE id=1'); self.a._event('controller_reserve',reservation); db.commit(); return reservation
        except Exception: db.rollback(); raise
    def _account(self, response, reservation):
        db=self.a.db; limits=json.loads(db.execute('SELECT limits FROM controller_budget WHERE id=1').fetchone()['limits']); usage=response.get('usage') or {}
        tokens=usage.get('tokens'); cost=usage.get('cost')
        if tokens is not None and (isinstance(tokens,bool) or not isinstance(tokens,int) or tokens<0): raise AECSError('invalid token usage')
        if cost is not None and (isinstance(cost,bool) or not isinstance(cost,(int,float)) or not math.isfinite(cost) or cost<0): raise AECSError('invalid cost usage')
        unknown=('tokens' in limits and tokens is None) or ('cost' in limits and cost is None)
        db.execute('UPDATE controller_budget SET tokens=tokens+?,cost=cost+?,unknown_usage=? WHERE id=1',(tokens or 0,cost or 0,int(unknown)))
        if unknown: raise BudgetExceeded('provider usage is unknown')
        if any(name in limits and usage.get(name) is not None and usage[name]>reservation[name] for name in ('tokens','cost')):
            raise BudgetExceeded('reported usage exceeded its reservation')
    def _remaining_wall(self):
        row=self.a.db.execute('SELECT limits,started FROM controller_budget WHERE id=1').fetchone()
        limit=json.loads(row['limits']).get('wall_seconds')
        return None if limit is None else max(0.0,limit-(now()-row['started']))
    @contextmanager
    def _lock(self):
        import fcntl, os
        fd=os.open(self.a.path+'.controller.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        try:
            try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else: yield True
        finally:
            os.close(fd)
    def run(self):
        with self._lock() as locked:
            if not locked: return {'result':'BLOCKED','reason':'controller already running'}
            return self._run_locked()

    def renew_expired_window(self,limits,*,expected_started,approval,rejected_invocation=None):
        """Explicit operator action, not an automatic reset or a second submit."""
        from .capture import redact
        _validate_limits(limits)
        if not isinstance(approval,str) or not approval.strip(): raise AECSError('renewal approval required')
        if not {'wall_seconds','iterations','model_calls'} <= limits.keys(): raise AECSError('renewal requires bounded wall, calls and iterations')
        db=self.a.db
        with self._lock() as locked:
            if not locked: raise AECSError('controller already running')
            old=db.execute('SELECT * FROM controller_budget WHERE id=1').fetchone()
            previous=json.loads(old['limits'])
            if old['started']!=expected_started or self._remaining_wall()!=0:
                raise AECSError('expected expired budget window is not current')
            if set(previous)&{'cost','tokens'}:
                raise AECSError('renewal for existing token or cost budgets is not supported')
            pending=list(db.execute("SELECT * FROM agent_invocations WHERE state='STARTED'"))
            if [row['id'] for row in pending]!=([rejected_invocation] if rejected_invocation else []):
                raise AECSError('unresolved agent invocation; budget renewal refused')
            if pending:
                checker=getattr(self.agent,'rejected_before_tools',None)
                if not callable(checker) or not checker(dict(pending[0])):
                    raise AECSError('cannot confirm a terminal rate-limit rejection before any tool use')
            db.execute('BEGIN IMMEDIATE')
            try:
                self.a.check_integrity()
                if list(db.execute("SELECT * FROM agent_invocations WHERE state='STARTED'"))!=pending:
                    raise AECSError('agent invocation changed during reconciliation')
                if pending:
                    row=pending[0]; tid=row['task_id']; task=self.a._task(tid)
                    if task['status'] not in ('FAILED','IN_PROGRESS','BLOCKED') or not self.a._deps_done(tid):
                        raise AECSError('task no longer eligible for recovery')
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operations'").fetchone() and db.execute("SELECT 1 FROM operations WHERE (task_id=? OR task_id IS NULL) AND state!='SUCCEEDED'",(tid,)).fetchone():
                        raise AECSError('external operation requires separate reconciliation')
                    db.execute("UPDATE agent_invocations SET state='REJECTED' WHERE id=?",(row['id'],))
                    db.execute("UPDATE tasks SET status='IN_PROGRESS',reason='',next_action='' WHERE id=?",(tid,))
                    self.a._event('agent_rejection_reconciled',{'task':tid,'invocation':row['id'],'reason':'terminal HTTP 429 before tool use','from':task['status'],'to':'IN_PROGRESS'})
                db.execute('CREATE TABLE IF NOT EXISTS controller_budget_history(started REAL PRIMARY KEY,closed REAL NOT NULL,limits TEXT NOT NULL,iterations INTEGER NOT NULL,calls INTEGER NOT NULL,tokens INTEGER NOT NULL,cost REAL NOT NULL,unknown_usage INTEGER NOT NULL,approval TEXT NOT NULL)')
                timestamp=now()
                db.execute('INSERT INTO controller_budget_history VALUES (?,?,?,?,?,?,?,?,?)',(old['started'],timestamp,old['limits'],old['iterations'],old['calls'],old['tokens'],old['cost'],old['unknown_usage'],redact(approval)))
                db.execute('UPDATE controller_budget SET limits=?,started=?,iterations=0,calls=0,tokens=0,cost=0,unknown_usage=0 WHERE id=1',(canonical(limits),timestamp))
                self.a._event('budget_window_renewed',{'previous_started':old['started'],'started':timestamp,'limits':limits,'approval':redact(approval)})
                db.commit()
                return timestamp
            except Exception: db.rollback(); raise
    def _verify_task(self, task):
        tid=task['id']
        if task['status'] in ('DONE','IMPLEMENTED'):
            self.a.transition(tid,'VERIFYING')
        criteria=list(self.a.db.execute('SELECT id,kind FROM criteria WHERE task_id=? ORDER BY id',(tid,)))
        for criterion in criteria:
            if self.pause_requested(): raise BudgetExceeded('pause requested')
            remaining=self._remaining_wall()
            if remaining is not None and remaining<=0:
                raise BudgetExceeded('wall budget exhausted')
            if criterion['kind']=='manual':
                self.a.transition(tid,'BLOCKED','manual acceptance required','obtain independent manual acceptance')
                return
            timeout=60 if remaining is None else min(60,remaining)
            if not self.a.verify(criterion['id'],timeout=timeout)['passed']:
                return
            if self._remaining_wall()==0:
                raise BudgetExceeded('wall budget exhausted')
        self.a.transition(tid,'DONE')

    def _apply_agent_outcome(self,task,response):
        if task['status']=='FAILED':
            approach=response.get('approach','')
            if not isinstance(approach,str) or not approach.strip():
                self.a.checkpoint('retry requires a new approach','provide failure analysis and approach'); return
            try: retry=self.a.retry(task['id'],approach,task['reason'] or 'verification failed')
            except AECSError:
                self.a.checkpoint('duplicate retry approach','choose a substantially different approach'); return
            self.a.checkpoint('retry approach recorded','continue with approved approach' if retry['status']!='BLOCKED' else 'review retry exhaustion')
        elif response.get('review_issue') in ('unresolved review findings','invalid structured role result'):
            self.a.transition(task['id'],'FAILED',response['review_issue'],'Review evidence and propose a correction')
        elif response.get('implemented') is True:
            self.a.transition(task['id'],'IMPLEMENTED')

    def _run_locked(self):
        self.a.checkpoint('controller invoked','check state and choose task')
        for row in list(self.a.db.execute("SELECT * FROM agent_invocations WHERE state='STARTED' ORDER BY created")):
            task=self.a._task(row['task_id'])
            recover=getattr(self.agent,'recover_started',None)
            remaining=self._remaining_wall()
            recoverable=task['status']=='IN_PROGRESS' or (task['status']=='FAILED' and getattr(self.agent,'depth',None) is not None)
            if recoverable and callable(recover) and (remaining is None or remaining>1):
                try: restored=recover(dict(row),min(10,remaining) if remaining is not None else 10)
                except Exception: restored=None
                if isinstance(restored,dict):
                    self.a.db.execute("UPDATE agent_invocations SET state='SETTLED' WHERE id=?",(row['id'],))
                    if task['status']=='IN_PROGRESS' or restored.get('approach'):
                        self._apply_agent_outcome(task,restored)
                    elif restored.get('review_issue'):
                        self.a.checkpoint('recovered incomplete review','requires a corrective approach')
                    continue
            if task['status']=='PENDING': self.a.transition(task['id'],'READY'); task=self.a._task(task['id'])
            if task['status']=='DONE': self.a.transition(task['id'],'VERIFYING'); task=self.a._task(task['id'])
            if task['status'] not in ('BLOCKED','CANCELLED'):
                self.a.transition(task['id'],'BLOCKED','agent execution outcome unknown','reconcile the previous execution before retrying')
        # Reconciler callables have no cancellable timeout contract. Under a
        # wall budget, keep operations UNKNOWN instead of invoking unbounded I/O.
        reconcilers={} if self._remaining_wall() is not None else self.reconcilers
        unknown=Operations(self.a).recover(reconcilers)
        # PREPARED/FAILED and reconciled failures also block a restart: running
        # the agent again could otherwise repeat an external side effect.
        known_ids={op['id'] for op in unknown}
        for row in self.a.db.execute("SELECT * FROM operations WHERE state IN ('PREPARED','FAILED','RECONCILED')"):
            op=dict(row)
            if op['state']=='RECONCILED':
                try:
                    if json.loads(op['result']).get('status')=='SUCCEEDED': continue
                except (ValueError,TypeError,AttributeError): pass
            if op['id'] not in known_ids: unknown.append(op)
        for op in unknown:
            tid=op.get('task_id')
            if not tid: return {'result':'BLOCKED','reason':'unscoped external operation state unknown','operations':unknown}
            task=self.a._task(tid)
            try:
                if task['status']=='PENDING': self.a.transition(tid,'READY'); task=self.a._task(tid)
                if task['status']=='DONE': self.a.transition(tid,'VERIFYING'); task=self.a._task(tid)
                if task['status']!='BLOCKED': self.a.transition(tid,'BLOCKED','External operation outcome unknown','Reconcile operation '+op['id'])
            except AECSError: return {'result':'BLOCKED','reason':'cannot safely isolate unknown operation','operations':unknown}
        # Only undo a block created by this controller after all associated
        # operations have been independently reconciled as successful.
        for task in self.a.list_tasks():
            if task['status']!='BLOCKED' or task['reason']!='External operation outcome unknown': continue
            operations=list(self.a.db.execute('SELECT state,result FROM operations WHERE task_id=?',(task['id'],)))
            def successful(op):
                if op['state']=='SUCCEEDED': return True
                if op['state']!='RECONCILED': return False
                try: return json.loads(op['result']).get('status')=='SUCCEEDED'
                except (ValueError,TypeError,AttributeError): return False
            if operations and all(successful(op) for op in operations):
                self.a.transition(task['id'],'READY')
        skipped=set()
        while True:
            if self.pause_requested():
                return {'result':'BLOCKED','reason':'pause requested','gate':checked_gate(self.a)}
            if self._remaining_wall()==0:
                return {'result':'BLOCKED','reason':'wall budget exhausted','gate':checked_gate(self.a)}
            gate=checked_gate(self.a)
            if gate['result'] in ('INVALID','PASS'): return gate
            tasks=self.a.list_tasks()
            verifying=next((t for t in tasks if t['status'] in ('IMPLEMENTED','VERIFYING') and t['id'] not in skipped and self.a._deps_done(t['id'])),None)
            if verifying:
                try: self._verify_task(verifying)
                except BudgetExceeded as exc: return {'result':'BLOCKED','reason':str(exc),'gate':checked_gate(self.a)}
                except (AECSError,OSError,sqlite3.DatabaseError) as exc:
                    if self.a._task(verifying['id'])['status']=='VERIFYING':
                        self.a.transition(verifying['id'],'BLOCKED','verification error','inspect verification configuration')
                    self.a.checkpoint('verification error',type(exc).__name__)
                if self.a._task(verifying['id'])['status'] not in ('DONE','FAILED'): skipped.add(verifying['id'])
                continue
            if getattr(self.agent,'uses_hermes_gateway',False):
                unresolved=self.a.db.execute("SELECT t.reason FROM tasks t JOIN agent_invocations i ON i.task_id=t.id WHERE i.state='STARTED' AND t.status='BLOCKED' AND t.reason IN (?,?) LIMIT 1",tuple(ProviderBlocked.reasons.values())).fetchone()
                if unresolved: return {'result':'BLOCKED','reason':unresolved['reason'],'gate':gate}
            active=next((t for t in tasks if t['status']=='IN_PROGRESS' and t['id'] not in skipped),None)
            ready=next((t for t in tasks if t['status'] in ('PENDING','READY') and t['id'] not in skipped and self.a._deps_done(t['id'])),None)
            failed=next((t for t in tasks if t['status']=='FAILED' and t['id'] not in skipped and self.a._deps_done(t['id'])),None)
            task=active or ready or failed
            if not task:
                stale=next((p.get('task') for p in gate.get('problems',[]) if p.get('reason') in ('stale verification','verification previously invalidated') and p.get('task') not in skipped),None)
                if stale:
                    try: self._verify_task(dict(self.a._task(stale)))
                    except BudgetExceeded as exc: return {'result':'BLOCKED','reason':str(exc),'gate':checked_gate(self.a)}
                    except (AECSError,OSError,sqlite3.DatabaseError) as exc: self.a.checkpoint('reverification error',type(exc).__name__)
                    skipped.add(stale)
                    continue
                return {'result':'BLOCKED','reason':'no safely executable task','gate':gate}
            if task['status'] in ('PENDING','READY'): self.a.start(task['id'])
            if task['status']=='FAILED' and (block:=self.a._retry_block(task)):
                self.a.transition(task['id'],'BLOCKED',*block)
                continue
            settled=getattr(self.agent,'completed_work',None)
            if callable(settled) and task['status'] in ('IN_PROGRESS','FAILED'):
                restored=settled(task)
                if restored:
                    self._apply_agent_outcome(task,restored)
                    continue
            try: reservation=self._reserve()
            except BudgetExceeded as exc:
                self.a.checkpoint('budget exhausted',str(exc)); return {'result':'BLOCKED','reason':str(exc),'gate':gate}
            try:
                criteria=[dict(r) for r in self.a.db.execute('SELECT id,description,kind,spec FROM criteria WHERE task_id=? ORDER BY id',(task['id'],))]
                public_criteria=[{'id':c['id'],'description':c['description'],'kind':c['kind']} for c in criteria]
                remaining=self._remaining_wall(); original_timeout=getattr(self.agent,'timeout',None)
                if remaining is not None:
                    if original_timeout is None: raise BudgetExceeded('wall budget requires a timeout-capable adapter')
                    if remaining<=0: raise BudgetExceeded('wall budget exhausted')
                    self.agent.timeout=min(original_timeout,remaining)
                from .capture import redact
                invocation=[redact(x) for x in getattr(self.agent,'argv',[]) if isinstance(x,str)]
                self.a._event('agent_call',{'task':task['id'],'adapter':type(self.agent).__name__,'argv':invocation})
                import uuid
                invocation_id=str(uuid.uuid4())
                self.a.db.execute("INSERT INTO agent_invocations(id,task_id,state,created) VALUES (?,?,'STARTED',?)",(invocation_id,task['id'],now()))
                try:
                    response=self.agent({'task':task,'criteria':public_criteria,'gate':gate,'phase':'propose_retry' if task['status']=='FAILED' else 'implement'})
                finally:
                    if remaining is not None and original_timeout is not None: self.agent.timeout=original_timeout
                if not isinstance(response,dict): raise AECSError('adapter returned non-object')
                self.a.db.execute("UPDATE agent_invocations SET state='SETTLED' WHERE id=?",(invocation_id,))
                self._account(response,reservation)
                usage=response.get('usage') or {}
                self.a._event('controller_response',{'task':task['id'],'implemented':response.get('implemented') is True,'tokens':usage.get('tokens'),'cost':usage.get('cost')})
            except ProviderBlocked as exc:
                # A provider-wide rejection is not a task-local implementation error.
                # Leave the invocation unsettled: this does not attest to side effects.
                self.a.transition(task['id'],'BLOCKED',str(exc),'Check provider availability and reconcile the admission before retrying')
                self.a.checkpoint('provider blocked',str(exc))
                return {'result':'BLOCKED','reason':str(exc),'gate':checked_gate(self.a)}
            except Exception as exc:
                if self._remaining_wall()==0: kind='wall budget exhausted'
                else: kind=str(exc) if isinstance(exc,BudgetExceeded) else getattr(exc,'kind',type(exc).__name__)
                self.a.checkpoint('agent error',kind)
                if isinstance(exc,BudgetExceeded) or self._remaining_wall()==0:
                    return {'result':'BLOCKED','reason':'agent error: '+kind}
                if self.a._task(task['id'])['status']=='IN_PROGRESS':
                    self.a.transition(task['id'],'FAILED',kind,'Inspect failure before retry')
                skipped.add(task['id'])
                continue
            self._apply_agent_outcome(task,response)
            self.a.checkpoint('controller iteration complete','check gate and remaining tasks')
