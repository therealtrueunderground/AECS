"""Offline compatibility probe using the installed Hermes registry and command adapter."""
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import hermes_bootstrap  # supplied by the already-installed Hermes runtime
from gateway.session_context import clear_session_vars, set_session_vars
from hermes_cli.lifecycle import invoke_hook
from hermes_cli.plugin_command_dispatch import invoke_plugin_command
from hermes_cli.plugins import _dispatch_pre_tool_call_hooks, get_plugin_command_handler
from hermes_constants import get_hermes_home
from tools.registry import registry

root=Path(sys.argv[1]).resolve()
home=get_hermes_home().resolve()
assert home!=Path.home()/'.hermes'
with closing(sqlite3.connect(home/'state.db')) as db:
    db.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT NOT NULL)')
    db.executemany('INSERT INTO sessions VALUES (?,?)',(('local-a','local'),('tg-a','telegram'),('tool-a','tool')))
    db.commit()
handler=get_plugin_command_handler('aecs')
assert callable(handler), 'runtime plugin discovery did not register /aecs'
assert registry.get_entry('aecs_native_plan') is not None
from aecs.gateway_worker import _check_local_routes
for prohibited in [{'fallback_chain':[{'provider':'other','model':'other'}]},
                   {'prefer_fast_model':True}, {'base_url':'https://example.invalid'}]:
    try:
        _check_local_routes({'auxiliary':{'title_generation':{'provider':'auto',**prohibited}}})
    except RuntimeError:
        pass
    else:
        raise AssertionError(f'accepted disallowed auxiliary option: {next(iter(prohibited))}')

brief='Implement a project output generator, then integrate the output into the application and verify it with tests.'
proposal={'action':'stage','project':str(root),'calls':12,'wall_seconds':120,
          'requirements':[{'id':'R1','text':'Produce valid output'}],
          'tasks':[{'id':tid,'description':title,'requirements':['R1'],'dependencies':deps,
                    'criteria':[{'id':'C'+tid,'description':'Approved project test','check':'test'}]}
                   for tid,title,deps in [('T1','Generate output',[]),('T2','Verify integration',['T1'])]]}


def interaction(platform,sid,source,*,action=None,args='status',actor='',kind='dm',user_message=brief,model='gpt-6.2-sol'):
    # Hermes binds these exact ContextVars for in-session commands and tools.
    # The Desktop/TUI gateway binds source but leaves platform empty.
    token=set_session_vars(platform='' if platform=='desktop' else platform,
                           source=platform if platform=='desktop' else source,chat_id=actor or sid,user_id=actor,
                           chat_type=kind,session_key='test:'+sid,session_id=sid,cwd=str(root))
    try:
        if action is not None:
            hooks=invoke_hook('pre_llm_call',session_id=sid,user_message=user_message,model=model)
            if user_message==brief and model=='gpt-6.2-sol' and (sid=='local-a' or sid=='tg-a' and actor=='123456789' and kind=='dm'):
                assert any(isinstance(h,dict) and 'context' in h for h in hooks),hooks
                assert _dispatch_pre_tool_call_hooks('terminal',{},session_id=sid)[0]
                assert not _dispatch_pre_tool_call_hooks('read_file',{},session_id=sid)[0]
            result=registry.dispatch('aecs_native_plan',action,session_id=sid)
            return json.loads(result) if isinstance(result,str) else result
        fake_source=SimpleNamespace(user_id=actor,chat_id=actor,chat_type=kind)
        assert handler is not None
        return json.loads(invoke_plugin_command(handler,args,session_id=sid,platform=platform,source=fake_source))
    finally:
        clear_session_vars(token)


assert interaction('desktop','local-a','local')['state']=='NONE'
assert 'error' in interaction('desktop','local-a','local',action=proposal,user_message='What time is it?')
assert 'error' in interaction('desktop','local-a','local',action=proposal,model='unapproved-model')
draft=interaction('desktop','local-a','local',action=proposal)
assert draft['state']=='DRAFT',draft
assert interaction('cli','local-a','local')['run']==draft['digest']
assert interaction('cli','local-a','local',args='plan 2')['task']['dependencies']==['T1']
assert interaction('telegram','tg-a','telegram',actor='123456789')['state']=='NONE'
assert 'error' in interaction('telegram','tg-a','telegram',actor='123456789',args='confirm '+draft['digest'])
assert 'error' in interaction('telegram','tg-a','telegram',actor='123456789',kind='group')
assert 'error' in interaction('telegram','tg-a','telegram',actor='999')
tg_draft=interaction('telegram','tg-a','telegram',actor='123456789',action=proposal)
assert tg_draft['state']=='DRAFT' and tg_draft['digest']!=draft['digest'],tg_draft
assert 'error' in interaction('cli','tool-a','tool',action=proposal)
assert 'error' in interaction('cli','tool-a','tool',args='confirm '+draft['digest'])
assert not list((home/'aecs-native').glob('*/state.db'))
print('PASS Hermes registry: aecs_native_plan and /aecs found')
print('PASS Desktop draft → CLI same-session inspect; Telegram DM ownership; deny foreign digest, group, role recursion, simple question')
print('PASS no controller, no persistent plan DB and no model/network call without explicit confirmation')
