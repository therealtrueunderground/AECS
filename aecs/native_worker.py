"""Worker entry point; started only by a confirmed native AECS command."""
import os
import sys

from .hermes_single import GatewaySingleAgent
from .native import run_worker


def main(factory=None):
    _,folder,project_fd,worker_fd=sys.argv
    leases=(int(project_fd),int(worker_fd))
    for fd in leases: os.fstat(fd)
    try: run_worker(folder,factory or GatewaySingleAgent)
    finally:
        for fd in leases: os.close(fd)


if __name__=='__main__': main()
