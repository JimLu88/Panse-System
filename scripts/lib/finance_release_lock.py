"""Hold existing finance writer locks on the NAS host throughout API replacement.

Uses the mounted files' native flock, independent of the API container lifetime.
Never edits task state, lock bytes, the shadow database or activation settings.
stdin EOF releases the locks, including on loss of the controlling SSH session.
"""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path, PurePosixPath
import subprocess
import sys


def mounted_root(container_root, mounts):
    root = PurePosixPath(container_root)
    if not root.is_absolute():
        raise ValueError('finance_state_path_not_absolute')
    candidates = []
    for mount in mounts:
        if mount.get('Type') not in ('bind', 'volume'):
            continue
        destination = PurePosixPath(mount['Destination'])
        try:
            relative = root.relative_to(destination)
        except ValueError:
            continue
        source = Path(mount['Source']).resolve()
        host = (source / str(relative)).resolve()
        host.relative_to(source)  # Reject a symlink outside the storage mount.
        candidates.append((len(destination.parts), host))
    if not candidates:
        raise ValueError('finance_state_not_persistently_mounted')
    return max(candidates, key=lambda value: value[0])[1]


def production_root():
    docker = '/usr/local/bin/docker'
    container = 'panse-system-api-1'
    root = subprocess.check_output([docker, 'exec', container, 'python', '-c',
        'from app.services.unified_finance_database import state_directory; print(state_directory())'],
        text=True, timeout=20).strip()
    mounts = json.loads(subprocess.check_output([docker, 'inspect', '--format',
        '{{json .Mounts}}', container], text=True, timeout=20))
    return mounted_root(root, mounts)


def hold(root, probe=False):
    import fcntl
    with ExitStack() as stack:
        for name in ('bootstrap.lock', 'pipeline.lock'):
            handle = stack.enter_context((root / name).open('rb'))
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print('PANSE_FINANCE_BUSY:' + name, flush=True)
                return 23
        print('PANSE_FINANCE_LOCK_HELD', flush=True)
        if not probe:
            for line in sys.stdin:
                if line.strip() == 'PING':
                    print('PANSE_FINANCE_LOCK_HELD', flush=True)
                else:
                    break
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--probe', action='store_true')
    parser.add_argument('--root', help='Explicit disposable lock directory for isolated tests')
    args = parser.parse_args()
    try:
        return hold(Path(args.root).resolve() if args.root else production_root(), args.probe)
    except Exception as exc:
        # Do not dump container configuration or environment in deployment logs.
        print('PANSE_FINANCE_GUARD_UNAVAILABLE:' + type(exc).__name__, flush=True)
        return 24


if __name__ == '__main__':
    sys.exit(main())
