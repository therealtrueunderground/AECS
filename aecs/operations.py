"""External-operation journal. This is not an external service transaction."""
import uuid
from .core import AECSError, now

class Operations:
    def __init__(self, aecs):
        self.a = aecs
        self.a.db.execute('''CREATE TABLE IF NOT EXISTS operations (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
            irreversible INTEGER NOT NULL, state TEXT NOT NULL, result TEXT NOT NULL,
            created REAL NOT NULL, updated REAL NOT NULL)''')
        columns={r['name'] for r in self.a.db.execute('PRAGMA table_info(operations)')}
        if 'task_id' not in columns:
            try: self.a.db.execute('ALTER TABLE operations ADD COLUMN task_id TEXT REFERENCES tasks(id)')
            except Exception:
                if 'task_id' not in {r['name'] for r in self.a.db.execute('PRAGMA table_info(operations)')}: raise
    def prepare(self, name, idempotency_key, irreversible=True, task_id=None):
        from .capture import contains_known_secret
        if contains_known_secret(name+idempotency_key): raise AECSError('operation contains a known secret')
        if not name.strip() or not idempotency_key.strip(): raise AECSError('name and idempotency key required')
        op=str(uuid.uuid4()); timestamp=now(); db=self.a.db
        db.execute('BEGIN IMMEDIATE')
        try:
            self.a.check_integrity()
            existing=db.execute('SELECT id,name,irreversible,task_id FROM operations WHERE idempotency_key=?',(idempotency_key,)).fetchone()
            if existing:
                if existing['name']!=name or existing['irreversible']!=int(irreversible) or existing['task_id']!=task_id: raise AECSError('idempotency key conflicts with existing operation')
                db.commit(); return existing['id']
            if task_id is not None and self.a._task(task_id)['status'] in ('DONE','CANCELLED'):
                raise AECSError('cannot prepare an operation for a completed task')
            db.execute('INSERT INTO operations(id,name,idempotency_key,irreversible,state,result,created,updated,task_id) VALUES (?,?,?,?,?,?,?,?,?)',(op,name,idempotency_key,int(irreversible),'PREPARED','',timestamp,timestamp,task_id))
            self.a._event('operation',{'id':op,'state':'PREPARED'}); db.commit(); return op
        except Exception: db.rollback(); raise
    def _transition(self, op, source, target, result=''):
        from .capture import redact
        result=redact(result)
        db=self.a.db; db.execute('BEGIN IMMEDIATE')
        try:
            row=db.execute('SELECT state FROM operations WHERE id=?',(op,)).fetchone()
            if not row or row['state'] not in source: raise AECSError('operation transition not allowed')
            db.execute('UPDATE operations SET state=?,result=?,updated=? WHERE id=?',(target,result,now(),op)); self.a._event('operation',{'id':op,'state':target}); db.commit()
        except Exception: db.rollback(); raise
    def begin(self, op): self._transition(op,{'PREPARED'},'EXECUTING')
    def finish(self, op, success, result): self._transition(op,{'EXECUTING'},'SUCCEEDED' if success else 'FAILED',result)
    def reconcile(self, op, result):
        if not result.strip(): raise AECSError('reconciliation evidence required')
        self._transition(op,{'UNKNOWN'},'RECONCILED',result)
    def recover(self, reconcilers=None):
        """A reconciler is read-only: callable(idempotency_key) -> status/evidence.

        Never replays an operation. Unavailable, inconclusive, or failing checks
        leave the operation UNKNOWN and require user intervention.
        """
        db=self.a.db; db.execute('BEGIN IMMEDIATE')
        try:
            rows=db.execute("SELECT id FROM operations WHERE state='EXECUTING'").fetchall()
            for row in rows:
                db.execute("UPDATE operations SET state='UNKNOWN', updated=? WHERE id=?",(now(),row['id'])); self.a._event('operation',{'id':row['id'],'state':'UNKNOWN'})
            result=[dict(r) for r in db.execute("SELECT * FROM operations WHERE state='UNKNOWN' ORDER BY created")]; db.commit()
        except Exception: db.rollback(); raise
        from .capture import redact
        from .core import canonical
        for op in result:
            checker=(reconcilers or {}).get(op['name'])
            if checker is None: continue
            try:
                observation=checker(op['idempotency_key'])
                if not isinstance(observation,dict) or observation.get('status') not in ('SUCCEEDED','FAILED') or not isinstance(observation.get('evidence'),str) or not observation['evidence'].strip(): continue
                self.reconcile(op['id'],redact(canonical({'status':observation['status'],'evidence':observation['evidence']})))
            except Exception:
                # An unavailable or inconclusive external source is not proof.
                continue
        return [dict(r) for r in db.execute("SELECT * FROM operations WHERE state='UNKNOWN' ORDER BY created")]
