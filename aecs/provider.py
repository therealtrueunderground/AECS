"""Optional OpenAI Responses API adapter; live availability is not implied."""
import json
import os
import socket
import urllib.error
import urllib.request
from .core import AECSError

def classify_error(status, body):
    err=body.get('error') or {}; code=err.get('code') or err.get('type') or ''
    if status in (401,403): return 'AUTH'
    if code=='insufficient_quota': return 'QUOTA'
    if status==429: return 'RATE_LIMIT'
    if code=='context_length_exceeded': return 'CONTEXT_LIMIT'
    if status>=500: return 'UNAVAILABLE'
    return 'PROVIDER_ERROR'

class ProviderError(AECSError):
    def __init__(self, kind): self.kind=kind; super().__init__(kind)

class OpenAIResponses:
    """Text-only adapter. It cannot write files; wrap a tool-using agent for real work."""
    def __init__(self, model, timeout=60, max_output_tokens=512):
        if not model or timeout<=0 or max_output_tokens<=0: raise AECSError('invalid provider configuration')
        self.model=model; self.timeout=timeout; self.max_output_tokens=max_output_tokens
    def __call__(self,context):
        key=os.environ.get('OPENAI_API_KEY')
        if not key: raise ProviderError('AUTH')
        payload={'model':self.model,'input':json.dumps(context,ensure_ascii=False),'max_output_tokens':self.max_output_tokens,'store':False}
        request=urllib.request.Request('https://api.openai.com/v1/responses',data=json.dumps(payload).encode(),headers={'Content-Type':'application/json','Authorization':'Bearer '+key},method='POST')
        try:
            with urllib.request.urlopen(request,timeout=self.timeout) as response: result=json.load(response)
        except urllib.error.HTTPError as e:
            try: body=json.loads(e.read(65536))
            except (ValueError,UnicodeDecodeError): body={}
            raise ProviderError(classify_error(e.code,body)) from None
        except (TimeoutError,socket.timeout): raise ProviderError('PROVIDER_TIMEOUT') from None
        except urllib.error.URLError: raise ProviderError('UNAVAILABLE') from None
        if result.get('status')=='incomplete': raise ProviderError('GENERATION_LIMIT' if (result.get('incomplete_details') or {}).get('reason')=='max_output_tokens' else 'INCOMPLETE')
        text=''.join(content.get('text','') for item in result.get('output',[]) if item.get('type')=='message' for content in item.get('content',[]) if content.get('type')=='output_text')
        if not text: raise ProviderError('INCOMPLETE')
        usage=result.get('usage') or {}; return {'message':text,'implemented':False,'usage':{'tokens':usage.get('total_tokens')}}
