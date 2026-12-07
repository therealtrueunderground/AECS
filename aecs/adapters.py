"""Adapter protocol for one external agent process per iteration."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from .core import AECSError

class CommandAgent:
    """Trusted argv receives one JSON document on stdin, emits one JSON object on stdout."""
    def __init__(self, argv, cwd, timeout=120):
        if not argv or not all(isinstance(x,str) for x in argv) or timeout<=0: raise AECSError('invalid agent command')
        self.argv=list(argv); self.cwd=cwd; self.timeout=timeout
    def __call__(self, context):
        from .capture import run
        code,timed_out,output=run(self.argv,self.cwd,self.timeout,
                                  input_data=json.dumps(context,ensure_ascii=False).encode('utf-8'),
                                  redact_output=False)
        if timed_out: raise AECSError('agent adapter timeout')
        if code!=0: raise AECSError('agent adapter exited '+str(code))
        try: response=json.loads(output['stdout'])
        except ValueError as exc: raise AECSError('agent response is not JSON') from exc
        if not isinstance(response,dict): raise AECSError('agent response must be object')
        return response

class IsolatedCommandAgent(CommandAgent):
    """Linux bubblewrap adapter, fail closed; only /workspace is writable.

    No network, inherited secrets or host home. This isn't a hostile-code security
    boundary: /usr and the supplied workspace must be trusted and the OS kernel
    is shared. protected paths are read-only bind mounts inside /workspace.
    """
    def __init__(self, argv, cwd, timeout=120, protected=(), cpu_seconds=None, memory_bytes=None):
        bwrap=shutil.which('bwrap')
        if not bwrap: raise AECSError('bubblewrap is unavailable; isolation cannot be enabled')
        root=Path(cwd).resolve(strict=True)
        if not root.is_dir(): raise AECSError('workspace is not a directory')
        if not argv or not all(isinstance(x,str) for x in argv): raise AECSError('invalid agent command')
        command=[bwrap,'--unshare-all','--die-with-parent','--new-session',
                 '--ro-bind','/usr','/usr','--symlink','usr/bin','/bin',
                 '--symlink','usr/lib','/lib','--symlink','usr/lib','/lib64',
                 '--proc','/proc','--dev','/dev','--tmpfs','/tmp',
                 '--bind',str(root),'/workspace']
        for path in protected:
            relative=Path(path)
            if relative.is_absolute() or '..' in relative.parts: raise AECSError('protected path must be relative')
            source=(root/relative).resolve(strict=True)
            if not source.is_relative_to(root): raise AECSError('protected path escapes workspace')
            command.extend(['--ro-bind',str(source),'/workspace/'+relative.as_posix()])
        for value in (cpu_seconds,memory_bytes):
            if value is not None and (isinstance(value,bool) or not isinstance(value,int) or value<=0): raise AECSError('resource limits must be positive integers')
        if cpu_seconds is not None or memory_bytes is not None:
            if not Path('/usr/bin/prlimit').is_file(): raise AECSError('prlimit unavailable; resource limits cannot be enforced')
            resource_args=['/usr/bin/prlimit']
            if cpu_seconds is not None: resource_args.append('--cpu='+str(cpu_seconds)+':'+str(cpu_seconds))
            if memory_bytes is not None: resource_args.append('--as='+str(memory_bytes)+':'+str(memory_bytes))
            argv=[*resource_args,'--',*argv]
        command.extend(['--chdir','/workspace','--clearenv','--setenv','PATH','/usr/bin','--setenv','HOME','/tmp','--',*argv])
        super().__init__(command,str(root),timeout)
