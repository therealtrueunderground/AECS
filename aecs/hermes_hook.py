"""Optional Hermes pre_verify hook; bounded nudge, not a hard stop."""
import json
import os
from .core import AECS

def check(**kwargs):
    path = os.environ.get('AECS_DB')
    if not path:
        return None
    try:
        db=AECS(path)
        try: result=db.gate()
        finally: db.close()
        if result['result']=='PASS': return None
        return {'action':'continue','message':'AECS gate is not PASS. Review remaining work and limits: '+json.dumps(result,ensure_ascii=False)}
    except Exception as exc:
        return {'action':'continue','message':'AECS gate could not run: '+type(exc).__name__+'. Do not claim verified completion.'}

def register(ctx):
    ctx.register_hook('pre_verify',check)
