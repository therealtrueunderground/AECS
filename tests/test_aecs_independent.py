"""Independent regression tests for AECS. Run from AECS project root.
No network, real credentials, or external service writes are used.
"""
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aecs import AECS, AECSError
from aecs.controller import Controller
from aecs.operations import Operations
from aecs.scope import Scope


class IndependentRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'project'
        self.root.mkdir()
        self.a = None
        self.addCleanup(self.close_db)

    def close_db(self):
        if self.a is not None:
            self.a.close()

    def init(self, n=1, chain=False, criterion=None):
        req = [{'id': f'R{i}', 'text': f'Create file {i}'} for i in range(n)]
        tasks = [{'id': f'T{i}', 'description': f'Create file {i}',
                  'priority': n-i, 'requirements': [f'R{i}'],
                  'dependencies': [f'T{i-1}'] if chain and i else [],
                  'criteria': [criterion or {'id': f'C{i}', 'description': 'file exists',
                                             'kind': 'artifact', 'spec': {'path': f'f{i}'}}]}
                 for i in range(n)]
        self.a = AECS.init(self.base / 'state.db', self.root, 'Create files', req, tasks)
        return self.a

    def finish(self, i=0):
        (self.root / f'f{i}').write_text('done')
        self.a.start(f'T{i}')
        self.a.transition(f'T{i}', 'IMPLEMENTED')
        self.a.transition(f'T{i}', 'VERIFYING')
        self.assertTrue(self.a.verify(f'C{i}')['passed'])
        self.a.transition(f'T{i}', 'DONE')

    def run_controller(self, agent, **limits):
        return Controller(self.a, agent, limits or {'iterations': 30, 'model_calls': 30}).run()

    def test_01_ten_mutating_dependent_tasks(self):
        self.init(10, chain=True)
        def agent(ctx):
            i = int(ctx['task']['id'][1:])
            (self.root / f'f{i}').write_text('done')
            return {'implemented': True}
        result = self.run_controller(agent)
        self.assertEqual(result['result'], 'PASS',
                         f"statuses={[t['status'] for t in self.a.list_tasks()]}; {result}")
        self.assertEqual(self.a.gate()['result'], 'PASS')

    def recover_state(self, state):
        self.init()
        (self.root / 'f0').write_text('done')
        self.a.start('T0')
        self.a.transition('T0', 'IMPLEMENTED')
        if state == 'VERIFYING':
            self.a.transition('T0', 'VERIFYING')
        self.a.close()
        self.a = AECS(self.base / 'state.db')
        calls = []
        def agent(ctx):
            calls.append(ctx)
            return {'implemented': True}
        result = self.run_controller(agent)
        self.assertEqual(result['result'], 'PASS', result)
        self.assertFalse(calls, 'Existing correct artifact should only need verification')

    def test_02_resume_implemented(self):
        self.recover_state('IMPLEMENTED')

    def test_03_resume_verifying(self):
        self.recover_state('VERIFYING')

    def test_04_successful_reconciliation_resumes_blocked_task(self):
        self.init()
        (self.root / 'f0').write_text('done')
        self.a.start('T0')
        ops = Operations(self.a)
        op = ops.prepare('local-test', 'key', task_id='T0')
        ops.begin(op)
        limits = {'iterations': 10, 'model_calls': 10}
        def agent(ctx):
            return {'implemented': True}
        first = Controller(self.a, agent, limits).run()
        self.assertEqual(first['result'], 'BLOCKED')
        second = Controller(self.a, agent, limits, reconcilers={
            'local-test': lambda key: {'status': 'SUCCEEDED', 'evidence': 'Local fixture confirmed'}
        }).run()
        self.assertEqual(second['result'], 'PASS', second)

    def test_05_pending_external_operation_prevents_pass(self):
        self.init()
        self.finish()
        ops = Operations(self.a)
        try:
            op = ops.prepare('local-test', 'key', task_id='T0')
            ops.begin(op)
        except AECSError:
            # Rejecting a new external operation on a completed task is valid.
            return
        self.assertNotEqual(self.a.gate()['result'], 'PASS')

    def test_06_wall_budget_covers_verification(self):
        self.init(criterion={'id': 'C0', 'description': 'slow test', 'kind': 'test',
                             'spec': {'argv': [sys.executable, '-c', 'import time;time.sleep(0.8)']}})
        class Agent:
            timeout = 10
            def __call__(self, ctx):
                return {'implemented': True}
        result = self.run_controller(Agent(), iterations=3, model_calls=3, wall_seconds=0.2)
        self.assertNotEqual(result['result'], 'PASS', result)

    def test_07_local_error_does_not_stop_independent_task(self):
        self.init(2)
        def agent(ctx):
            if ctx['task']['id'] == 'T0':
                raise RuntimeError('local fixture error')
            (self.root / 'f1').write_text('done')
            return {'implemented': True}
        self.run_controller(agent)
        self.assertEqual(self.a._task('T1')['status'], 'DONE')

    def test_08_changed_requirement_needs_updated_acceptance(self):
        self.init()
        self.finish()
        scope = Scope(self.a)
        proposal = scope.propose('R0', 'File f0 must contain NEW CONTENT', 'new acceptance condition')
        try:
            scope.apply(proposal, approval='User approved requirement change')
            self.a.verify('C0')
            self.a.transition('T0', 'DONE')
        except AECSError:
            # Blocking the old criterion or requiring explicit migration is valid.
            pass
        self.assertNotEqual(self.a.gate()['result'], 'PASS')


if __name__ == '__main__':
    unittest.main()
