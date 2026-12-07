"""Regression checks for approved scope amendments and updated criteria."""
import sys
import tempfile
import unittest
from pathlib import Path
from aecs import AECS, AECSError
from aecs.scope import Scope


class ScopeRevisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name) / 'project'
        root.mkdir()
        self.root = root
        self.a = AECS.init(Path(self.temp.name) / 'state.db', root, 'check',
            [{'id':'R','text':'file exists'}],
            [{'id':'T','description':'file','requirements':['R'],
              'criteria':[{'id':'C','description':'exists','kind':'artifact',
                           'spec':{'path':'result'}}]}])
        self.addCleanup(self.a.close)
        (root / 'result').write_text('OLD')
        self.a.start('T')
        self.a.transition('T','IMPLEMENTED')
        self.a.transition('T','VERIFYING')
        self.a.verify('C')
        self.a.transition('T','DONE')

    def test_scope_change_requires_new_criterion_and_reverification(self):
        scope = Scope(self.a)
        proposal = scope.propose('R','file contains NEW','user change')
        scope.apply(proposal,'approved')
        self.a.verify('C')
        with self.assertRaises(AECSError):
            self.a.transition('T','DONE')
        update = [{'id':'C','description':'file contains NEW','kind':'test',
                   'spec':{'argv':[sys.executable,'-c',
                           "from pathlib import Path; assert Path('result').read_text() == 'NEW'"]}}]
        scope.revise_criteria(proposal,update,'approved new criterion')
        self.assertFalse(self.a.verify('C')['passed'])
        (self.root/'result').write_text('NEW')
        self.a.retry('T','update file','old value')
        self.a.transition('T','IMPLEMENTED')
        self.a.transition('T','VERIFYING')
        self.assertTrue(self.a.verify('C')['passed'])
        self.a.transition('T','DONE')
        self.assertEqual(self.a.gate()['result'],'PASS')

    def test_criterion_revision_requires_terminal_approval(self):
        import io
        from aecs.scope import confirm_criteria_on_terminal
        scope=Scope(self.a); proposal=scope.propose('R','file contains NEW','change'); scope.apply(proposal,'approved')
        updates=[{'id':'C','description':'contains NEW','kind':'test','spec':{'argv':[sys.executable,'-c','pass']}}]
        with self.assertRaises(AECSError): confirm_criteria_on_terminal(scope,proposal,updates,io.StringIO('APPROVE '+proposal))
        self.assertNotEqual(self.a.gate()['result'],'PASS')
    def test_unchanged_criterion_cannot_clear_pending(self):
        scope=Scope(self.a)
        proposal=scope.propose('R','file contains NEW','change')
        scope.apply(proposal,'approved')
        with self.assertRaises(AECSError):
            scope.revise_criteria(proposal,[{'id':'C','description':'exists',
                'kind':'artifact','spec':{'path':'result'}}],'approved')
        self.assertNotEqual(self.a.gate()['result'],'PASS')
