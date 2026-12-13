"""Credential-free backups of the isolated finance state, with safe restore.

This CLI imports no ORM, scheduler or app startup. Archive verification uses
only the pure streaming hash helper; it cannot start financial calculations.
Run ``python -m app.cli.unified_finance_backup --help`` for the four commands.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, closing
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

SCHEMA = 'panse.unified-finance.backup.v1'
CHUNK = 1024 * 1024
ZONE = ZoneInfo('Asia/Shanghai')
DATABASES = ('shadow.sqlite', 'triggers.sqlite')
MANIFESTS = ('bootstrap.manifest.json', 'bootstrap.verified.manifest.json',
             'bootstrap.previous-verified.manifest.json')
RETRY_SECONDS = (300, 900, 3600)


def _canonical(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _load(path):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('duplicate_json_key')
            value[key] = item
        return value
    with Path(path).open(encoding='utf-8') as stream:
        return json.load(stream, object_pairs_hook=unique,
                         parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite_json')))


def _sync_dir(path):
    if os.name != 'nt':
        handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def _write(path, value):
    path = Path(path)
    temporary = path.with_name('.' + path.name + '-' + uuid4().hex + '.tmp')
    with temporary.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    _sync_dir(path.parent)


def _no_links(path):
    """Reject symlinks and Windows junction/reparse ancestors before resolving."""
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError('linked_path_forbidden')
        if part.exists() and getattr(part.lstat(), 'st_file_attributes', 0) & 0x400:
            raise ValueError('linked_path_forbidden')
    return path.resolve()


def _disjoint(left, right):
    if left == right or left in right.parents or right in left.parents:
        raise ValueError('source_and_target_overlap')


def _relative(name):
    if (not isinstance(name, str) or not name or '\\' in name or ':' in name
            or '\x00' in name or name.startswith('/')
            or any(part in ('', '.', '..') for part in name.split('/'))):
        raise ValueError('unsafe_relative_path')
    path = PurePosixPath(name)
    if path.as_posix() != name:
        raise ValueError('noncanonical_relative_path')
    return path


def _inside(root, name):
    path = _no_links(root.joinpath(*_relative(name).parts))
    if root not in path.parents:
        raise ValueError('path_escaped_root')
    return path


def _sha(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for part in iter(lambda: stream.read(CHUNK), b''):
            result.update(part)
    return result.hexdigest()


def _copy(source, destination):
    _no_links(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(source, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(descriptor, 'rb') as reader, destination.open('xb') as writer:
        before = os.fstat(reader.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('nonregular_source_file')
        digest = hashlib.sha256()
        for part in iter(lambda: reader.read(CHUNK), b''):
            digest.update(part)
            writer.write(part)
        writer.flush()
        os.fsync(writer.fileno())
        after = os.fstat(reader.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
            raise ValueError('source_changed_during_backup')
    return {'bytes': after.st_size, 'sha256': digest.hexdigest()}


@contextmanager
def _lock(path):
    """Same OS lock protocol and ordering as the finance runtime, no imports."""
    path = _no_links(path)
    with path.open('a+b') as handle:
        handle.seek(0, os.SEEK_END)
        if not handle.tell():
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _checkpoint_files(root):
    names = set()
    if not (root / MANIFESTS[0]).exists():
        if any((root / name).exists() for name in
               ('bootstrap.checkpoint-intent.json', 'bootstrap.checkpoint-committed.json')):
            raise ValueError('checkpoint_committed_manifest_missing')
        if not (root / 'bootstrap.json').is_file():
            raise ValueError('bootstrap_missing')
    for name in MANIFESTS:
        path = root / name
        if not path.exists():
            continue
        value = _load(_no_links(path))
        if (value.get('schema') != 'unified-finance-checkpoint.v1'
                or value.get('manifest_sha256') != _canonical({k:v for k,v in value.items() if k != 'manifest_sha256'})):
            raise ValueError('checkpoint_manifest_invalid')
        expected = _canonical({'schema':'unified-finance-partitioned-content.v1',
            'has_rolling':value['has_rolling'], 'metadata':value['metadata']['sha256'],
            'rolling':{key:item['sha256'] for key,item in value['rolling'].items()}})
        if value.get('workspace_state_hash') != expected:
            raise ValueError('checkpoint_workspace_hash_mismatch')
        for kind, entry in [('metadata', value['metadata']), *[('rolling', v) for v in value['rolling'].values()]]:
            sha = entry.get('sha256', '')
            if not re.fullmatch('[a-f0-9]{64}', sha) or entry.get('file') != f'{kind}-{sha}.json':
                raise ValueError('checkpoint_reference_invalid')
            relative = 'bootstrap.checkpoints/' + entry['file']
            if _sha(_inside(root, relative)) != sha:
                raise ValueError('checkpoint_reference_hash_mismatch')
            names.add(relative)
        if value.get('legacy_sha256') and _sha(root / 'bootstrap.json') != value['legacy_sha256']:
            raise ValueError('legacy_bootstrap_hash_mismatch')
    return names


def _database_check(path):
    # Only sealed/offline copies enter this function. Do not create WAL/SHM
    # sidecars while verifying an immutable backup file set.
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as connection:
        rows = connection.execute('PRAGMA integrity_check').fetchall()
        if rows != [('ok',)]:
            raise ValueError('sqlite_integrity_failed')
        names = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if path.name == 'shadow.sqlite':
            if not names or any(not name.startswith('unified_finance_') for name in names):
                raise ValueError('refusing_non_shadow_database')
        elif names != {'trigger_queue'}:
            raise ValueError('unexpected_trigger_database')
        return {'integrity':'ok', 'tables':sorted(names)}


def _copy_watchdog(size_bytes, clock=time.monotonic):
    # A multi-GB NAS copy can make steady progress well past two minutes.
    # Allow 8 MiB/s plus startup, bounded to one hour. Busy callbacks and
    # restarts must not extend the deadline or count as forward progress.
    started = last_progress = clock()
    limit = min(3600, 120 + size_bytes / (8 * 1024 * 1024))
    best = 0

    def progress(status, remaining, total):
        nonlocal best, last_progress
        now = clock()
        if now - started > limit:
            raise TimeoutError('sqlite_backup_time_limit')
        if now - last_progress > 120:
            raise TimeoutError('sqlite_backup_stalled')
        if status == sqlite3.SQLITE_OK and total - remaining > best:
            best = total - remaining
            last_progress = now
    return progress


def _online_backup(source, destination):
    # Caller holds a RESERVED write lock on a DIFFERENT connection. Backing up
    # that same write-transaction connection would wait for itself indefinitely.
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as reader, \
            closing(sqlite3.connect(destination)) as writer:
        # SQLite page count includes committed WAL pages, unlike file size.
        size = reader.execute('PRAGMA page_count').fetchone()[0] * reader.execute('PRAGMA page_size').fetchone()[0]
        reader.backup(writer, pages=256, progress=_copy_watchdog(size), sleep=0.01)
        writer.execute('PRAGMA journal_mode=DELETE')
    with destination.open('r+b') as stream:
        os.fsync(stream.fileno())
    return {'bytes':destination.stat().st_size, 'sha256':_sha(destination)}


def create_backup(state_root, backup_root, *, schedule_day=None):
    root, output = _no_links(state_root), _no_links(backup_root)
    _disjoint(root, output)
    if not root.is_dir() or not (root / 'shadow.sqlite').is_file():
        raise ValueError('finance_state_not_initialized')
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = datetime.now(timezone.utc)
    if schedule_day is not None:
        datetime.strptime(schedule_day, '%Y-%m-%d')
    backup_id = (schedule_day or now.astimezone(ZONE).date().isoformat()) + '__' + now.strftime('%H%M%S') + '_' + uuid4().hex[:12]
    pending = output / ('.pending-' + backup_id)
    final = output / backup_id
    files = {}
    with ExitStack() as locks:
        locks.enter_context(_lock(output / 'backup.lock'))
        for name in ('trigger-drain.lock', 'bootstrap.lock', 'pipeline.lock'):
            locks.enter_context(_lock(root / name))
        activation = _load(root / 'activation.json')
        if (activation.get('tenant'), activation.get('mode'), activation.get('legacy_switch')) != ('panse', 'shadow', False):
            raise ValueError('finance_activation_mismatch')
        references = _checkpoint_files(root)
        names = {p.name for p in root.glob('*.json') if not p.name.startswith('trigger-event-')}
        names |= references
        # Rejected-create evidence contains the original intent and exact
        # zero-created readback that permitted a later corrected request.
        # Keep it with the checkpoint, including after a restored installation.
        for directory in ('archives', 'status-history', 'rejected-creates'):
            archive_root = root / directory
            if archive_root.exists():
                _no_links(archive_root)
                for path in archive_root.rglob('*'):
                    _no_links(path)
                    if path.is_file() and not path.name.endswith('.tmp'):
                        names.add(path.relative_to(root).as_posix())
        pending.mkdir(mode=0o700)
        state = pending / 'state'
        state.mkdir()
        try:
            # Immutable archives and checkpoints are copied under bootstrap.lock,
            # BEFORE briefly freezing SQLite writers (ERP notes do not take it).
            for name in sorted(names):
                files[name] = _copy(_inside(root, name), state.joinpath(*_relative(name).parts))
            with ExitStack() as databases:
                available = []
                for name in DATABASES:
                    path = root / name
                    if not path.exists():
                        continue
                    _no_links(path)
                    blocker = databases.enter_context(closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=1)))
                    blocker.execute('BEGIN IMMEDIATE')
                    databases.callback(blocker.rollback)
                    available.append(name)
                captured_at = datetime.now(timezone.utc).isoformat()
                for name in available:
                    files[name] = _online_backup(root / name, state / name)
                # Source commits after this cutoff belong to a later snapshot.
                # Restore always queues a full recalculation to cover the small
                # old-DB-commit -> queue-enqueue gap without guessing completion.
                for path in sorted(root.glob('trigger-event-*.json')):
                    files[path.name] = _copy(path, state / path.name)
            manifest = {'schema':SCHEMA, 'backup_id':backup_id, 'captured_at':captured_at,
                'source_root':str(root), 'source_commit':os.environ.get('GIT_COMMIT', 'unknown'),
                'scheduled_day':schedule_day, 'files':files, 'checkpoint_references':sorted(references),
                'sqlite_method':'online-backup-with-separate-writer-freeze',
                'source_mutations':'OS lock files only; no source SQL writes or deletes',
                'queue_recovery':'always enqueue source_changed on disabled isolated restore'}
            manifest['sha256'] = _canonical(manifest)
            _write(pending / 'manifest.json', manifest)
            verify_backup(pending)
            os.rename(pending, final)
            _sync_dir(output)
        except BaseException:
            # Retain partials for inspection, never prune older successful backups.
            if pending.exists():
                _write(pending / 'failure.json', {'state':'incomplete', 'backup_id':backup_id,
                    'observed_at':datetime.now(timezone.utc).isoformat()})
            raise
    return {'state':'completed', 'backup_id':backup_id, 'path':str(final),
            'manifest_sha256':manifest['sha256'], 'file_count':len(files)}


def verify_backup(backup):
    backup = _no_links(backup)
    manifest = _load(backup / 'manifest.json')
    if (manifest.get('schema') != SCHEMA or manifest.get('sha256') !=
            _canonical({k:v for k,v in manifest.items() if k != 'sha256'})):
        raise ValueError('backup_manifest_hash_mismatch')
    files = manifest.get('files')
    if not isinstance(files, dict) or 'shadow.sqlite' not in files or 'activation.json' not in files:
        raise ValueError('backup_required_file_missing')
    state = _no_links(backup / 'state')
    seen = set()
    for name, expected in files.items():
        path = _inside(state, name)
        if name.casefold() in seen:
            raise ValueError('duplicate_backup_path')
        seen.add(name.casefold())
        if path.stat().st_size != expected['bytes'] or _sha(path) != expected['sha256']:
            raise ValueError('backup_file_hash_mismatch')
        if name in DATABASES:
            _database_check(path)
        if name.startswith('archives/') and name.endswith('.gz'):
            with gzip.open(path, 'rb') as stream:
                while stream.read(CHUNK):
                    pass  # Validate gzip CRC without loading an annual archive.
    actual = set()
    for path in state.rglob('*'):
        _no_links(path)
        if path.is_file():
            actual.add(path.relative_to(state).as_posix())
    if actual != set(files):
        raise ValueError('backup_file_set_mismatch')
    if _checkpoint_files(state) != set(manifest['checkpoint_references']):
        raise ValueError('backup_checkpoint_set_mismatch')
    archive_proofs = {}
    for name in MANIFESTS:
        path = state / name
        if not path.exists():
            continue
        checkpoint = _load(path)
        metadata = _load(_inside(state, 'bootstrap.checkpoints/' + checkpoint['metadata']['file']))
        for batch, proof in metadata.get('archives', {}).items():
            if not str(batch).isdigit() or str(int(batch)) != str(batch):
                raise ValueError('archive_batch_identity_invalid')
            checksum = proof.get('sha256')
            if batch in archive_proofs and archive_proofs[batch] != checksum:
                raise ValueError('archive_proof_conflict')
            archive_proofs[batch] = checksum
    if archive_proofs:
        from app.services.unified_finance_hash import archive_digest
        for batch, checksum in archive_proofs.items():
            path = _inside(state, 'archives/' + batch + '.json.gz')
            if archive_digest(path) != checksum:
                raise ValueError('backup_financial_archive_changed')
    for path in (state/'status-history').glob('*.json'):
        if _canonical(_load(path)) != path.stem:
            raise ValueError('backup_status_history_changed')
    return manifest


def restore_backup(backup, destination):
    backup, target = _no_links(backup), _no_links(destination)
    _disjoint(backup, target)
    if target.exists():
        raise ValueError('restore_destination_must_not_exist')
    manifest = verify_backup(backup)
    protected = {Path('/state'), Path('/app/storage/unified-finance-shadow'), Path(manifest['source_root'])}
    if os.environ.get('UNIFIED_FINANCE_STATE_DIR'):
        protected.add(Path(os.environ['UNIFIED_FINANCE_STATE_DIR']))
    for path in protected:
        _disjoint(_no_links(path), target)
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.with_name('.restore-' + uuid4().hex)
    pending.mkdir(mode=0o700)
    for name, expected in manifest['files'].items():
        actual = _copy(_inside(backup / 'state', name), pending.joinpath(*_relative(name).parts))
        if actual != expected:
            raise ValueError('restore_copy_hash_mismatch')
    original = _load(pending / 'activation.json')
    if (original.get('tenant'), original.get('mode'), original.get('legacy_switch')) != ('panse', 'shadow', False):
        raise ValueError('restore_activation_mismatch')
    _write(pending / 'activation.json', {**original, 'enabled':False, 'legacy_switch':False})
    event_name = 'trigger-event-restore-' + uuid4().hex + '.json'
    _write(pending / event_name, {'reasons':['source_changed'], 'at':time.time()})
    checks = {name:_database_check(pending / name) for name in DATABASES if (pending / name).exists()}
    receipt = {'schema':'panse.unified-finance.restore.v1', 'state':'verified_disabled_restore',
        'backup_id':manifest['backup_id'], 'backup_manifest_sha256':manifest['sha256'],
        'backup_files_verified':len(manifest['files']), 'databases':checks,
        'safety_changes':['activation.json enabled=false, legacy_switch=false', event_name],
        'activation_before_sha256':manifest['files']['activation.json']['sha256'],
        'activation_after_sha256':_sha(pending / 'activation.json'),
        'source_untouched':True, 'automatic_execution_enabled':False,
        'restored_at':datetime.now(timezone.utc).isoformat()}
    _write(pending / 'restore-receipt.json', receipt)
    # Never merge into an existing directory, even an empty one.
    if target.exists():
        raise ValueError('restore_destination_appeared')
    os.rename(pending, target)
    _sync_dir(target.parent)
    return {**receipt, 'destination':str(target)}


def daily_tick(state_root, backup_root, *, now=None, startup=False, backup_fn=create_backup):
    now = now or datetime.now(ZONE)
    now = now.astimezone(ZONE)
    output = _no_links(backup_root)
    output.mkdir(parents=True, exist_ok=True)
    today = now.date().isoformat()
    with _lock(output / 'daily.lock'):
        status_path = output / 'daily-status.json'
        previous = _load(status_path) if status_path.exists() else {}
        current = previous if previous.get('day') == today else {'day':today, 'attempts':0, 'state':'waiting'}
        # Recover the durable completed backup after a crash before success ack.
        if current.get('state') != 'completed':
            for path in sorted(output.glob(today + '__*')):
                if path.is_dir() and (path / 'manifest.json').is_file():
                    try:
                        manifest = verify_backup(path)
                    except (ValueError, OSError, sqlite3.Error, EOFError):
                        current['rejected_backup_ids'] = sorted(set(current.get('rejected_backup_ids', [])) | {path.name})[-20:]
                        continue
                    if manifest.get('scheduled_day') == today:
                        current.update(state='completed', backup_id=manifest['backup_id'], path=str(path), recovered_ack=True)
                        _write(status_path, current)
                        break
        # Older schedulers consumed every retry while waiting for the writer.
        # Allow a single recovery slot, without discarding real IO failures.
        if (current.get('state') == 'needs_attention' and current.get('error_code') == 'BlockingIOError'
                and current['attempts'] == 3 and not current.get('lock_recovery')):
            current.update(attempts=2, lock_recovery=True, state='retry_wait',
                           previous_lock_failure=dict(current))
        if current.get('state') == 'completed' or current['attempts'] >= 3:
            return current
        if not startup and (now.hour, now.minute) < (3, 30):
            return current
        if current.get('next_retry_at') and now.timestamp() < current['next_retry_at']:
            return current
        current.update(attempts=current['attempts'] + 1, state='running',
            started_at=now.isoformat(), next_retry_at=now.timestamp() + RETRY_SECONDS[current['attempts']])
        _write(status_path, current)  # Consume the attempt before external process death.
        try:
            receipt = backup_fn(state_root, backup_root, schedule_day=today)
            current.update(state='completed', backup_id=receipt['backup_id'], path=receipt['path'],
                           finished_at=datetime.now(ZONE).isoformat(), error_code=None)
        except BlockingIOError as error:
            # Never unlock or interrupt another writer. Poll only until day rollover.
            current.update(attempts=current['attempts'] - 1, state='waiting_for_writer',
                lock_waits=current.get('lock_waits', 0) + 1, error_code=type(error).__name__,
                next_retry_at=now.timestamp() + 60)
        except Exception as error:
            current.update(state='needs_attention' if current['attempts'] >= 3 else 'retry_wait',
                error_code=type(error).__name__, finished_at=datetime.now(ZONE).isoformat())
        _write(status_path, current)
        return current


def serve(state_root, backup_root):
    output = _no_links(backup_root)
    output.mkdir(parents=True, exist_ok=True)
    startup = True
    while True:
        _write(output / 'service-status.json', {'schema':'panse.unified-finance.backup-service.v1',
            'pid':os.getpid(), 'commit':os.environ.get('GIT_COMMIT', 'unknown'),
            'schedule':'03:30', 'timezone':'Asia/Shanghai', 'state_root':str(_no_links(state_root)),
            'heartbeat':datetime.now(timezone.utc).isoformat()})
        try:
            result = daily_tick(state_root, output, startup=startup)
            print(json.dumps({'state':result['state'], 'day':result['day'], 'attempts':result['attempts']}), flush=True)
        except Exception as error:
            print(json.dumps({'state':'scheduler_error', 'error_code':type(error).__name__}), flush=True)
        startup = False
        time.sleep(60)


def health(backup_root, expected_commit=None):
    output = _no_links(backup_root)
    status = _load(output / 'service-status.json')
    if status.get('schema') != 'panse.unified-finance.backup-service.v1' or status.get('schedule') != '03:30' or status.get('timezone') != 'Asia/Shanghai':
        raise ValueError('backup_service_configuration_mismatch')
    if expected_commit and status.get('commit') != expected_commit:
        raise ValueError('backup_service_commit_mismatch')
    os.kill(int(status['pid']), 0)
    daily = _load(output / 'daily-status.json') if (output / 'daily-status.json').exists() else {}
    if daily.get('day') == datetime.now(ZONE).date().isoformat() and daily.get('state') == 'needs_attention':
        raise ValueError('backup_daily_attempts_exhausted')
    return {'ok':True, 'commit':status['commit'], 'schedule':status['schedule'],
            'timezone':status['timezone'], 'daily_state':daily.get('state', 'waiting')}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('backup', 'serve'):
        command = commands.add_parser(name)
        command.add_argument('--state-root', default='/state')
        command.add_argument('--backup-root', default='/backups/unified-finance')
    command = commands.add_parser('verify')
    command.add_argument('backup')
    command = commands.add_parser('restore')
    command.add_argument('backup')
    command.add_argument('--destination', required=True)
    command = commands.add_parser('health')
    command.add_argument('--backup-root', default='/backups/unified-finance')
    command.add_argument('--expected-commit', default=os.environ.get('GIT_COMMIT'))
    args = parser.parse_args(argv)
    try:
        if args.command == 'serve':
            serve(args.state_root, args.backup_root)
            return 0
        if args.command == 'backup':
            result = create_backup(args.state_root, args.backup_root)
        elif args.command == 'verify':
            value = verify_backup(args.backup)
            result = {'state':'verified', 'backup_id':value['backup_id'], 'files':len(value['files'])}
        elif args.command == 'restore':
            result = restore_backup(args.backup, args.destination)
        else:
            result = health(args.backup_root, args.expected_commit)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as error:
        print(json.dumps({'state':'failed', 'error_code':type(error).__name__, 'reason':str(error)[:180]}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
