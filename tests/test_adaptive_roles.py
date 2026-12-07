"""Offline acceptance for adaptive Hermes schedules and the unchanged controller gate."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from aecs import AECS
from aecs.controller import Controller
from aecs.hermes_single import GatewaySingleAgent


class OfflineGateway(GatewaySingleAgent):
    def __init__(self, a, outcomes=None):
        # Exercise the production schedule and durable controller; no Hermes process.
        from aecs.hermes_single import HermesSingleAgent
        HermesSingleAgent.__init__(self,a,executable=sys.executable,timeout=10,depth='auto')
        self.calls=[]; self.outcomes=outcomes or {}

    def _invoke(self, tid, prompt):
        role=prompt.split('You are acting as ',1)[-1].split(' ',1)[0]
        self.calls.append((tid,role,prompt))
        action=self.outcomes.get((tid,role),{})
        if callable(action): action=action(self)
        assert isinstance(action,dict)
        body={'summary':'bounded evidence','risk':False,'needs_changes':False,**action}
        return {'text':json.dumps(body),'session_id':f'offline-{len(self.calls)}'}


class AdaptiveTests(unittest.TestCase):
    def setup_case(self, specs, initial='correct', retry_budget=3):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)/'work'; root.mkdir()
        (root/'result').write_text(initial)
        tasks=[{'id':f'T{i}','description':description,'requirements':['R'],
                'criteria':[{'id':f'C{i}','description':'check exact output','kind':'test',
                    'spec':{'argv':[sys.executable,'-B','-c',"from pathlib import Path; assert Path('result').read_text() == 'correct'"]}}]}
               for i,description in enumerate(specs)]
        a=AECS.init(Path(tmp.name)/'state.db',root,'Maintain the workspace',[{'id':'R','text':'Preserve correct output'}],tasks,retry_budget=retry_budget)
        self.addCleanup(a.close)
        return a,root

    def run_agent(self,a,agent,calls=30):
        return Controller(a,agent,{'iterations':calls,'model_calls':calls}).run()

    def test_adaptive_role_counts_and_executable_acceptance(self):
        a,_=self.setup_case(['Fix a typo in the display label','Refactor a reporting module','Change authentication permissions'])
        agent=OfflineGateway(a)
        self.assertEqual(self.run_agent(a,agent)['result'],'PASS')
        by_task=[[role for tid,role,_ in agent.calls if tid==f'T{i}'] for i in range(3)]
        self.assertEqual(by_task,[['developer'],['analyst-architect','developer','critic-qa-security'],
                                 ['analyst','architect','developer','critic','qa','security']])
        self.assertEqual(a.db.execute('SELECT calls FROM controller_budget').fetchone()[0],10)
        self.assertEqual(a.db.execute('SELECT count(DISTINCT criterion_id) FROM evidence WHERE passed=1').fetchone()[0],3)

    def test_failed_programmatic_check_escalates_and_uses_same_retry_budget(self):
        a,root=self.setup_case(['Fix a typo in the display label'],initial='wrong')
        def fix_on_second_development(agent):
            if sum(role=='developer' for _,role,_ in agent.calls)==2: (root/'result').write_text('correct')
            return {}
        agent=OfflineGateway(a,{('T0','developer'):fix_on_second_development,('T0','retry'):{'summary':'Replace the wrong output and re-run the exact criterion'}})
        self.assertEqual(self.run_agent(a,agent,calls=5)['result'],'PASS')
        self.assertEqual([r for _,r,_ in agent.calls],['developer','retry','analyst-architect','developer','critic-qa-security'])
        self.assertEqual([r[0] for r in a.db.execute('SELECT passed FROM evidence ORDER BY created')],[0,1])
        self.assertEqual(a._task('T0')['attempts'],1)

    def test_risk_deepens_review_without_replaying_completed_development(self):
        a,_=self.setup_case(['Refactor a reporting module'])
        agent=OfflineGateway(a,{('T0','critic-qa-security'):{'risk':True}})
        self.assertEqual(self.run_agent(a,agent)['result'],'PASS')
        self.assertEqual([r for _,r,_ in agent.calls],['analyst-architect','developer','critic-qa-security','analyst','architect','critic','qa','security'])

    def test_scope_bound_architecture_and_compact_handoff(self):
        a,_=self.setup_case(['Refactor module A','Refactor module B'])
        agent=OfflineGateway(a,{('T0','analyst-architect'):{'project_architecture':'One project decision','summary':'x'*1500},
                                ('T1','analyst-architect'):{'project_architecture':'Do not overwrite'}})
        self.assertEqual(self.run_agent(a,agent)['result'],'PASS')
        packets={(t,r):json.loads(p.split('\nDATA:\n',1)[1]) for t,r,p in agent.calls}
        self.assertNotIn('project_architecture',packets['T0','analyst-architect'])
        self.assertEqual(packets['T1','analyst-architect']['project_architecture'],'One project decision')
        self.assertNotIn('project_requirements',packets['T1','analyst-architect'])
        self.assertEqual(len(packets['T0','developer']['handoff'][0]['summary']),700)
        self.assertEqual(a.db.execute('SELECT summary FROM single_model_architecture').fetchone()[0],'One project decision')

    def test_completed_fast_receipt_resumes_without_resubmit(self):
        a,_=self.setup_case(['Fix typo in display label'])
        agent=OfflineGateway(a)
        controller=Controller(a,agent,{'iterations':1,'model_calls':1})
        a.start('T0'); controller._reserve()
        a.db.execute("INSERT INTO agent_invocations VALUES ('old','T0','STARTED',0)")
        a.db.execute('INSERT INTO single_model_steps(invocation,task_id,scope,attempt,depth,role) VALUES (?,?,?,?,?,?)',
                     ('old','T0',a._meta('scope_hash'),0,0,'developer'))
        agent._read_admission=lambda invocation,timeout: {'completed':True,'session_id':'old-session',
                                         'text':'{"summary":"recovered","risk":false,"needs_changes":false}'}
        self.assertEqual(controller.run()['result'],'PASS')
        self.assertEqual(agent.calls,[])
        self.assertEqual(a.db.execute("SELECT state FROM agent_invocations WHERE id='old'").fetchone()[0],'SETTLED')

    def test_settled_fast_result_survives_crash_before_task_transition(self):
        a,_=self.setup_case(['Fix typo in display label'])
        agent=OfflineGateway(a)
        controller=Controller(a,agent,{'iterations':1,'model_calls':1})
        a.start('T0'); controller._reserve()
        a.db.execute("INSERT INTO agent_invocations VALUES ('old','T0','STARTED',0)")
        result=agent({'task':dict(a._task('T0')),'criteria':[{'id':'C0','kind':'test','description':'check exact output'}]})
        self.assertTrue(result['implemented'])
        a.db.execute("UPDATE agent_invocations SET state='SETTLED' WHERE id='old'")
        self.assertEqual(a._task('T0')['status'],'IN_PROGRESS')
        self.assertEqual(controller.run()['result'],'PASS')
        self.assertEqual(len(agent.calls),1)

    def test_risk_cannot_bypass_call_limit(self):
        a,_=self.setup_case(['Fix typo in display label'])
        agent=OfflineGateway(a,{('T0','developer'):{'risk':True}})
        out=self.run_agent(a,agent,calls=1)
        self.assertEqual(out['result'],'BLOCKED')
        self.assertEqual(len(agent.calls),1)
        self.assertEqual(a.db.execute('SELECT count(*) FROM evidence').fetchone()[0],0)

    def test_new_scope_does_not_get_architecture_from_previous_scope(self):
        from aecs.scope import Scope
        a,_=self.setup_case(['Refactor a reporting module'])
        scope=a._meta('scope_hash')
        agent=OfflineGateway(a,{('T0','analyst-architect'):{'project_architecture':'Obsolete decision'}})
        c=Controller(a,agent,{'iterations':20,'model_calls':20})
        a.start('T0'); c._reserve()
        a.db.execute("INSERT INTO agent_invocations VALUES ('first','T0','STARTED',0)")
        context={'task':dict(a._task('T0')),'criteria':[{'id':'C0','kind':'test','description':'check exact output'}]}
        agent(context)
        a.db.execute("UPDATE agent_invocations SET state='SETTLED' WHERE id='first'")
        scope_obj=Scope(a); p=scope_obj.propose('R','New layout contract','updated requirement'); scope_obj.apply(p,'user approved')
        self.assertNotEqual(a._meta('scope_hash'),scope)
        a.db.execute("INSERT INTO agent_invocations VALUES ('second','T0','STARTED',1)")
        agent(context)
        packet=json.loads(agent.calls[-1][2].split('\nDATA:\n',1)[1])
        self.assertNotIn('project_architecture',packet)
        self.assertIn('New layout contract',packet['project_requirements'])

    def test_deep_review_with_unresolved_issue_cannot_pass(self):
        a,_=self.setup_case(['Change authentication permissions'])
        agent=OfflineGateway(a,{('T0','security'):{'needs_changes':True}})
        out=self.run_agent(a,agent,calls=6)
        self.assertEqual(out['result'],'BLOCKED')
        self.assertEqual(a._task('T0')['status'],'FAILED')
        self.assertEqual(a.db.execute('SELECT count(*) FROM evidence').fetchone()[0],0)

    def test_single_retry_budget_allows_fix_review_and_acceptance(self):
        a,root=self.setup_case(['Refactor a reporting module'],initial='wrong',retry_budget=1)
        finding='Observed wrong output in result: expected correct'
        approach='Replace the invalid output, then reproduce the original failing scenario'
        criteria_before=a.db.execute('SELECT spec FROM criteria WHERE id=\'C0\'').fetchone()[0]

        def develop(agent):
            if [role for _,role,_ in agent.calls].count('developer')==2:
                (root/'result').write_text('correct')
            return {}

        def review(_):
            return {'summary':finding,'needs_changes':(root/'result').read_text()!='correct'}

        agent=OfflineGateway(a,{('T0','developer'):develop,('T0','critic-qa-security'):review,
                                ('T0','critic'):review,('T0','retry'):{'summary':approach}})
        self.assertEqual(self.run_agent(a,agent,calls=10)['result'],'PASS')
        self.assertEqual([role for _,role,_ in agent.calls],
                         ['analyst-architect','developer','critic-qa-security','retry',
                          'analyst','architect','developer','critic','qa','security'])
        self.assertEqual(a._task('T0')['attempts'],1)
        self.assertEqual(a.db.execute('SELECT spec FROM criteria WHERE id=\'C0\'').fetchone()[0],criteria_before)
        self.assertEqual([tuple(r) for r in a.db.execute('SELECT criterion_id,passed,code FROM evidence')],[('C0',1,0)])
        events=[r[0] for r in a.db.execute("SELECT type FROM events WHERE type IN ('agent_call','verification') ORDER BY seq")]
        self.assertEqual(events,['agent_call']*10+['verification'])

        for _,role,prompt in agent.calls[3:]:
            if role not in ('retry','developer','critic'):
                continue
            packet=json.loads(prompt.split('\nDATA:\n',1)[1])
            details=packet['failure_and_retry']
            self.assertEqual(details.get('review_findings'),{'role':'critic-qa-security','summary':finding})
            if role!='retry':
                self.assertEqual(details['approach'],approach)

    def test_persistent_review_issue_exhausts_retries_without_an_extra_call(self):
        a,_=self.setup_case(['Refactor a reporting module'],retry_budget=1)
        issue={'summary':'An unresolved implementation defect remains','needs_changes':True}
        agent=OfflineGateway(a,{('T0','critic-qa-security'):issue,('T0','critic'):issue})
        out=self.run_agent(a,agent)
        self.assertEqual(out['result'],'BLOCKED')
        self.assertEqual(a._task('T0')['reason'],'retry budget exhausted')
        self.assertEqual([role for _,role,_ in agent.calls],
                         ['analyst-architect','developer','critic-qa-security','retry',
                          'analyst','architect','developer','critic'])
        self.assertEqual(a._task('T0')['attempts'],1)
        self.assertEqual(a.db.execute('SELECT count(*) FROM attempts').fetchone()[0],1)
        self.assertEqual(a.db.execute('SELECT count(*) FROM evidence').fetchone()[0],0)
