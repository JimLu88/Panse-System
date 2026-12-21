"""Synology ERP shadow finance retention. Runs outside the ERP API, as the ERP owner."""
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

ROOT = Path('/volume1/docker/panse/backups/unified-finance')
ID = re.compile(r'20\d\d-\d\d-\d\d__\d{6}_[0-9a-f]{12}')
KEEP = 3


def require(ok):
    if not ok:
        raise ValueError("backup retention precondition failed")


def read(path):
    require(path.is_file() and not path.is_symlink())
    return json.loads(path.read_text(encoding='utf8'))


@contextmanager
def locked(base):
    import fcntl
    require(base.is_dir() and base.resolve() == base)
    with ExitStack() as stack:
        for name in ('daily.lock', 'backup.lock'):
            path = base / name
            require(path.is_file() and not path.is_symlink())
            f = stack.enter_context(path.open('rb'))
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def tree(path):
    require(path.is_dir() and path.resolve() == path)
    device = path.parent.stat().st_dev
    require(device == path.stat().st_dev)
    result = {}
    for p in path.rglob('*'):
        s = p.lstat()
        require(s.st_dev == device and (stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode)))
        if stat.S_ISREG(s.st_mode):
            result[p.relative_to(path).as_posix()] = s.st_size
    return result


def validated(path):
    require(path.resolve() == path and path.is_dir())
    info = read(path / 'manifest.json')
    if not info.get('scheduled_day'):
        return None  # manual backup
    digest = info.pop('sha256')
    encoded = json.dumps(info, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                         allow_nan=False).encode()
    require(hashlib.sha256(encoded).hexdigest() == digest)
    require(info['schema'] == 'panse.unified-finance.backup.v1' and info['source_root'] == '/state')
    require(info['backup_id'] == path.name and info['scheduled_day'] == path.name[:10])
    require({p.name for p in path.iterdir()} == {'manifest.json', 'state'})
    files = info['files']
    require({'shadow.sqlite', 'triggers.sqlite', 'activation.json'} <= set(files))
    require(all(re.fullmatch('[a-f0-9]{64}', entry['sha256']) for entry in files.values()))
    require(tree(path / 'state') == {k: v['bytes'] for k, v in files.items()})
    return digest


def plan(base, now, initial_proof=None):
    status = read(base / 'daily-status.json')
    require(status['state'] != 'running')
    daily = {}
    for d in sorted(base.iterdir()):
        if ID.fullmatch(d.name):
            sig = validated(d)
            if sig:
                daily[d.name] = sig
    require(len({name[:10] for name in daily}) == len(daily))
    keep = dict(list(daily.items())[-KEEP:])
    obsolete = []
    # The backup writer calls verify_backup (full hashes + DB checks) before rename.
    # A failed day's status can never authorize discarding a successful snapshot.
    if len(daily) > KEEP:
        if initial_proof is not None:
            require(keep == initial_proof)
        else:
            newest = max(keep)
            require(status.get('state') == 'completed' and status.get('backup_id') == newest
                    and status.get('day') == newest[:10])
        obsolete.extend(n for n in daily if n not in keep)
    for d in sorted(base.glob('.pending-*')):
        ident = d.name[9:]
        if not ID.fullmatch(ident) or d.resolve() != d or not d.is_dir():
            continue
        if now - d.stat().st_mtime < 6 * 3600 or (d / 'manifest.json').exists():
            continue
        entries = {p.name for p in d.iterdir()}
        if entries == {'state', 'failure.json'}:
            failure = read(d / 'failure.json')
            if failure.get('state') != 'incomplete' or failure.get('backup_id') != ident:
                continue
        elif (entries != {'state'} or not (d/'state/shadow.sqlite-journal').is_file()
              or ident[:10] not in {name[:10] for name in daily}):
            continue
        tree(d)
        obsolete.append(d.name)
    return keep, obsolete


def rotate(base, apply=False, initial_proof=None):
    with locked(base):
        keep, old = plan(base, time.time(), initial_proof)
        print(json.dumps({'kept': list(keep), 'obsolete': old, 'apply': apply}), flush=True)
        if not apply:
            return
        require(shutil.rmtree.avoids_symlink_attacks)
        for name in old:
            path = base / name
            require(path.parent == base and path.resolve() == path and name not in keep)
            if name.startswith('.pending-'):
                require(not (path / 'manifest.json').exists())
            else:
                require(ID.fullmatch(name) and len(keep) == KEEP and validated(path))
            retired = base / ('.retired-' + name)
            require(not retired.exists() and not retired.is_symlink())
            path.rename(retired)
            shutil.rmtree(retired)
            print(json.dumps({'removed': name, 'available_bytes': shutil.disk_usage(base).free}), flush=True)
        require(all(validated(base / k) == v for k, v in keep.items()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        rotate(ROOT, apply=args.apply)
    except BlockingIOError:
        print('ERP backup active. No concurrent cleanup.')
