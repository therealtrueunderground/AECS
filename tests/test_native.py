
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from aecs.core import AECSError

from aecs.native import NativeJobs, Owner, qualifies


class NativeTests(unittest.TestCase):
    def setUp(self):

        scratch=tempfile.TemporaryDirectory(); self.addCleanup(scratch.cleanup)
        base=Path(scratch.name); self.root=base/'project'; self.root.mkdir()
        self.settings={str(self.root):{'checks':{'test':[sys.executable,'-B','-c',"from pathlib import Path; assert Path('verified').read_text() == 'ok'"]}}}
        self.jobs=NativeJobs(base/'profile',base/'locks',self.settings)
        self.owner=Owner('desktop','session-a',''); self.other=Owner('telegram','session-b','123')
        self.request='Implement the output generator, then integrate the generated file and verify against the project tests.'
        self.plan={'request':self.request,'project':str(self.root),
                   'requirements':[{'id':'R','text':'Generate the expected output'}],
                   'tasks':[{'id':'T1','description':'Create output','requirements':['R'],'dependencies':[],
                             'criteria':[{'id':'C1','description':'Test recorded output','check':'test'}]},
                            {'id':'T2','description':'Verify integration','requirements':['R'],'dependencies':['T1'],
                             'criteria':[{'id':'C2','description':'Test integration','check':'test'}]}],
                   'calls':12,'wall_seconds':120}

    def test_confirmation_is_required_and_bound_to_session(self):
        self.assertFalse(qualifies('What time is it?'))
        self.assertTrue(qualifies(self.request))
        draft=self.jobs.draft(self.owner,self.plan)
        folder=self.jobs.directory(self.owner)
        self.assertFalse((folder/'state.db').exists())
        with self.assertRaises(AECSError): self.jobs.command(self.other,'confirm '+draft['digest'])
        with self.assertRaises(AECSError): self.jobs.command(self.owner,'confirm wrong')
        self.assertFalse((folder/'state.db').exists())

    def test_read_only_review_does_not_start_planning(self):
        self.assertFalse(qualifies('Review the integration notes, then verify the figures and audit the claims. Return findings only; do not edit anything.'))

    def test_plan_rejects_unregistered_commands_and_graph_cycles(self):
        self.plan['tasks'][0]['criteria'][0]['check']='arbitrary shell'
        with self.assertRaises(AECSError): self.jobs.draft(self.owner,self.plan)
        self.plan['tasks'][0]['criteria'][0]['check']='test'
        self.plan['tasks'][0]['dependencies']=['T2']
        with self.assertRaises(AECSError): self.jobs.draft(self.owner,self.plan)

    def test_worker_holds_project_lease_pause_and_resume(self):
        # The native worker and real controller are used; only inference is replaced.
        self.jobs.worker_module='tests.native_fake_worker'
        draft=self.jobs.draft(self.owner,self.plan)
        self.assertEqual(self.jobs.command(self.owner,'confirm '+draft['digest'])['state'],'STARTED')
        other=self.jobs.draft(self.other,self.plan)
        with self.assertRaisesRegex(AECSError,'project.*running'):
            self.jobs.command(self.other,'confirm '+other['digest'])
        self.jobs.command(self.owner,'pause')
        self.wait_for('PAUSED')
        with self.assertRaisesRegex(AECSError,'own|another session'):
            self.jobs.command(self.other,'confirm '+other['digest'])
        self.assertEqual(self.jobs.command(self.owner,'resume')['state'],'STARTED')
        status=self.wait_for('PASS')
        self.assertEqual((status['done'],status['total'],status['gate']),(2,2,'PASS'))
        self.assertEqual(status['controller_calls'],2)
        expected=self.jobs.directory(self.owner)/'state.db'
        self.assertEqual(status.get('database'),str(expected))
        with closing(sqlite3.connect(expected.as_uri()+'?mode=ro',uri=True)) as db:
            events={row[0] for row in db.execute('SELECT type FROM events')}
        self.assertTrue({'native_approved','native_worker_started','native_pause_requested','verification','native_worker_exit'}<=events)

    def wait_for(self,state):
        until=time.monotonic()+8
        while time.monotonic()<until:
            status=self.jobs.status(self.owner)
            if status['state']==state: return status
            if status['state'] in ('INVALID','FAIL','BLOCKED','STOPPED'): self.fail(str(status))
            time.sleep(.03)
        self.fail(str(self.jobs.status(self.owner)))
