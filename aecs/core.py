"""Persistent, cooperative execution control. Not a security boundary."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import uuid

STATUSES = {'PENDING','READY','IN_PROGRESS','IMPLEMENTED','VERIFYING','FAILED','BLOCKED','DONE','CANCELLED'}
TRANSITIONS = {'PENDING': {'READY','CANCELLED'}, 'READY': {'IN_PROGRESS','BLOCKED','CANCELLED'}, 'IN_PROGRESS': {'IMPLEMENTED','FAILED','BLOCKED'}, 'IMPLEMENTED': {'VERIFYING','IN_PROGRESS','BLOCKED'}, 'VERIFYING': {'DONE','FAILED','BLOCKED'}, 'FAILED': {'IN_PROGRESS','BLOCKED'}, 'BLOCKED': {'READY','CANCELLED'}, 'DONE': {'VERIFYING'}, 'CANCELLED': set()}
KINDS = {'test','artifact','build','run','integration','scenario','manual'}

class AECSError(Exception): pass

def canonical(value): return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
def digest(value): return hashlib.sha256(canonical(value).encode()).hexdigest()
def now(): return time.time()

def project_hash(root):
    """Content identity, including untracked files; omit VCS and common runtime state."""
    root = Path(root).resolve()
    if not root.is_dir(): raise AECSError('project root unavailable')
    h = hashlib.sha256()
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in {'.git','__pycache__','.pytest_cache','.mypy_cache','.venv','node_modules'})
        for name in sorted(files):
            p = Path(base) / name
            if p.is_symlink():
                h.update(str(p.relative_to(root)).encode()+b'\0link\0'+os.readlink(p).encode()+b'\0')
            elif p.is_file():
                h.update(str(p.relative_to(root)).encode()+b'\0')
                with p.open('rb') as f:
                    for chunk in iter(lambda:f.read(1024*1024), b''): h.update(chunk)
                h.update(b'\0')
    return h.hexdigest()

class AECS:
    def __init__(self, db):
        self.path = str(Path(db).expanduser().resolve())
        if not Path(self.path).is_file(): raise AECSError('database does not exist')
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA busy_timeout=30000')
        try:
            self.check_integrity()
        except Exception:
            self.db.close()
            raise
    @classmethod
    def init(cls, db, root, request, requirements, tasks, retry_budget=3):
        p = Path(db).expanduser().resolve(); root = Path(root).resolve()
        if not root.is_dir(): raise AECSError('project root does not exist')
        if p.is_relative_to(root): raise AECSError('database must be outside project root')
        if not request.strip() or not requirements or not tasks: raise AECSError('request, requirements and tasks required')
        if retry_budget < 1: raise AECSError('retry budget must be positive')
        from .capture import contains_known_secret
        if contains_known_secret(canonical({'request':request,'requirements':requirements,'tasks':tasks})):
            raise AECSError('input contains a known secret; remove it before initialization')
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(p, os.O_CREAT|os.O_EXCL|os.O_WRONLY, 0o600); os.close(fd)
        try:
            dbh = sqlite3.connect(p)
            dbh.executescript('''PRAGMA foreign_keys=ON;
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE requirements(id TEXT PRIMARY KEY, text TEXT NOT NULL, mandatory INTEGER NOT NULL);
CREATE TABLE tasks(id TEXT PRIMARY KEY, parent TEXT REFERENCES tasks(id), description TEXT NOT NULL, priority INTEGER NOT NULL, mandatory INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '', next_action TEXT NOT NULL DEFAULT '');
CREATE TABLE links(requirement_id TEXT NOT NULL REFERENCES requirements(id), task_id TEXT NOT NULL REFERENCES tasks(id), PRIMARY KEY(requirement_id,task_id));
CREATE TABLE deps(task_id TEXT NOT NULL REFERENCES tasks(id), dependency TEXT NOT NULL REFERENCES tasks(id), PRIMARY KEY(task_id,dependency));
CREATE TABLE criteria(id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), description TEXT NOT NULL, kind TEXT NOT NULL, spec TEXT NOT NULL);
CREATE TABLE evidence(id TEXT PRIMARY KEY, criterion_id TEXT NOT NULL REFERENCES criteria(id), task_id TEXT NOT NULL REFERENCES tasks(id), source TEXT NOT NULL, passed INTEGER NOT NULL, code INTEGER, command TEXT NOT NULL, project_hash TEXT NOT NULL, created REAL NOT NULL, detail TEXT NOT NULL);
CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, type TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE checkpoints(seq INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, note TEXT NOT NULL, next_action TEXT NOT NULL);
CREATE TABLE attempts(seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES tasks(id), time REAL NOT NULL, approach TEXT NOT NULL, result TEXT NOT NULL);
''')
            dbh.execute('BEGIN IMMEDIATE')
            meta = {'version':'1','root':str(root),'request':request,'retry_budget':str(retry_budget),'created':str(now())}
            dbh.executemany('INSERT INTO meta VALUES (?,?)',meta.items())
            ids = set()
            for r in requirements:
                rid = r['id'];
                if not rid or rid in ids or not r['text'].strip(): raise AECSError('invalid or duplicate requirement')
                ids.add(rid); dbh.execute('INSERT INTO requirements VALUES (?,?,?)',(rid,r['text'],int(r.get('mandatory',True))))
            tids = set()
            for t in tasks:
                tid=t['id']
                if not tid or tid in tids or not t['description'].strip() or not t.get('criteria'): raise AECSError('invalid task or missing criteria')
                tids.add(tid)
                dbh.execute('INSERT INTO tasks(id,parent,description,priority,mandatory,status,next_action) VALUES (?,NULL,?,?,?,?,?)',(tid,t['description'],int(t.get('priority',0)),int(t.get('mandatory',True)),'PENDING',t.get('next_action','')))
            for t in tasks:
                tid=t['id']; parent=t.get('parent')
                if parent: dbh.execute('UPDATE tasks SET parent=? WHERE id=?',(parent,tid))
                for rid in t.get('requirements',[]): dbh.execute('INSERT INTO links VALUES (?,?)',(rid,tid))
                for dep in t.get('dependencies',[]): dbh.execute('INSERT INTO deps VALUES (?,?)',(tid,dep))
                for c in t['criteria']:
                    if c['kind'] not in KINDS or not c['description'].strip(): raise AECSError('invalid criterion')
                    dbh.execute('INSERT INTO criteria VALUES (?,?,?,?,?)',(c['id'],tid,c['description'],c['kind'],canonical(c.get('spec',{}))))
            cls._validate_graph(dbh)
            snapshot=cls._scope(dbh)
            dbh.execute('INSERT INTO meta VALUES (?,?)',('scope_hash',digest(snapshot)))
            dbh.execute('INSERT INTO events(time,type,data) VALUES (?,?,?)',(now(),'init','{}'))
            dbh.commit(); dbh.close()
            return cls(p)
        except Exception:
            try: dbh.close()
            except Exception: pass
            p.unlink(missing_ok=True)
            raise
    @staticmethod
    def _scope(db):
        tables = {table: [list(r) for r in db.execute('SELECT '+cols+' FROM '+table+' ORDER BY '+order)] for table,cols,order in [
            ('requirements','id,text,mandatory','id'),('tasks','id,parent,description,priority,mandatory','id'),('links','requirement_id,task_id','requirement_id,task_id'),('deps','task_id,dependency','task_id,dependency'),('criteria','id,task_id,description,kind,spec','id')]}
        tables['original'] = [list(r) for r in db.execute("SELECT key,value FROM meta WHERE key IN ('version','root','request','retry_budget','created') ORDER BY key")]
        return tables
    @staticmethod
    def _validate_graph(db):
        for table,src,dst in [('deps','task_id','dependency'),('tasks','id','parent')]:
            graph={}
            for a,b in db.execute(f'SELECT {src},{dst} FROM {table}'):
                if b: graph.setdefault(a,[]).append(b)
            visiting=set(); visited=set()
            def visit(x):
                if x in visiting: raise AECSError('cycle in '+table)
                if x in visited: return
                visiting.add(x)
                for y in graph.get(x,[]): visit(y)
                visiting.remove(x); visited.add(x)
            for x in graph: visit(x)
    def check_integrity(self):
        try:
            if self.db.execute('PRAGMA quick_check').fetchone()[0]!='ok': raise AECSError('database integrity failure')
            if self.db.execute('PRAGMA foreign_key_check').fetchone(): raise AECSError('foreign key integrity failure')
            meta=dict(self.db.execute('SELECT key,value FROM meta'))
            if meta.get('version')!='1': raise AECSError('unsupported database version')
            if digest(self._scope(self.db)) != meta.get('scope_hash'): raise AECSError('scope integrity failure')
            self._validate_graph(self.db)
        except sqlite3.DatabaseError as e: raise AECSError('database integrity failure: '+str(e)) from e
    def _event(self, kind, data): self.db.execute('INSERT INTO events(time,type,data) VALUES (?,?,?)',(now(),kind,canonical(data)))
    def _meta(self,key): return self.db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()[0]
    def _task(self,tid):
        r=self.db.execute('SELECT * FROM tasks WHERE id=?',(tid,)).fetchone()
        if not r: raise AECSError('unknown task '+tid)
        return r
    def list_tasks(self): return [dict(x) for x in self.db.execute('SELECT * FROM tasks ORDER BY priority DESC,id')]
    def requirements(self): return [dict(x) for x in self.db.execute('SELECT * FROM requirements ORDER BY id')]
    def _deps_done(self,tid): return not self.db.execute("SELECT 1 FROM deps JOIN tasks ON tasks.id=deps.dependency WHERE deps.task_id=? AND tasks.status!='DONE'",(tid,)).fetchone()
    def next(self):
        return next((t for t in self.list_tasks() if t['status'] in ('PENDING','READY') and self._deps_done(t['id'])),None)
    def transition(self,tid,status,reason='',next_action=''):
        from .capture import redact
        reason=redact(reason); next_action=redact(next_action)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            self.check_integrity(); t=self._task(tid); old=t['status']
            if status not in TRANSITIONS.get(old,set()): raise AECSError('invalid transition '+old+' -> '+status)
            if status in ('READY','IN_PROGRESS') and not self._deps_done(tid): raise AECSError('dependencies incomplete')
            if status=='BLOCKED' and (not reason or not next_action): raise AECSError('block reason and next action required')
            if status=='CANCELLED' and t['mandatory']: raise AECSError('mandatory task cancellation requires scope change; not supported')
            if status=='DONE':
                problems=self._task_problems(tid,project_hash(self._meta('root')))
                if problems: raise AECSError('acceptance incomplete: '+canonical(problems))
            self.db.execute('UPDATE tasks SET status=?,reason=?,next_action=? WHERE id=?',(status,reason,next_action,tid))
            self._event('transition',{'id':tid,'from':old,'to':status,'reason':reason}); self.db.commit()
        except Exception: self.db.rollback(); raise
    def start(self,tid):
        t=self._task(tid)
        if t['status']=='PENDING': self.transition(tid,'READY')
        self.transition(tid,'IN_PROGRESS')
    def verify(self,criterion_id,timeout=60):
        row=self.db.execute('SELECT * FROM criteria WHERE id=?',(criterion_id,)).fetchone()
        if not row: raise AECSError('unknown criterion')
        task=self._task(row['task_id'])
        if task['status']!='VERIFYING': raise AECSError('task must be VERIFYING')
        spec=json.loads(row['spec']); root=Path(self._meta('root')); before=project_hash(root)
        kind=row['kind']; code=None; detail=''; command=[]; captured=None; artifact_sha=''
        if kind=='manual': raise AECSError('manual criterion requires explicit attestation')
        if kind=='artifact':
            target=(root/spec['path']).resolve()
            if not target.is_relative_to(root): raise AECSError('artifact outside project')
            passed=target.exists(); detail='artifact exists' if passed else 'artifact missing'
            if target.is_file():
                hasher=hashlib.sha256()
                with target.open('rb') as stream:
                    for chunk in iter(lambda:stream.read(1024*1024),b''): hasher.update(chunk)
                artifact_sha=hasher.hexdigest()
        else:
            command=spec.get('argv')
            if not isinstance(command,list) or not command or not all(isinstance(x,str) for x in command): raise AECSError('argv must be a nonempty list of strings')
            if timeout <= 0 or timeout > 3600: raise AECSError('timeout out of range')
            try:
                from .capture import run
                code,timed_out,captured=run(command,root,timeout)
                passed=code==0 and not timed_out; detail='timeout' if timed_out else 'exit code recorded; redacted output stored'
            except OSError as e: passed=False; detail=type(e).__name__
        after=project_hash(root)
        if after!=before: passed=False; detail+='; project changed during verification'
        test_files={}
        for arg in command:
            if len(arg)>1024 or arg.startswith('-'): continue
            candidate=(root/arg).resolve()
            if candidate.is_relative_to(root) and candidate.is_file():
                hasher=hashlib.sha256()
                with candidate.open('rb') as stream:
                    for chunk in iter(lambda:stream.read(1024*1024),b''): hasher.update(chunk)
                test_files[str(candidate.relative_to(root))]=hasher.hexdigest()
        try:
            revision=subprocess.run(['git','-C',str(root),'rev-parse','--verify','HEAD'],capture_output=True,text=True,timeout=3,check=False)
            git_revision=revision.stdout.strip() if revision.returncode==0 else ''
        except (OSError,subprocess.TimeoutExpired): git_revision=''
        return self._record(row,'automatic',passed,code,command,after,detail,captured,artifact_sha,test_files,git_revision)
    def attest(self,criterion_id,reviewer,note):
        row=self.db.execute('SELECT * FROM criteria WHERE id=?',(criterion_id,)).fetchone()
        if not row or row['kind']!='manual': raise AECSError('not a manual criterion')
        if self._task(row['task_id'])['status']!='VERIFYING': raise AECSError('task must be VERIFYING')
        if not reviewer.strip() or not note.strip(): raise AECSError('reviewer and note required')
        return self._record(row,'manual',True,None,[],project_hash(self._meta('root')),reviewer+': '+note)
    def _record(self,row,source,passed,code,command,ph,detail,captured=None,artifact_sha='',test_files=None,git_revision=''):
        eid=str(uuid.uuid4()); self.db.execute('BEGIN IMMEDIATE')
        try:
            self.check_integrity()
            if self._task(row['task_id'])['status']!='VERIFYING': raise AECSError('task no longer VERIFYING')
            from .capture import redact
            safe_command=[redact(arg) for arg in command]
            self.db.execute('INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?,?,?)',(eid,row['id'],row['task_id'],source,int(passed),code,canonical(safe_command),ph,now(),redact(detail)))
            if captured is not None:
                self.db.execute('CREATE TABLE IF NOT EXISTS evidence_outputs (evidence_id TEXT PRIMARY KEY REFERENCES evidence(id), stdout TEXT NOT NULL, stderr TEXT NOT NULL)')
                self.db.execute('INSERT INTO evidence_outputs VALUES (?,?,?)',(eid,captured['stdout'],captured['stderr']))
            self.db.execute('CREATE TABLE IF NOT EXISTS evidence_metadata (evidence_id TEXT PRIMARY KEY REFERENCES evidence(id), criterion_sha256 TEXT NOT NULL, artifact_sha256 TEXT NOT NULL)')
            columns={r['name'] for r in self.db.execute('PRAGMA table_info(evidence_metadata)')}
            if 'test_files' not in columns: self.db.execute("ALTER TABLE evidence_metadata ADD COLUMN test_files TEXT NOT NULL DEFAULT '{}'")
            if 'git_revision' not in columns: self.db.execute("ALTER TABLE evidence_metadata ADD COLUMN git_revision TEXT NOT NULL DEFAULT ''")
            self.db.execute('INSERT INTO evidence_metadata(evidence_id,criterion_sha256,artifact_sha256,test_files,git_revision) VALUES (?,?,?,?,?)',(eid,digest(dict(row)),artifact_sha,canonical(test_files or {}),git_revision))
            self._event('verification',{'criterion':row['id'],'passed':passed,'evidence':eid})
            if not passed: self.db.execute("UPDATE tasks SET status='FAILED',reason=?,next_action='Fix and reverify' WHERE id=?",(detail,row['task_id']))
            self.db.commit(); return {'id':eid,'passed':passed,'code':code,'detail':detail,'project_hash':ph}
        except Exception: self.db.rollback(); raise
    def _task_problems(self,tid,ph):
        problems=[]
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_invocations'").fetchone() and self.db.execute("SELECT 1 FROM agent_invocations WHERE task_id=? AND state='STARTED'",(tid,)).fetchone():
            problems.append({'task':tid,'reason':'agent execution outcome unknown'})
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operations'").fetchone():
            for op in self.db.execute('SELECT id,state,result FROM operations WHERE task_id=?',(tid,)):
                unresolved=op['state'] in ('PREPARED','EXECUTING','UNKNOWN','FAILED')
                if op['state']=='RECONCILED':
                    try: unresolved=json.loads(op['result']).get('status')!='SUCCEEDED'
                    except (ValueError,TypeError,AttributeError): unresolved=True
                if unresolved: problems.append({'operation':op['id'],'reason':'external operation '+op['state']})
        scope_table=self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scope_proposals'").fetchone()
        if scope_table and not self.db.execute("SELECT 1 FROM meta WHERE key='scope_criteria_revision_v1'").fetchone() and self.db.execute("SELECT 1 FROM scope_proposals p JOIN links l ON l.requirement_id=p.requirement WHERE p.status='APPLIED' AND l.task_id=?",(tid,)).fetchone():
            problems.append({'task':tid,'reason':'legacy scope amendment requires acceptance review'})
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scope_criteria_pending'").fetchone() and self.db.execute('SELECT 1 FROM scope_criteria_pending WHERE task_id=?',(tid,)).fetchone():
            problems.append({'task':tid,'reason':'updated acceptance criteria required'})
        for c in self.db.execute('SELECT * FROM criteria WHERE task_id=? ORDER BY id',(tid,)):
            ev=self.db.execute('SELECT * FROM evidence WHERE criterion_id=? ORDER BY created DESC,rowid DESC LIMIT 1',(c['id'],)).fetchone()
            if not ev: problems.append({'criterion':c['id'],'reason':'missing verification'})
            elif not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='evidence_metadata'").fetchone(): problems.append({'criterion':c['id'],'reason':'verification metadata missing; rerun verification'})
            elif not self.db.execute('SELECT 1 FROM evidence_metadata WHERE evidence_id=? AND criterion_sha256=?',(ev['id'],digest(dict(c)))).fetchone(): problems.append({'criterion':c['id'],'reason':'invalid verification metadata'})
            elif ev['task_id']!=tid or ev['source'] not in ('manual','automatic'): problems.append({'criterion':c['id'],'reason':'invalid verification provenance'})
            elif not ev['passed']: problems.append({'criterion':c['id'],'reason':'verification failed'})
            elif ev['project_hash']!=ph:
                self.db.execute('CREATE TABLE IF NOT EXISTS stale_evidence (evidence_id TEXT PRIMARY KEY REFERENCES evidence(id), observed_hash TEXT NOT NULL, observed REAL NOT NULL)')
                inserted=self.db.execute('INSERT OR IGNORE INTO stale_evidence VALUES (?,?,?)',(ev['id'],ph,now()))
                if inserted.rowcount: self._event('evidence_stale',{'evidence':ev['id'],'observed_hash':ph})
                problems.append({'criterion':c['id'],'reason':'stale verification'})
            elif self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stale_evidence'").fetchone() and self.db.execute('SELECT 1 FROM stale_evidence WHERE evidence_id=?',(ev['id'],)).fetchone(): problems.append({'criterion':c['id'],'reason':'verification previously invalidated'})
            elif self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='evidence_invalidations'").fetchone() and self.db.execute('SELECT 1 FROM evidence_invalidations WHERE task_id=? AND created>=?',(tid,ev['created'])).fetchone(): problems.append({'criterion':c['id'],'reason':'verification invalidated by scope change'})
        if not self._deps_done(tid): problems.append({'task':tid,'reason':'dependency incomplete'})
        return problems
    def gate(self):
        try: return self._gate_impl()
        except (AECSError,sqlite3.DatabaseError,OSError) as exc: return {'result':'INVALID','problems':[{'reason':str(exc),'action':'Inspect or restore the state'}],'blocked':[],'next':None}
    def _gate_impl(self):
        self.check_integrity(); ph=project_hash(self._meta('root')); problems=[]; blocked=[]
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operations'").fetchone():
            for op in self.db.execute("SELECT id,task_id,state,result FROM operations ORDER BY created"):
                unresolved = op['state'] in ('PREPARED','EXECUTING','UNKNOWN','FAILED')
                if op['state']=='RECONCILED':
                    try: unresolved = json.loads(op['result']).get('status') != 'SUCCEEDED'
                    except (ValueError, AttributeError, TypeError): unresolved = True
                if unresolved:
                    blocked.append({'task':op['task_id'], 'operation':op['id'],
                                    'reason':'external operation '+op['state'],
                                    'action':'Reconcile or resolve operation before acceptance'})
        for r in self.requirements():
            if r['mandatory'] and not self.db.execute('SELECT 1 FROM links WHERE requirement_id=?',(r['id'],)).fetchone(): problems.append({'requirement':r['id'],'reason':'uncovered requirement','action':'Link a task through an approved scope revision'})
        for t in self.list_tasks():
            if not t['mandatory']: continue
            if t['status']!='DONE':
                p={'task':t['id'],'reason':'status '+t['status'],'action':t['next_action'] or 'Complete and verify task'}
                if t['status']=='BLOCKED': p['block_reason']=t['reason']; blocked.append(p)
                else: problems.append(p)
            else:
                for p in self._task_problems(t['id'],ph): problems.append(dict(p,task=t['id'],action='Reopen/reverify after project changes'))
        for r in self.requirements():
            if r['mandatory']:
                linked=self.db.execute('SELECT tasks.id,tasks.status FROM links JOIN tasks ON tasks.id=links.task_id WHERE requirement_id=?',(r['id'],)).fetchall()
                incomplete=[x for x in linked if x['status']!='DONE']
                if incomplete and all(x['status']=='BLOCKED' for x in incomplete):
                    for x in incomplete:
                        if not any(b['task']==x['id'] for b in blocked):
                            t=self._task(x['id']); blocked.append({'task':x['id'],'reason':'status BLOCKED','block_reason':t['reason'],'action':t['next_action']})
                elif incomplete: problems.append({'requirement':r['id'],'reason':'linked tasks incomplete','action':'Complete linked tasks'})
                for x in linked:
                    if x['status']=='DONE':
                        for issue in self._task_problems(x['id'],ph): problems.append(dict(issue,requirement=r['id'],task=x['id'],action='Reverify linked task'))
        invalid=any(p.get('reason') in ('invalid verification metadata','invalid verification provenance') for p in problems)
        status='INVALID' if invalid else ('FAIL' if problems else ('BLOCKED' if blocked else 'PASS'))
        return {'result':status,'problems':problems,'blocked':blocked,'next':self.next(),'project_hash':ph}
    def checkpoint(self,note,next_action):
        from .capture import redact
        note=redact(note); next_action=redact(next_action)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            self.check_integrity(); self.db.execute('INSERT INTO checkpoints(time,note,next_action) VALUES (?,?,?)',(now(),note,next_action)); self._event('checkpoint',{'note':note,'next_action':next_action}); self.db.commit()
        except Exception: self.db.rollback(); raise
    def _retry_block(self,task):
        if task['attempts']>=int(self._meta('retry_budget')):
            return 'retry budget exhausted','Review last failure: '+(task['reason'] or 'no diagnosis recorded')
        return None
    def retry(self,tid,approach,result):
        from .capture import redact
        approach=redact(approach); result=redact(result)
        if not approach.strip() or not result.strip(): raise AECSError('approach and failure analysis required')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            self.check_integrity(); t=self._task(tid)
            if t['status']!='FAILED': raise AECSError('retry requires FAILED task')
            block=self._retry_block(t)
            if block:
                reason,action=block
                self.db.execute("UPDATE tasks SET status='BLOCKED',reason=?,next_action=? WHERE id=?",(reason,action,tid))
                self._event('transition',{'id':tid,'from':'FAILED','to':'BLOCKED','reason':reason})
                self.db.commit(); return {'status':'BLOCKED','attempts':t['attempts']}
            if self.db.execute('SELECT 1 FROM attempts WHERE task_id=? AND approach=?',(tid,approach)).fetchone(): raise AECSError('identical approach already attempted')
            n=t['attempts']+1
            self.db.execute('INSERT INTO attempts(task_id,time,approach,result) VALUES (?,?,?,?)',(tid,now(),approach,result))
            self.db.execute("UPDATE tasks SET attempts=?,status='IN_PROGRESS',reason=?,next_action=? WHERE id=?",(n,result,approach,tid))
            self._event('retry',{'task':tid,'attempt':n,'status':'IN_PROGRESS'}); self.db.commit(); return {'status':'IN_PROGRESS','attempts':n}
        except Exception: self.db.rollback(); raise
    def resume(self):
        self.check_integrity(); checkpoint=self.db.execute('SELECT * FROM checkpoints ORDER BY seq DESC LIMIT 1').fetchone()
        return {'goal':self._meta('request'),'integrity':'ok','current_hash':project_hash(self._meta('root')),'unfinished':[t for t in self.list_tasks() if t['status'] not in ('DONE','CANCELLED')],'next':self.next(),'checkpoint':dict(checkpoint) if checkpoint else None,'gate':self.gate(),'warning':'Inspect in-progress and external operations before repeating them; no automatic replay.'}
    def status(self):
        tasks=self.list_tasks(); active=next((x for x in tasks if x['status'] in ('IN_PROGRESS','IMPLEMENTED','VERIFYING','FAILED')),None)
        return {'goal':self._meta('request'),'active_task':active,'next':self.next(),'progress':{'total':len(tasks),'done':sum(t['status']=='DONE' for t in tasks)},'gate':self.gate()['result']}
    def close(self): self.db.close()
