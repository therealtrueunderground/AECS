"""Bounded output capture and best-effort redaction; not a confidentiality boundary."""
import os
import re
import selectors
import signal
import subprocess
import time

LIMIT=65536

def contains_known_secret(text):
    return any(value in text for key,value in os.environ.items() if re.search(r'(SECRET|TOKEN|PASSWORD|API_KEY|PRIVATE_KEY|CREDENTIAL)',key,re.I) and len(value)>=4)

def redact(text):
    values=[value for key,value in os.environ.items() if re.search(r'(SECRET|TOKEN|PASSWORD|API_KEY|PRIVATE_KEY|CREDENTIAL)',key,re.I) and len(value)>=4]
    for value in sorted(values,key=len,reverse=True): text=text.replace(value,'[REDACTED]')
    text=re.sub(r'(?i)(bearer\s+)[A-Za-z0-9._~+/-]+=*',r'\1[REDACTED]',text)
    text=re.sub(r'(?i)(password|api[_-]?key|token|secret)(\s*[:=]\s*)[^\s,;]+',r'\1\2[REDACTED]',text)
    text=re.sub(r'\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b','[REDACTED_EMAIL]',text)
    return text

def run(argv,cwd,timeout,input_data=None,redact_output=True):
    process=subprocess.Popen(argv,cwd=cwd,stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
    selector=selectors.DefaultSelector(); output={'stdout':bytearray(),'stderr':bytearray()}; overflow=set(); deadline=time.monotonic()+timeout; timed_out=False
    for name,stream in [('stdout',process.stdout),('stderr',process.stderr)]: selector.register(stream,selectors.EVENT_READ,name)
    pending=memoryview(input_data) if input_data is not None else None
    if pending is not None:
        os.set_blocking(process.stdin.fileno(),False)
        if pending: selector.register(process.stdin,selectors.EVENT_WRITE,'stdin')
        else: process.stdin.close()
    try:
        while selector.get_map():
            remaining=deadline-time.monotonic()
            if remaining<=0: timed_out=True; break
            for key,_ in selector.select(remaining):
                if key.data=='stdin':
                    try: count=os.write(key.fd,pending[:8192]); pending=pending[count:]
                    except BrokenPipeError: pending=pending[:0]
                    if not pending: selector.unregister(key.fileobj); key.fileobj.close()
                    continue
                chunk=os.read(key.fd,8192)
                if not chunk: selector.unregister(key.fileobj); key.fileobj.close(); continue
                data=output[key.data]
                if len(data)+len(chunk)>LIMIT: overflow.add(key.data)
                elif key.data not in overflow: data.extend(chunk)
        if not timed_out:
            remaining=deadline-time.monotonic()
            try: process.wait(timeout=max(0,remaining))
            except subprocess.TimeoutExpired: timed_out=True
    finally:
        if timed_out:
            try: os.killpg(process.pid,signal.SIGKILL)
            except ProcessLookupError: pass
        for key in list(selector.get_map().values()): selector.unregister(key.fileobj); key.fileobj.close()
        selector.close(); process.wait()
    result={key:('[output omitted: exceeds limit]' if key in overflow else (redact(bytes(value).decode('utf-8','replace')) if redact_output else bytes(value).decode('utf-8','replace'))) for key,value in output.items()}
    return process.returncode, timed_out, result
