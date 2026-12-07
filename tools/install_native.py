#!/usr/bin/env python3
"""Copy a self-contained, disabled AECS plugin into the chosen Hermes home."""
import argparse
import hashlib
import os
import shutil
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home',type=Path,required=True,help='Hermes profile directory, e.g. ~/.hermes')
    args=parser.parse_args()
    destination=args.home.expanduser().resolve()/'plugins'/'aecs-native'
    if destination.exists() or destination.is_symlink(): parser.exit(2,'AECS Native already present; will not overwrite it.\n')
    destination.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.aecs-stage-',dir=destination.parent) as tmp:
        stage=Path(tmp)/'payload'; stage.mkdir(mode=0o700); (stage/'aecs').mkdir()
        expected={**{p.name:p for p in (ROOT/'plugins'/'aecs-native').iterdir() if p.suffix in ('.py','.yaml')},
                  **{f'aecs/{p.name}':p for p in (ROOT/'aecs').glob('*.py')}}
        for name,src in expected.items():
            out=stage/name; shutil.copyfile(src,out)
            assert hashlib.sha256(src.read_bytes()).digest()==hashlib.sha256(out.read_bytes()).digest()
        # Reserve the destination before publication. os.rename replaces only
        # this empty directory; it never replaces a nonempty live plugin.
        destination.mkdir(mode=0o700)
        os.rename(stage,destination)
    print(f'Installed {len(expected)} files in {destination}. Enable explicitly with hermes plugins enable aecs-native --no-allow-tool-override.')


if __name__=='__main__': main()
