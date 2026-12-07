"""Native Hermes extension. A model can draft; only a slash command can start."""
import json
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from contextlib import closing
from pathlib import Path

# Distribution packages include the AECS package; checkout loads can also use
# the same source tree. Never choose a module from the chat working directory.
_here = Path(__file__).resolve().parent
_checkout = str(_here if (_here/'aecs'/'native.py').is_file() else _here.parents[1])
if _checkout not in sys.path:
    sys.path.insert(0,_checkout)

from aecs.capture import redact
from aecs.core import AECSError
from aecs.gateway_worker import MODEL, PROVIDER
from aecs.native import NativeJobs, Owner, qualifies

_PROMPT = """For turns marked eligible by AECS Native: stage a plan with aecs_native_plan. List approved projects/checks with action=projects if needed. Decompose the brief into traceable requirements, dependent tasks and meaningful checks. If no configured check covers a requirement, tell the user instead of weakening acceptance. Estimate the calls/time for all tasks. Present the budget and exact /aecs confirm command; never start or simulate confirmation. For ordinary turns, use the normal chat workflow."""


def _owner(ctx,session_id='',source=None,platform=''):
    from agent.delegation_context import is_delegated_child_context
    from gateway.session_context import bound_session_env
    from gateway.session_policy import active_policy
    from hermes_constants import get_hermes_home
    if is_delegated_child_context() or bound_session_env('HERMES_CRON_SESSION')=='1':
        raise AECSError('AECS is unavailable in automated sessions')
    bound=bound_session_env('HERMES_SESSION_ID')
    if not bound or (session_id and session_id!=bound): raise AECSError('no matching bound Hermes session')
    session_source=bound_session_env('HERMES_SESSION_SOURCE')
    platform=platform or bound_session_env('HERMES_SESSION_PLATFORM') or session_source
    policy=active_policy()
    if session_source in ('tool','cron','kanban','subagent') or getattr(policy,'source',None) in ('tool','cron','kanban','subagent','bot_room'):
        raise AECSError('AECS is unavailable in role and automated sessions')
    # The persisted source is also checked for slash handlers, which can run
    # outside normal model-turn policy scope.
    path=(get_hermes_home()/'state.db').resolve()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        row=db.execute('SELECT source FROM sessions WHERE id=?',(bound,)).fetchone()
    if not row or row[0] not in ('local','desktop','cli','tui','telegram'):
        raise AECSError('AECS needs a persisted human chat; role sessions cannot launch AECS')
    if platform=='telegram' or row[0]=='telegram':
        if platform!='telegram' or row[0]!='telegram': raise AECSError('Telegram session source mismatch')
        actor=str(getattr(source,'user_id',None) or bound_session_env('HERMES_SESSION_ACTOR_ID') or '')
        chat=str(getattr(source,'chat_id',None) or bound_session_env('HERMES_SESSION_CHAT_ID') or '')
        dm=getattr(source,'chat_type',None) or bound_session_env('HERMES_SESSION_CHAT_TYPE')
        allowed=ctx.get_config('telegram_users',[])
        if dm!='dm' or not actor or chat!=actor or not isinstance(allowed,list) or actor not in {str(x) for x in allowed}:
            raise AECSError('AECS requires a private Telegram chat from an allowlisted user')
        return Owner('telegram',bound,actor)
    if platform not in ('local','desktop','cli','tui'):
        raise AECSError('AECS needs a Desktop or CLI session on this gateway')
    return Owner('local',bound,'')


def _jobs(ctx):
    from hermes_constants import get_default_hermes_root,get_hermes_home
    home=get_hermes_home().resolve()
    return NativeJobs(home/'aecs-native',get_default_hermes_root().resolve()/'aecs-native-project-locks',
                      ctx.get_config('projects',{}),hermes_home=home)


def _error(exc):
    return {'error':redact(str(exc))[:400] if isinstance(exc,AECSError) else 'AECS host error: '+type(exc).__name__}


def register(ctx):
    eligible=OrderedDict()
    guard=threading.Lock()

    def classify(session_id='',user_message=None,model='',parent_session_id='',**_):
        from gateway.run import _load_gateway_config
        from gateway.session_policy import active_policy
        from hermes_cli.plugin_session import _turn_authority
        from aecs.gateway_worker import _check_local_routes
        if not session_id: return None
        with guard: eligible.pop(session_id,None)
        if parent_session_id or not qualifies(user_message): return None
        try: owner=_owner(ctx,session_id=session_id)
        except (AECSError,OSError,sqlite3.Error): return None
        policy=active_policy()
        config=policy.config(_turn_authority(),secrets=False) if policy is not None else _load_gateway_config()
        if model!=MODEL or not isinstance(config.get('model'),dict) or config['model'].get('provider')!=PROVIDER:
            return {'action':'block','message':f'AECS planning requires {MODEL} / {PROVIDER}. Select that route and resend the brief.'}
        if policy is None and config.get('channel_overrides'):
            return {'action':'block','message':'AECS could not verify the Telegram planning route with channel overrides; use a profile without overrides.'}
        from hermes_cli.config import load_config_readonly
        if load_config_readonly().get('auxiliary',{}).get('background_review',{}).get('enabled') is not False:
            return {'action':'block','message':'AECS planning requires automatic background review off in this profile (auxiliary.background_review.enabled=false).'}
        try: _check_local_routes(config)
        except RuntimeError:
            return {'action':'block','message':'AECS does not allow fallback or alternative auxiliary providers.'}
        with guard:
            eligible[owner.session]=(time.monotonic(),owner.identity(),user_message)
            while len(eligible)>64: eligible.popitem(last=False)
        return {'context':'AECS Native recognized this human brief as eligible. Stage a plan instead of starting execution. '+_PROMPT}

    def plan(args,session_id=''):
        try:
            owner=_owner(ctx,session_id=session_id)
            jobs=_jobs(ctx)
            if args.get('action')=='projects':
                return json.dumps({'projects':{path:sorted(meta.get('checks',{})) for path,meta in jobs.projects.items()},
                                   'session_project':ctx.session_cwd(),'route':f'{MODEL} / {PROVIDER}'},ensure_ascii=False)
            if args.get('action')!='stage': raise AECSError('invalid plan action')
            with guard: brief=eligible.get(owner.session)
            if not brief or brief[1]!=owner.identity() or time.monotonic()-brief[0]>900:
                raise AECSError('no eligible brief in this turn; resend the specification, optionally prefixed AECS:')
            return json.dumps(jobs.draft(owner,{**args,'request':brief[2]}),ensure_ascii=False)
        except (AECSError,OSError,ValueError,sqlite3.Error,TypeError) as exc: return json.dumps(_error(exc),ensure_ascii=False)

    def hold_writes(tool_name='',session_id='',**_):
        if tool_name in {'aecs_native_plan','read_file','search_files','tool_search','tool_describe','clarify'}:
            return None
        with guard: brief=eligible.get(session_id)
        if brief and time.monotonic()-brief[0]<=900:
            return {'action':'block','message':'AECS planning turn: stage a plan and wait for the user to confirm via /aecs.'}
        return None

    def command(raw_args,*,session_id='',source=None,platform=''):
        try:
            owner=_owner(ctx,session_id=session_id,source=source,platform=platform)
            jobs=_jobs(ctx)
            if raw_args.strip()=='projects':
                value={'projects':{path:sorted(meta.get('checks',{})) for path,meta in jobs.projects.items() if isinstance(meta,dict)}}
            else: value=jobs.command(owner,raw_args)
        except (AECSError,OSError,ValueError,sqlite3.Error,TypeError) as exc: value=_error(exc)
        return json.dumps(value,ensure_ascii=False,indent=2)

    obj=lambda props, required: {'type':'object','properties':props,'required':required,'additionalProperties':False}
    s={'type':'string'}; array=lambda item: {'type':'array','items':item}
    criterion=obj({'id':s,'description':s,'check':s},['id','description','check'])
    task=obj({'id':s,'description':s,'requirements':array(s),'dependencies':array(s),'criteria':array(criterion)},
             ['id','description','requirements','dependencies','criteria'])
    req=obj({'id':s,'text':s},['id','text'])
    schema={'name':'aecs_native_plan','description':'List approved AECS projects or stage (never execute) a qualifying multi-stage plan. The user must confirm with /aecs confirm.',
            'parameters':obj({'action':{'type':'string','enum':['projects','stage']},'project':s,
                              'requirements':array(req),'tasks':array(task),'calls':{'type':'integer','minimum':1,'maximum':100},
                              'wall_seconds':{'type':'integer','minimum':30,'maximum':7200}},['action'])}
    ctx.register_tool('aecs_native_plan','aecs-native',schema,plan)
    ctx.register_command('aecs',command,'Review, confirm, inspect, pause or resume a session-bound AECS run.',args_hint='status | plan | confirm | pause | resume')
    ctx.register_hook('pre_llm_call',classify)
    ctx.register_hook('pre_tool_call',hold_writes)
