"""Recorded, explicitly approved scope amendments for cooperative users."""
import uuid
from .core import AECSError, KINDS, canonical, digest, now

class Scope:
    def __init__(self, a):
        self.a=a; db=a.db
        db.execute('CREATE TABLE IF NOT EXISTS scope_versions (version INTEGER PRIMARY KEY, created REAL NOT NULL, snapshot TEXT NOT NULL, reason TEXT NOT NULL, approval TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS scope_proposals (id TEXT PRIMARY KEY, requirement TEXT NOT NULL REFERENCES requirements(id), old_text TEXT NOT NULL, new_text TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS evidence_invalidations (seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES tasks(id), created REAL NOT NULL, reason TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS scope_criteria_pending (proposal TEXT NOT NULL REFERENCES scope_proposals(id), task_id TEXT NOT NULL REFERENCES tasks(id), PRIMARY KEY(proposal,task_id))')
        db.execute('BEGIN IMMEDIATE')
        try:
            a.check_integrity()
            if not db.execute("SELECT 1 FROM meta WHERE key='scope_criteria_revision_v1'").fetchone():
                # Older state files may contain applied scope changes whose old
                # acceptance criteria were previously accepted unchanged.
                db.execute("INSERT OR IGNORE INTO scope_criteria_pending(proposal,task_id) SELECT p.id,l.task_id FROM scope_proposals p JOIN links l ON l.requirement_id=p.requirement WHERE p.status='APPLIED'")
                db.execute("INSERT INTO meta(key,value) VALUES ('scope_criteria_revision_v1','1')")
            if not db.execute('SELECT 1 FROM scope_versions').fetchone(): db.execute('INSERT INTO scope_versions VALUES (1,?,?,?,?)',(now(),canonical(a._scope(db)),'initial scope','initial user request'))
            db.commit()
        except Exception: db.rollback(); raise
    def history(self): return [dict(r) for r in self.a.db.execute('SELECT * FROM scope_versions ORDER BY version')]
    def add_tasks(self, tasks, reason):
        """Append work without modifying or dropping existing requirements."""
        from .capture import contains_known_secret
        if contains_known_secret(canonical([tasks,reason])): raise AECSError('tasks contain a known secret')
        if not tasks or not reason.strip(): raise AECSError('tasks and reason required')
        db=self.a.db; db.execute('BEGIN IMMEDIATE')
        try:
            self.a.check_integrity()
            for t in tasks:
                if not t.get('id') or not t.get('description','').strip() or not t.get('criteria') or not t.get('requirements'):
                    raise AECSError('task id, description, criteria and requirements required')
                db.execute('INSERT INTO tasks(id,parent,description,priority,mandatory,status,next_action) VALUES (?,NULL,?,?,?,?,?)',(t['id'],t['description'],int(t.get('priority',0)),int(t.get('mandatory',True)),'PENDING',t.get('next_action','')))
            for t in tasks:
                tid=t['id']; parent=t.get('parent')
                if parent:
                    db.execute('UPDATE tasks SET parent=? WHERE id=?',(parent,tid))
                    db.execute("UPDATE tasks SET status='VERIFYING',next_action='Reverify after task addition' WHERE id=? AND status='DONE'",(parent,))
                    db.execute('INSERT INTO evidence_invalidations(task_id,created,reason) VALUES (?,?,?)',(parent,now(),'child task added'))
                for rid in t['requirements']: db.execute('INSERT INTO links VALUES (?,?)',(rid,tid))
                for dep in t.get('dependencies',[]): db.execute('INSERT INTO deps VALUES (?,?)',(tid,dep))
                for c in t['criteria']:
                    if c.get('kind') not in KINDS or not c.get('id') or not c.get('description','').strip(): raise AECSError('invalid criterion')
                    db.execute('INSERT INTO criteria VALUES (?,?,?,?,?)',(c['id'],tid,c['description'],c['kind'],canonical(c.get('spec',{}))))
            self.a._validate_graph(db)
            db.execute('UPDATE meta SET value=? WHERE key=?',(digest(self.a._scope(db)),'scope_hash'))
            version=db.execute('SELECT MAX(version)+1 FROM scope_versions').fetchone()[0]
            db.execute('INSERT INTO scope_versions VALUES (?,?,?,?,?)',(version,now(),canonical(self.a._scope(db)),reason,'additive user instruction'))
            self.a._event('tasks_added',{'ids':[t['id'] for t in tasks],'version':version}); db.commit()
        except Exception: db.rollback(); raise
    def propose(self, requirement, new_text, reason):
        from .capture import contains_known_secret
        if contains_known_secret(canonical([new_text,reason])): raise AECSError('proposal contains a known secret')
        if not new_text.strip() or not reason.strip(): raise AECSError('new text and reason required')
        db=self.a.db; db.execute('BEGIN IMMEDIATE')
        try:
            self.a.check_integrity(); row=db.execute('SELECT text FROM requirements WHERE id=?',(requirement,)).fetchone()
            if not row: raise AECSError('unknown requirement')
            if row['text']==new_text: raise AECSError('scope unchanged')
            pid=str(uuid.uuid4()); db.execute('INSERT INTO scope_proposals VALUES (?,?,?,?,?,?,?)',(pid,requirement,row['text'],new_text,reason,'PROPOSED',now())); self.a._event('scope_proposed',{'id':pid,'requirement':requirement}); db.commit(); return pid
        except Exception: db.rollback(); raise
    def apply(self, proposal, approval):
        if not approval.strip(): raise AECSError('explicit user approval required')
        db=self.a.db; db.execute('BEGIN IMMEDIATE')
        try:
            self.a.check_integrity(); p=db.execute('SELECT * FROM scope_proposals WHERE id=?',(proposal,)).fetchone()
            if not p or p['status']!='PROPOSED': raise AECSError('proposal is not pending')
            current=db.execute('SELECT text FROM requirements WHERE id=?',(p['requirement'],)).fetchone()
            if not current or current['text']!=p['old_text']: raise AECSError('proposal is stale')
            affected=db.execute('''WITH RECURSIVE affected(id) AS (
                SELECT task_id FROM links WHERE requirement_id=?
                UNION SELECT deps.task_id FROM deps JOIN affected ON deps.dependency=affected.id)
                SELECT id FROM affected''',(p['requirement'],)).fetchall()
            db.execute('UPDATE requirements SET text=? WHERE id=?',(p['new_text'],p['requirement']))
            db.execute('INSERT INTO scope_criteria_pending(proposal,task_id) SELECT ?,task_id FROM links WHERE requirement_id=?',(proposal,p['requirement']))
            for row in affected:
                tid=row['id']; db.execute('INSERT INTO evidence_invalidations(task_id,created,reason) VALUES (?,?,?)',(tid,now(),'scope changed '+proposal))
                db.execute("UPDATE tasks SET status='VERIFYING',next_action='Reverify after scope change' WHERE id=? AND status='DONE'",(tid,))
            db.execute('UPDATE scope_proposals SET status=? WHERE id=?',('APPLIED',proposal))
            db.execute('UPDATE meta SET value=? WHERE key=?',(digest(self.a._scope(db)),'scope_hash'))
            version=db.execute('SELECT MAX(version)+1 FROM scope_versions').fetchone()[0]
            db.execute('INSERT INTO scope_versions VALUES (?,?,?,?,?)',(version,now(),canonical(self.a._scope(db)),p['reason'],approval)); self.a._event('scope_applied',{'id':proposal,'version':version}); db.commit()
        except Exception: db.rollback(); raise

    def revise_criteria(self, proposal, updates, approval):
        """Accept explicit criterion revisions for every affected linked task.

        This records an approval, not proof the new tests fully express the
        requirement. Old evidence remains invalid and must be re-run.
        """
        from .capture import contains_known_secret
        if not isinstance(approval,str) or not approval.strip(): raise AECSError('explicit approval required')
        if not isinstance(updates,list) or not updates or contains_known_secret(canonical([updates,approval])): raise AECSError('valid criteria updates required')
        db=self.a.db; db.execute('BEGIN IMMEDIATE')
        try:
            self.a.check_integrity()
            row=db.execute("SELECT * FROM scope_proposals WHERE id=? AND status='APPLIED'",(proposal,)).fetchone()
            pending={r['task_id'] for r in db.execute('SELECT task_id FROM scope_criteria_pending WHERE proposal=?',(proposal,))}
            if not row or not pending: raise AECSError('no pending criterion revisions for proposal')
            revised=set(); seen=set()
            for item in updates:
                if not isinstance(item,dict) or set(item)!={'id','description','kind','spec'}: raise AECSError('criterion update must specify id, description, kind and spec')
                cid=item['id']; description=item['description']; kind=item['kind']; spec=item['spec']
                if not isinstance(cid,str) or cid in seen or not isinstance(description,str) or not description.strip() or kind not in KINDS or not isinstance(spec,dict): raise AECSError('invalid criterion update')
                old=db.execute('SELECT * FROM criteria WHERE id=?',(cid,)).fetchone()
                if not old or old['task_id'] not in pending: raise AECSError('criterion is not linked to affected task')
                encoded=canonical(spec)
                if (old['description'],old['kind'],old['spec'])==(description,kind,encoded): raise AECSError('criterion unchanged')
                db.execute('UPDATE criteria SET description=?,kind=?,spec=? WHERE id=?',(description,kind,encoded,cid))
                seen.add(cid); revised.add(old['task_id'])
            if revised!=pending: raise AECSError('each affected task requires a revised criterion')
            for tid in pending:
                db.execute('INSERT INTO evidence_invalidations(task_id,created,reason) VALUES (?,?,?)',(tid,now(),'criteria revised '+proposal))
            db.execute('DELETE FROM scope_criteria_pending WHERE proposal=?',(proposal,))
            db.execute('UPDATE meta SET value=? WHERE key=?',(digest(self.a._scope(db)),'scope_hash'))
            version=db.execute('SELECT MAX(version)+1 FROM scope_versions').fetchone()[0]
            db.execute('INSERT INTO scope_versions VALUES (?,?,?,?,?)',(version,now(),canonical(self.a._scope(db)),'criteria revised for '+proposal,approval))
            self.a._event('criteria_revised',{'proposal':proposal,'version':version,'criteria':sorted(seen)})
            db.commit()
        except Exception: db.rollback(); raise


def confirm_criteria_on_terminal(scope, proposal, updates, terminal, output=None):
    """Review exact criterion changes on the controlling terminal."""
    if not terminal.isatty(): raise AECSError('approval requires a controlling terminal')
    output=terminal if output is None else output
    import json
    old=[]
    for item in updates:
        if not isinstance(item,dict) or 'id' not in item: raise AECSError('invalid criterion update')
        row=scope.a.db.execute('SELECT id,description,kind,spec FROM criteria WHERE id=?',(item['id'],)).fetchone()
        if not row: raise AECSError('unknown criterion')
        old.append(dict(row))
    show=lambda value: json.dumps(value,ensure_ascii=True)
    output.write('\nProposal '+show(proposal)+'\nOld criteria: '+show(old)+'\nNew criteria: '+show(updates)+'\nType APPROVE '+proposal+' to approve: '); output.flush()
    if terminal.readline().strip()!='APPROVE '+proposal: raise AECSError('criterion changes not approved')
    scope.revise_criteria(proposal,updates,approval='interactive terminal confirmation')


def confirm_on_terminal(scope, proposal, terminal, output=None):
    """Interactive approval; not authentication against a same-UID process."""
    if not terminal.isatty(): raise AECSError('approval requires a controlling terminal')
    output=terminal if output is None else output
    row=scope.a.db.execute('SELECT * FROM scope_proposals WHERE id=? AND status=?',(proposal,'PROPOSED')).fetchone()
    if not row: raise AECSError('proposal is not pending')
    import json
    show=lambda value: json.dumps(value,ensure_ascii=True)
    output.write('\nRequirement '+show(row['requirement'])+'\nOld: '+show(row['old_text'])+'\nNew: '+show(row['new_text'])+'\nReason: '+show(row['reason'])+'\nType APPROVE '+proposal+' to approve: '); output.flush()
    if terminal.readline().strip()!='APPROVE '+proposal: raise AECSError('scope change not approved')
    scope.apply(proposal,approval='interactive terminal confirmation')
