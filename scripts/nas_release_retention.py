"""Bound the automatically created Panse NAS rollback tags. No global prune."""
import argparse
import json
import re
import subprocess
import shutil
import time
from pathlib import Path

HOME = Path('/volume1/docker/panse')
DOCKER = '/usr/local/bin/docker'
LIVE = {'panse-system-api': 'latest', 'panse-system-web': 'lan'}
LOCK = HOME / '.panse-release-lock' / 'owner'


def docker(*args):
    return subprocess.check_output([DOCKER, *args], text=True).strip()


def inventory():
    result = {}
    for row in docker('image', 'ls', '--no-trunc', '--format',
                      '{{.Repository}}:{{.Tag}} {{.ID}}').splitlines():
        name, image = row.split()
        if name.partition(':')[0] in LIVE:
            result[name] = image
    return result


def verify_lock(owner):
    if not re.fullmatch('[A-Za-z0-9_-]+', owner) or LOCK.is_symlink() or LOCK.resolve() != LOCK or LOCK.read_text().strip().split('|', 1)[0] != owner:
        raise RuntimeError('release lock not owned')


def live_images():
    values = docker('inspect', '--format', '{{.Name}} {{.Image}} {{.State.Running}}',
                    *docker('ps', '-aq').split())
    containers = {}
    used = set()
    for row in values.splitlines():
        name, image, running = row.split()
        used.add(image)
        if running == 'true':
            containers[name.lstrip('/')] = image
    for repo, tag in LIVE.items():
        if docker('image', 'inspect', '--format', '{{.Id}}', repo + ':' + tag) != containers[repo + '-1']:
            raise RuntimeError('live image mismatch')
    return used


def plan(refs, used):
    keep, stale = {}, []
    for repo, tag in LIVE.items():
        current = refs[repo + ':' + tag]
        if current not in used:
            raise RuntimeError('live container mismatch')
        history = sorted((n for n in refs if re.fullmatch(
            repo + r':rollback-[0-9]{8}-[0-9]{6}', n)), reverse=True)
        last = next((n for n in history if refs[n] != current), None)
        if last is None:
            continue
        keep[repo] = last
        stale.extend(n for n in history if n != last and refs[n] not in used)
    if len(keep) != 2:
        return {}, []
    return keep, sorted(stale)


def check_tags(names, refs):
    found = docker('image', 'inspect', '--format', '{{.Id}}', *names).splitlines()
    if found != [refs[n] for n in names]:
        raise RuntimeError('tag mapping changed')


def revision(name):
    raw = docker('image', 'inspect', '--format', '{{json .Config}}', name)
    config = json.loads(raw)
    if name.startswith('panse-system-web:'):
        return (config.get('Labels') or {}).get('org.opencontainers.image.revision')
    return next((s[11:] for s in config.get('Env', []) if s.startswith('GIT_COMMIT=')), None)


def paired(tags):
    commits = [revision(n) for n in tags]
    return len(commits) == 2 and bool(re.fullmatch('[a-f0-9]{40}', commits[0] or '')) and commits[0] == commits[1]


def clean(owner, execute):
    verify_lock(owner)
    refs = inventory()
    keep, stale = plan(refs, live_images())
    print(json.dumps({'keep': keep, 'obsolete': len(stale)}), flush=True)
    if not stale or not execute:
        return
    if not paired(list(keep.values())) or not paired([r + ':' + tag for r, tag in LIVE.items()]):
        raise RuntimeError('unmatched release; keeping all rollback tags')
    check_tags(list(keep.values()), refs)
    count = 0
    for i in range(0, len(stale), 20):
        verify_lock(owner)
        used = live_images()
        names = [n for n in stale[i:i+20] if refs[n] not in used]
        if not names:
            continue
        check_tags(names, refs)
        verify_lock(owner)
        result = docker('image', 'rm', '--no-prune', *names)
        if any('Untagged: ' + n not in result.splitlines() for n in names):
            raise RuntimeError('inspect removed tags before continuing')
        count += len(names)
        print(json.dumps({'removed': count, 'last': names[-1]}), flush=True)
    verify_lock(owner)
    check_tags(list(keep.values()), refs)
    live_images()
    print(json.dumps({'removed_tags': count, 'preserved': keep}), flush=True)



def clean_failed(root, now, execute):
    """Run under daily.lock and backup.lock. Never remove a completed restore point."""
    if root.resolve() != root:
        raise ValueError('linked backup root')
    retired = []
    for entry in root.glob('.pending-*'):
        if (not re.fullmatch(r'\.pending-[0-9]{4}-[0-9]{2}-[0-9]{2}__[0-9]{6}_[a-f0-9]{12}', entry.name)
                or entry.resolve() != entry or not entry.is_dir()
                or {p.name for p in entry.iterdir()} != {'failure.json', 'state'}):
            continue
        receipt = entry / 'failure.json'
        state = entry / 'state'
        if (receipt.is_symlink() or not receipt.is_file() or state.is_symlink()
                or not state.is_dir() or now - receipt.stat().st_mtime < 86400):
            continue
        data = json.loads(receipt.read_text())
        if (data.get('state') != 'incomplete' or data.get('backup_id') != entry.name[9:]
                or any(p.is_symlink() or p.stat().st_dev != root.stat().st_dev
                       for p in state.rglob('*'))):
            continue
        if execute:
            if not shutil.rmtree.avoids_symlink_attacks:
                raise RuntimeError('safe deletion unavailable')
            if (entry / 'manifest.json').exists() or entry.resolve() != entry:
                raise RuntimeError('entry changed')
            shutil.rmtree(entry)
        retired.append(entry.name)
    return retired


def maintain_failed(owner, execute):
    import fcntl
    root = HOME / 'backups/unified-finance'
    verify_lock(owner)
    if root.resolve() != root or not root.is_dir():
        return
    daily, backup = root / 'daily.lock', root / 'backup.lock'
    if not all(p.resolve() == p and p.is_file() for p in (daily, backup)):
        return
    with daily.open('rb') as d, backup.open('rb') as b:
        try:
            for f in (d, b):
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('backup still active, skipping failed files')
            return
        verify_lock(owner)
        print(json.dumps({'failed_partials': clean_failed(root, time.time(), execute)}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--owner', required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    clean(args.owner, args.apply)
    maintain_failed(args.owner, args.apply)
