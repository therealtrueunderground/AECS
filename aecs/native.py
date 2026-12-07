"""Hermes chat lifecycle: draft, explicit approval, and a leased AECS worker."""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .capture import contains_known_secret, redact
from .controller import Controller, checked_gate
from .core import AECS, AECSError, canonical

_ID = re.compile(r'[a-zA-Z][a-zA-Z0-9_-]{0,30}\Z')
_PHASES = (
    r'implement|build|create|refactor|исправ|реализ|разработ|созда|сдела|доработ|сборк',
    r'test|verif|validat|check|qa\b|проверк|проверь|проверить|тест|при[её]м',
    r'integrat|migrat|deploy|after that|then|интегр|миграц|затем|после этого|этап',
    r'research|analy[sz]|review|audit|исслед|проанализ|аудит|ревью',
)


def qualifies(text):
    if not isinstance(text,str): return False
    if re.match(r'^\s*AECS\s*:',text,re.I): return len(text.partition(':')[2].strip())>=30
    if not re.search(_PHASES[0],text,re.I): return False
    phases=sum(bool(re.search(pattern,text,re.I)) for pattern in _PHASES)
    items=len(re.findall(r'^\s*(?:[-*]|\d+[.)])\s+\S',text,re.M))
    return len(text.strip())>=85 and (phases>=3 or phases>=2 and items>=3)


@dataclass(frozen=True)
class Owner:
    surface: str
    session: str
    principal: str

    def identity(self):
        if not self.session or self.surface not in ('desktop','cli','tui','local','telegram'):
            raise AECSError('AECS needs a human Desktop, CLI/TUI or private Telegram session')
        if self.surface=='telegram' and not self.principal:
            raise AECSError('Telegram principal is missing')
        return ['telegram' if self.surface=='telegram' else 'local',self.session,self.principal if self.surface=='telegram' else '']


def _directory(path):
    path.mkdir(parents=True,mode=0o700,exist_ok=True)
    st=path.lstat()
    if not path.is_dir() or path.is_symlink() or st.st_uid!=os.getuid() or st.st_mode & 0o077:
        raise AECSError('AECS runtime directory must be private and owned by this user')
    return path


def _write(path,value):
    fd,name=tempfile.mkstemp(dir=path.parent,prefix='.pending-')
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            f.write(canonical(value)+'\n'); f.flush(); os.fsync(f.fileno())
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)


def _read(path):
    return json.loads(path.read_text('utf-8')) if path.is_file() else None


@contextmanager
def _lease(path):
    # Do not unlink lease files: contending processes need the same inode.
    fd=os.open(path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    locked=False
    try:
        try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB); locked=True
        except BlockingIOError: pass
        yield fd if locked else None
    finally: os.close(fd)


def _text(value,limit):
    if not isinstance(value,str) or not value.strip() or len(value)>limit or '\x00' in value or contains_known_secret(value):
        raise AECSError('invalid or sensitive plan text')
    return value.strip()


def _id(value):
    if not isinstance(value,str) or not _ID.fullmatch(value): raise AECSError('invalid plan identifier')
    return value


def _items(value,maximum):
    if not isinstance(value,list) or len(value)>maximum: raise AECSError('invalid plan list')
    return value


def _outstanding(db_path):
    if not db_path.is_file(): raise AECSError('previous project run is missing its state')
    with closing(sqlite3.connect(db_path.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return (db.execute("SELECT 1 FROM tasks WHERE mandatory=1 AND status!='DONE'").fetchone() is not None
                or 'agent_invocations' in tables and db.execute("SELECT 1 FROM agent_invocations WHERE state='STARTED'").fetchone() is not None
                or 'operations' in tables and db.execute("SELECT 1 FROM operations WHERE state NOT IN ('SUCCEEDED','RECONCILED') OR (state='RECONCILED' AND CASE WHEN json_valid(result) THEN json_extract(result,'$.status') IS NOT 'SUCCEEDED' ELSE 1 END)").fetchone() is not None)


class NativeJobs:
    worker_module='aecs.native_worker'

    def __init__(self,home,project_locks,projects,*,hermes_home=None):
        self.home=Path(home); self.locks=Path(project_locks)
        self.projects=projects if isinstance(projects,dict) else {}
        self.hermes_home=hermes_home

    def directory(self,owner):
        return self.home/hashlib.sha256(canonical(owner.identity()).encode()).hexdigest()

    def _project(self,value):
        if not isinstance(value,str) or not Path(value).is_absolute(): raise AECSError('select an approved absolute project path')
        root=Path(value).resolve(strict=True)
        if str(root) not in self.projects or not root.is_dir(): raise AECSError('project is not in the operator allowlist')
        if self.home.resolve().is_relative_to(root) or self.locks.resolve().is_relative_to(root):
            raise AECSError('project must not contain AECS runtime data')
        return root

    def _normalize(self,args):
        request=_text(args.get('request'),65000)
        if not qualifies(request): raise AECSError('not a multi-stage request; handle it as a normal chat')
        root=self._project(args.get('project'))
        config=self.projects[str(root)]
        checks=config.get('checks',{}) if isinstance(config,dict) else {}
        tmax=24
        req=[{'id':_id(r['id']),'text':_text(r['text'],1600)} for r in _items(args['requirements'],tmax)]
        tasks=[]
        for t in _items(args['tasks'],tmax):
            criteria=[]
            for c in _items(t['criteria'],8):
                name=_id(c['check']); argv=checks.get(name)
                if (not isinstance(argv,list) or not argv or len(argv)>32 or not all(isinstance(x,str) and x and len(x)<=2048 and not contains_known_secret(x) for x in argv)
                        or not Path(argv[0]).is_absolute() or not os.access(argv[0],os.X_OK)):
                    raise AECSError('criterion must select an operator-configured executable check')
                criteria.append({'id':_id(c['id']),'description':_text(c['description'],1000),'kind':'test','spec':{'argv':list(argv)},'check':name})
            tasks.append({'id':_id(t['id']),'description':_text(t['description'],2000),
                          'requirements':[_id(i) for i in _items(t['requirements'],tmax)],
                          'dependencies':[_id(i) for i in _items(t['dependencies'],tmax)],'criteria':criteria})
        calls,wall=args.get('calls'),args.get('wall_seconds')
        if type(calls) is not int or not 1<=calls<=100 or type(wall) is not int or not 30<=wall<=7200:
            raise AECSError('budget outside supported bounds (1–100 calls, 30–7200 seconds)')
        if len(tasks)<2 or not req: raise AECSError('AECS draft needs at least two linked tasks and a requirement')
        if any(not t['requirements'] for t in tasks) or {r['id'] for r in req}!={r for t in tasks for r in t['requirements']}:
            raise AECSError('every task and requirement must be linked')
        return {'request':request,'project':str(root),'requirements':req,'tasks':tasks,
                'limits':{'model_calls':calls,'iterations':calls,'wall_seconds':wall}}

    def _check_project(self,draft):
        root=self._project(draft['project']); checks=self.projects[str(root)]['checks']
        for task in draft['tasks']:
            for c in task['criteria']:
                if checks.get(c['check'])!=c['spec']['argv'] or not os.access(c['spec']['argv'][0],os.X_OK):
                    raise AECSError('approved project checks changed; operator must review a new plan')
        return root

    def draft(self,owner,args):
        path=self.directory(owner)
        try: draft=self._normalize(args)
        except (ValueError, KeyError, AttributeError, TypeError, OSError) as exc: raise AECSError('invalid AECS project or plan') from exc
        _directory(self.home); _directory(path)
        with _lease(path/'control.lock') as lock:
            if lock is None: raise AECSError('session control is busy')
            if (path/'state.db').exists(): raise AECSError('session already has an approved run; use /aecs status or open a new session')
            try:
                with tempfile.TemporaryDirectory(dir=path,prefix='validation-') as tmp:
                    with closing(AECS.init(Path(tmp)/'validate.db',draft['project'],draft['request'],draft['requirements'],draft['tasks'])): pass
            except sqlite3.Error as exc: raise AECSError('invalid requirement/task dependency graph') from exc
            draft['digest']=hashlib.sha256(canonical([owner.identity(),draft]).encode()).hexdigest()[:24]
            _write(path/'draft.json',draft)
        return {'state':'DRAFT','project':draft['project'],'digest':draft['digest'],'limits':draft['limits'],'requirements':len(draft['requirements']),
                'tasks':len(draft['tasks']),'review':'Use /aecs plan 1 (then other pages) before confirming.',
                'confirm':'/aecs confirm '+draft['digest']}

    def status(self,owner):
        path=self.directory(owner); draft=_read(path/'draft.json')
        if not draft: return {'state':'NONE','controller':'NOT_STARTED'}
        info={'state':'DRAFT','controller':'NOT_STARTED','project':draft['project'],'run':draft['digest'],'limits':draft['limits'],'mode':'AUTO'}
        target=path/'state.db'
        if not target.is_file(): return info
        info['database']=str(target)
        with _lease(path/'worker.lock') as lock: running=lock is None
        worker=_read(path/'worker.json') or {}
        info.update(state=('PAUSING' if (path/'pause').is_file() else 'RUNNING') if running else worker.get('state','STOPPED'),
                    controller='ACTIVE' if running else 'STOPPED',pid=worker.get('pid'),reason=worker.get('reason'))
        if not running and info['state']=='RUNNING': info.update(state='STOPPED',reason='worker exited without a result; inspect and resume')
        with closing(sqlite3.connect(target.as_uri()+'?mode=ro',uri=True)) as db:
            db.row_factory=sqlite3.Row; a=AECS.__new__(AECS); a.db=db; a.path=str(target)
            db.execute('BEGIN')
            tasks=a.list_tasks(); active=next((t for t in tasks if t['status'] in ('IN_PROGRESS','IMPLEMENTED','VERIFYING','FAILED','BLOCKED')),None)
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            info.update(done=sum(t['status']=='DONE' for t in tasks),total=len(tasks),active_task=active['id'] if active else None)
            if active: info.update(task_status=active['status'],task_reason=active['reason'] or None)
            info['controller_calls']=db.execute('SELECT calls FROM controller_budget').fetchone()[0] if 'controller_budget' in tables else 0
            if active and 'single_model_steps' in tables:
                step=db.execute('SELECT depth,role FROM single_model_steps WHERE task_id=? ORDER BY seq DESC LIMIT 1',(active['id'],)).fetchone()
                if step: info.update(mode=('FAST','STANDARD','DEEP')[step['depth']],role=step['role'])
            gate=checked_gate(a); info['gate']=gate['result']
        return info

    def _launch(self,path,draft):
        root=self._check_project(draft)
        _directory(self.locks)
        # Block identical and overlapping roots across profiles/frontends.
        key=hashlib.sha256(str(root).encode()).hexdigest()
        with _lease(self.locks/'projects.lock') as index:
            if index is None: raise AECSError('project launch registry is busy; retry the command')
            for other in self.locks.glob('*.root.json'):
                entry=_read(other)
                if not isinstance(entry,dict): raise AECSError('invalid project ownership registry')
                other_root=Path(entry['root'])
                if root.is_relative_to(other_root) or other_root.is_relative_to(root):
                    with _lease(self.locks/(other.name.split('.')[0]+'.lock')) as probe:
                        if probe is None: raise AECSError('project is already running in another session')
                        old_db=Path(entry['db'])
                        if old_db!=path/'state.db' and _outstanding(old_db):
                            raise AECSError('unfinished or unresolved project run belongs to another session')
            with _lease(self.locks/(key+'.lock')) as lease, _lease(path/'worker.lock') as job_lock:
                if lease is None or job_lock is None: raise AECSError('project or session already running')
                db=path/'state.db'
                if not db.exists():
                    with closing(AECS.init(db,root,draft['request'],draft['requirements'],draft['tasks'])) as a:
                        a._event('native_approved',{'run':draft['digest'],'limits':draft['limits']})
                _write(self.locks/(key+'.root.json'),{'root':str(root),'db':str(db)})
                with closing(AECS(db)) as a:
                    budget_exists=a.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='controller_budget'").fetchone()
                    if budget_exists:
                        limits,started,calls,iterations=a.db.execute('SELECT limits,started,calls,iterations FROM controller_budget').fetchone()
                        limits=json.loads(limits)
                        if time.time()-started>=limits['wall_seconds'] or calls>=limits['model_calls'] or iterations>=limits['iterations']:
                            raise AECSError('approved budget exhausted; no automatic renewal')
                (path/'pause').unlink(missing_ok=True)
                _write(path/'worker.json',{'state':'RUNNING','reason':'controller starting'})
                pkg=str(Path(__file__).resolve().parent.parent)
                boot=f'import sys,runpy; sys.path.insert(0,{pkg!r}); runpy.run_module({self.worker_module!r},run_name="__main__")'
                env=os.environ.copy()
                if self.hermes_home is not None: env['HERMES_HOME']=str(self.hermes_home)
                for k in list(env):
                    if k.startswith('HERMES_SESSION_'): env.pop(k)
                try:
                    p=subprocess.Popen([sys.executable,'-I','-B','-c',boot,str(path),str(lease),str(job_lock)],
                                       cwd=root,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                       start_new_session=True,pass_fds=(lease,job_lock))
                except OSError:
                    _write(path/'worker.json',{'state':'STOPPED','reason':'could not launch controller'}); raise
                threading.Thread(target=p.wait,daemon=True).start()
                return {'state':'STARTED','pid':p.pid,'project':str(root),'run':draft['digest'],'progress':'/aecs status'}

    def command(self,owner,text):
        path=self.directory(owner); parts=text.split()
        action=parts[0].lower() if parts else 'status'
        if action=='status' and len(parts)<=1: return self.status(owner)
        if action=='help': return {'commands':'/aecs status | plan [page] | confirm <digest> | pause | resume',
                                   'draft':'Send a multi-stage brief in chat. Start with AECS: to ask explicitly.'}
        if not path.is_dir(): raise AECSError('no draft for this session')
        with _lease(path/'control.lock') as lock:
            if lock is None: raise AECSError('session control is busy')
            draft=_read(path/'draft.json')
            if not draft: raise AECSError('no draft for this session')
            if action=='plan' and len(parts)<=2:
                page=parts[1] if len(parts)==2 else '1'
                if not page.isascii() or not page.isdigit() or len(page)>3: raise AECSError('invalid plan page')
                i=int(page)-1
                if i<0 or i>=len(draft['tasks']): raise AECSError('invalid plan page')
                t=draft['tasks'][i]; req=[r for r in draft['requirements'] if r['id'] in t['requirements']]
                return {**{k:draft[k] for k in ('project','digest','limits')},'page':i+1,'pages':len(draft['tasks']),
                        'requirements':req,'task':t,'checks_run_as_host_user':True}
            db=path/'state.db'
            if action=='confirm' and len(parts)==2:
                if parts[1]!=draft['digest']: raise AECSError('confirmation must name the current draft digest')
                if db.exists(): raise AECSError('already confirmed; use /aecs status or /aecs resume')
                return self._launch(path,draft)
            if not db.is_file(): raise AECSError('confirm the draft first; no controller started')
            if action=='pause' and len(parts)==1:
                with _lease(path/'worker.lock') as lease:
                    if lease is not None: return {'state':'STOPPED','reason':'no running controller'}
                    _write(path/'pause',{'requested':time.time()})
                    with closing(AECS(db)) as a: a._event('native_pause_requested',{'run':draft['digest']})
                    return {'state':'PAUSING','reason':'stop before the next role/check; the active call may finish'}
            if action=='resume' and len(parts)==1:
                status=self.status(owner)
                if status['gate']=='PASS': return status
                if status['state'] in ('RUNNING','PAUSING','BLOCKED','INVALID','FAIL'):
                    raise AECSError('controller is running or requires operator recovery; see /aecs status')
                return self._launch(path,draft)
            raise AECSError('unknown AECS command; use /aecs help')


def run_worker(folder,agent_factory):
    """Run with inherited leases; no turn is started by the chat tool itself."""
    path=Path(folder); draft=_read(path/'draft.json'); pause=path/'pause'
    def state(value,reason=None): _write(path/'worker.json',{'state':value,'reason':reason,'pid':os.getpid()})
    state('RUNNING')
    try:
        if not isinstance(draft,dict): raise AECSError('approved plan missing')
        with closing(AECS(path/'state.db')) as a:
            if a._meta('root')!=draft['project']: raise AECSError('approved project binding changed')
            a._event('native_worker_started',{'run':draft['digest'],'pid':os.getpid(),'mode':'auto'})
            agent=agent_factory(a)
            result=Controller(a,agent,draft['limits'],pause_requested=pause.is_file).run()
            a._event('native_worker_exit',{'result':result['result'],'reason':result.get('reason')})
        reason=result.get('reason')
        state('PAUSED' if reason=='pause requested' else result['result'],reason)
    except (AECSError,OSError,sqlite3.Error,ValueError) as exc:
        state('BLOCKED',redact(str(exc))[:300] or type(exc).__name__)
