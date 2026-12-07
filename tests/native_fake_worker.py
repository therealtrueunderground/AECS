"""Offline test adapter; exercises real native worker and programmatic checks."""
import time
from pathlib import Path

from aecs.native_worker import main


class FixtureAgent:
    def __init__(self,a):
        self.root=Path(a._meta('root'))
        self.timeout=10

    def __call__(self,context):
        time.sleep(.25)
        (self.root/'verified').write_text('ok')
        return {'implemented':True}


if __name__=='__main__': main(FixtureAgent)
