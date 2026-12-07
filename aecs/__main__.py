import argparse
import json
import os
from pathlib import Path
import sys
from .core import AECS, AECSError

def main():
    p=argparse.ArgumentParser(prog='aecs', description='Cooperative local execution tracker; all output is JSON.')
    p.add_argument('--db',default=os.environ.get('AECS_DB'),help='SQLite path outside project')
    sub=p.add_subparsers(dest='cmd',required=True)
    init=sub.add_parser('init'); init.add_argument('--root',required=True); init.add_argument('--plan',required=True)
    init.add_argument('--retry-budget',type=int,default=3,help='maximum corrective attempts per task after the initial attempt (default: 3)')
    for name in ('status','requirements','tasks','next','gate','resume','report'): sub.add_parser(name)
    start=sub.add_parser('start'); start.add_argument('task')
    trans=sub.add_parser('transition'); trans.add_argument('task'); trans.add_argument('status'); trans.add_argument('--reason',default=''); trans.add_argument('--next-action',default='')
    v=sub.add_parser('verify'); v.add_argument('criterion'); v.add_argument('--timeout',type=int,default=60)
    e=sub.add_parser('evidence'); e.add_argument('criterion'); e.add_argument('--reviewer',required=True); e.add_argument('--note',required=True)
    c=sub.add_parser('checkpoint'); c.add_argument('--note',required=True); c.add_argument('--next-action',required=True)
    r=sub.add_parser('retry'); r.add_argument('task'); r.add_argument('--approach',required=True); r.add_argument('--analysis',required=True)
    run=sub.add_parser('run'); run.add_argument('--iterations',type=int,required=True); run.add_argument('--calls',type=int,required=True); run.add_argument('--wall-seconds',type=int); run.add_argument('--adapter-timeout',type=int,default=120); run.add_argument('--single-hermes',action='store_true',help='sequential roles through installed Hermes gateway'); run.add_argument('--isolated',action='store_true'); run.add_argument('--protect',action='append',default=[]); run.add_argument('--cpu-seconds',type=int); run.add_argument('--memory-bytes',type=int); run.add_argument('command',nargs=argparse.REMAINDER)
    run.add_argument('--depth',choices=('auto','fast','standard','deep'),default='auto',help='Minimum Hermes review depth; high risk always uses deep')
    approve=sub.add_parser('scope-approve'); approve.add_argument('proposal')
    revise=sub.add_parser('scope-revise-criteria'); revise.add_argument('proposal'); revise.add_argument('--updates',required=True,help='JSON file containing criterion updates')
    propose=sub.add_parser('scope-propose'); propose.add_argument('requirement'); propose.add_argument('--text',required=True); propose.add_argument('--reason',required=True)
    sub.add_parser('scope-history')
    args=p.parse_args(); db=None
    try:
        if not args.db: raise AECSError('--db or AECS_DB is required')
        if args.cmd=='init':
            plan=json.loads(Path(args.plan).read_text(encoding='utf-8'))
            db=AECS.init(args.db,args.root,plan['request'],plan['requirements'],plan['tasks'],args.retry_budget); out={'initialized':True,'database':db.path}
        else:
            db=AECS(args.db)
            if args.cmd=='status': out=db.status()
            elif args.cmd=='requirements': out=db.requirements()
            elif args.cmd=='tasks': out=db.list_tasks()
            elif args.cmd=='next': out=db.next()
            elif args.cmd=='gate': out=db.gate()
            elif args.cmd=='resume': out=db.resume()
            elif args.cmd=='report': out={'status':db.status(),'requirements':db.requirements(),'tasks':db.list_tasks(),'gate':db.gate()}
            elif args.cmd=='start': db.start(args.task); out={'started':args.task}
            elif args.cmd=='transition': db.transition(args.task,args.status,args.reason,args.next_action); out={'task':args.task,'status':args.status}
            elif args.cmd=='verify': out=db.verify(args.criterion,args.timeout)
            elif args.cmd=='evidence': out=db.attest(args.criterion,args.reviewer,args.note)
            elif args.cmd=='checkpoint': db.checkpoint(args.note,args.next_action); out={'saved':True}
            elif args.cmd=='retry': out=db.retry(args.task,args.approach,args.analysis)
            elif args.cmd in ('scope-propose','scope-history','scope-approve','scope-revise-criteria'):
                from .scope import Scope, confirm_on_terminal, confirm_criteria_on_terminal
                scope=Scope(db)
                if args.cmd=='scope-propose': out={'proposal':scope.propose(args.requirement,args.text,args.reason)}
                elif args.cmd=='scope-history': out=scope.history()
                elif args.cmd=='scope-revise-criteria':
                    updates=json.loads(Path(args.updates).read_text(encoding='utf-8'))
                    with open('/dev/tty','r',encoding='utf-8') as tty_in, open('/dev/tty','w',encoding='utf-8') as tty_out: confirm_criteria_on_terminal(scope,args.proposal,updates,tty_in,tty_out)
                    out={'criteria_revised':args.proposal}
                else:
                    with open('/dev/tty','r',encoding='utf-8') as tty_in, open('/dev/tty','w',encoding='utf-8') as tty_out: confirm_on_terminal(scope,args.proposal,tty_in,tty_out)
                    out={'approved':args.proposal}
            elif args.cmd=='run':
                from .controller import Controller
                from .adapters import CommandAgent, IsolatedCommandAgent
                cmd=args.command[1:] if args.command and args.command[0]=='--' else args.command
                limits={'iterations':args.iterations,'model_calls':args.calls}
                if args.wall_seconds is not None: limits['wall_seconds']=args.wall_seconds
                if (args.protect or args.cpu_seconds is not None or args.memory_bytes is not None) and not args.isolated: raise AECSError('--protect and resource limits require --isolated')
                if args.single_hermes or (not cmd and not args.isolated):
                    if cmd or args.isolated or args.protect or args.cpu_seconds is not None or args.memory_bytes is not None: raise AECSError('--single-hermes cannot be combined with a command or isolation options; gateway work is not isolated')
                    from .hermes_single import GatewaySingleAgent
                    agent=GatewaySingleAgent(db,timeout=args.adapter_timeout,depth=args.depth)
                else:
                    if args.depth!='auto': raise AECSError('--depth is only for the Hermes adapter')
                    agent=IsolatedCommandAgent(cmd,db._meta('root'),args.adapter_timeout,args.protect,args.cpu_seconds,args.memory_bytes) if args.isolated else CommandAgent(cmd,db._meta('root'),args.adapter_timeout)
                out=Controller(db,agent,limits).run()
        print(json.dumps(out,ensure_ascii=False,sort_keys=True))
        return 1 if args.cmd in ('gate','run') and out['result']!='PASS' else 0
    except (AECSError,sqlite3.Error,ValueError,KeyError,OSError) as e:
        if args.cmd=='gate':
            print(json.dumps({'result':'INVALID','problems':[{'reason':str(e)}]},ensure_ascii=False)); return 1
        print(json.dumps({'error':str(e)},ensure_ascii=False),file=sys.stderr); return 2
    finally:
        if db: db.close()

import sqlite3
if __name__=='__main__': sys.exit(main())
