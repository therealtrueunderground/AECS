"""Bounded Hermes gateway admission worker; never resubmits an uncertain turn."""
import asyncio
import json
import os
import sqlite3
import sys
import time
import uuid

MODEL='gpt-6.2-sol'
PROVIDER='openai-codex'

def _matches_route(result):
    return result.get('model')==MODEL and result.get('provider')==PROVIDER

def _provider_rejection(receipt):
    result=receipt.get('result')
    if receipt.get('status')!='terminal' or receipt.get('outcome')!='failed' or not isinstance(result,dict) or result.get('failed') is not True:
        return None
    error=result.get('error')
    if result.get('failure_reason')=='rate_limit' or isinstance(error,str) and error.startswith('HTTP 429:'):
        return 'rate_limit'
    if isinstance(error,str) and error.startswith('HTTP 401:'):
        return 'authentication'
    return None

def _rate_limit_before_tools(snapshot, receipt):
    if snapshot.get('running') is not False or snapshot.get('pending') != [] or _provider_rejection(receipt)!='rate_limit':
        return False
    result=receipt['result']
    messages=result.get('messages')
    return (result.get('api_calls')==1 and result.get('_messages_are_turn_suffix') is True
            and isinstance(messages,list) and bool(messages)
            and all(isinstance(m,dict) and m.get('role')=='assistant' and not m.get('tool_calls') for m in messages))

async def execute(client, db, invocation_id, cwd, prompt, timeout, *, pin_route=False):
    deadline=time.monotonic()+timeout
    input_id=uuid.uuid4().hex
    db.execute("INSERT INTO gateway_executions VALUES (?,?,?,?,?,?)",(invocation_id,'',input_id,'','CREATING',''))
    async def before_deadline(method, **kwargs):
        remaining=deadline-time.monotonic()
        if remaining<=0: raise TimeoutError('gateway deadline')
        return await asyncio.wait_for(client.rpc(method,**kwargs),remaining)
    try:
        # In Hermes a repeated explicit title resolves an existing session.
        # Use a unique title so role contexts never inherit each other's turns.
        route={'model':MODEL,'provider':PROVIDER,'follow_profile_config':False,'hidden':True,
               'toolsets':['file','terminal'],'title':'AECS role '+input_id} if pin_route else {}
        snapshot=await before_deadline('session.create',request_id=uuid.uuid4().hex,source='tool',cwd=cwd,**route)
        session=snapshot['stored_session_id']
        if pin_route:
            info=snapshot.get('info')
            if not isinstance(info,dict) or not _matches_route(info):
                db.execute("UPDATE gateway_executions SET session_id=?,state='REFUSED' WHERE invocation_id=?",(session,invocation_id))
                return {'completed':False,'error':'Hermes did not confirm the pinned route before submission'}
        db.execute("UPDATE gateway_executions SET session_id=?,state='SUBMITTING' WHERE invocation_id=?",(session,invocation_id))
        accepted=await before_deadline('prompt.submit',session_id=session,input_id=input_id,text=prompt,finite=True)
        admission=accepted['admission_id']
        db.execute("UPDATE gateway_executions SET admission_id=?,state='STARTED' WHERE invocation_id=?",(admission,invocation_id))
        while True:
            receipt=await before_deadline('prompt.receipt',session_id=session,admission_id=admission,include_result=True)
            if receipt.get('status') in ('terminal','unknown'): break
            await asyncio.sleep(min(.25,max(0,deadline-time.monotonic())))
    except (TimeoutError,asyncio.TimeoutError):
        # Only a known admission can be cancelled. A missing submit receipt is
        # ambiguous and must never be submitted again automatically.
        row=db.execute('SELECT session_id,admission_id FROM gateway_executions WHERE invocation_id=?',(invocation_id,)).fetchone()
        if not row or not row[0] or not row[1]:
            db.execute("UPDATE gateway_executions SET state='UNKNOWN' WHERE invocation_id=?",(invocation_id,))
            return {'completed':False,'error':'gateway outcome unknown'}
        session,admission=row
        try:
            await asyncio.wait_for(client.rpc('prompt.cancel',session_id=session,admission_id=admission),2)
            until=time.monotonic()+2
            while time.monotonic()<until:
                receipt=await asyncio.wait_for(client.rpc('prompt.receipt',session_id=session,admission_id=admission,include_result=True),1)
                if receipt.get('status') in ('terminal','unknown'): break
                await asyncio.sleep(.1)
            else: receipt={'status':'unknown'}
        except Exception: receipt={'status':'unknown'}
    if receipt.get('status')!='terminal':
        db.execute("UPDATE gateway_executions SET state='UNKNOWN' WHERE invocation_id=?",(invocation_id,))
        return {'completed':False,'error':'gateway outcome unknown'}
    outcome=receipt.get('outcome') or ''
    db.execute("UPDATE gateway_executions SET state='TERMINAL',outcome=? WHERE invocation_id=?",(outcome,invocation_id))
    result=receipt.get('result') or {}
    if outcome!='completed' or not isinstance(result,dict) or result.get('failed') or not isinstance(result.get('final_response'),str):
        response={'completed':False,'error':'gateway did not complete successfully','outcome':outcome}
        rejection=_provider_rejection(receipt)
        if rejection: response['provider_rejection']=rejection
        return response
    if pin_route and not _matches_route(result):
        return {'completed':False,'error':'unexpected Hermes route; admission requires reconciliation','outcome':outcome}
    return {'completed':True,'text':result['final_response'],'session_id':session,'admission_id':admission}

def _check_local_routes(config):
    from hermes_cli.fallback_config import get_fallback_chain
    if get_fallback_chain(config): raise RuntimeError('configured fallback routes are not allowed by AECS')
    auxiliary=config.get('auxiliary') or {}
    if not isinstance(auxiliary,dict): raise RuntimeError('invalid auxiliary configuration')
    for options in auxiliary.values():
        if not isinstance(options,dict): continue
        if (options.get('provider') not in (None,'','auto',PROVIDER)
                or options.get('model') not in (None,'','auto',MODEL)
                or any(options.get(k) for k in ('fallback_chain','prefer_fast_model','base_url','api_key','api_mode',
                                                'key_env','extra_body','inherit_from'))):
            raise RuntimeError('configured auxiliary routes are not allowed by AECS')

async def _main(payload):
    from hermes_cli.gateway_client import connect_gateway
    db=sqlite3.connect(payload['db'],timeout=5,isolation_level=None)
    try:
        pin=payload.get('pin_route') is True
        if pin:
            if os.environ.get('HERMES_TUI_GATEWAY_URL','').strip(): raise RuntimeError('AECS requires the local gateway')
            if payload.get('mode')!='receipt':
                from gateway.run import _load_gateway_config
                _check_local_routes(_load_gateway_config())
        async with connect_gateway() as client:
            if payload.get('mode')=='receipt':
                snapshot=await client.rpc('session.resume',session_id=payload['session_id'])
                receipt=await client.rpc('prompt.receipt',session_id=payload['session_id'],admission_id=payload['admission_id'],include_result=True)
                value=receipt.get('result') or {}
                if receipt.get('status')=='terminal' and receipt.get('outcome')=='completed' and isinstance(value,dict) and not value.get('failed') and isinstance(value.get('final_response'),str) and (not pin or _matches_route(value)):
                    return {'completed':True,'text':value['final_response'],'session_id':payload['session_id']}
                return {'completed':False,'status':receipt.get('status'),'outcome':receipt.get('outcome'),
                        'provider_rejection':_provider_rejection(receipt),
                        'before_tools':_rate_limit_before_tools(snapshot,receipt)}
            return await execute(client,db,payload['invocation_id'],payload['cwd'],payload['prompt'],payload['timeout'],pin_route=pin)
    finally: db.close()

def main():
    payload=json.load(sys.stdin)
    try: result=asyncio.run(_main(payload))
    except Exception as exc: result={'completed':False,'error':'gateway worker error: '+type(exc).__name__}
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__': main()
