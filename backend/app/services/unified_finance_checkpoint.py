"""Single-writer, partitioned durable Feishu checkpoints.

The caller holds bootstrap.lock. Each rolling mutation must supply its table
key; generic checkpoints update metadata only. Immutable shard files are made
durable before one atomic manifest replacement commits the complete state.
Legacy bootstrap.json is retained verbatim and is never a fallback for a
missing/corrupt committed shard. This store never contacts Feishu.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from app.services.unified_finance_hash import canonical_digest

SCHEMA = 'unified-finance-checkpoint.v1'
RECEIPT_SCHEMA = 'unified-finance-checkpoint-receipt.v1'
CHUNK = 1024 * 1024


def _hash_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for part in iter(lambda: stream.read(CHUNK), b''):
            digest.update(part)
    return digest.hexdigest()


def _sync_directory(path):
    # Windows cannot open directories for fsync; NAS production is Linux.
    if os.name != 'nt':
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _content_hash(metadata, rolling, has_rolling):
    return canonical_digest({'schema': 'unified-finance-partitioned-content.v1',
        'has_rolling': has_rolling,
        'metadata': metadata['sha256'],
        'rolling': {key: value['sha256'] for key, value in rolling.items()}})


def _compact_columns(partition):
    """Share immutable strings within a shard, never lists or editable values."""
    if not isinstance(partition, dict) or not isinstance(partition.get("rows"), dict):
        return
    pool = {}
    for row in partition["rows"].values():
        if not isinstance(row, dict):
            continue
        for field in ("names", "numeric"):
            names = row.get(field)
            if isinstance(names, list):
                for i, name in enumerate(names):
                    if isinstance(name, str) and len(name) <= 256 and len(pool) < 4096:
                        names[i] = pool.setdefault(name, name)
        for field in ("batch_id", "record_batch_id"):
            value = row.get(field)
            if isinstance(value, str) and len(value) <= 64 and len(pool) < 4096:
                row[field] = pool.setdefault(value, value)


def _note_partition(partition):
    """Only the four identity fields read by pull_feishu_notes. Fail closed on bad owners."""
    if not isinstance(partition, dict) or not isinstance(partition.get("rows", {}), dict):
        raise ValueError("checkpoint_note_partition_invalid")
    rows = {}
    for logical, row in partition.get("rows", {}).items():
        if not isinstance(row, dict):
            raise ValueError("checkpoint_note_owner_invalid")
        rows[logical] = {k: row[k] for k in ("record_id", "batch_id", "record_batch_id", "retired") if k in row}
    return {"rows": rows}


class CheckpointStore:
    def __init__(self, bootstrap_path):
        self.legacy_path = Path(bootstrap_path)
        self.manifest_path = self.legacy_path.with_name(self.legacy_path.stem + '.manifest.json')
        self.marker_path = self.legacy_path.with_name(self.legacy_path.stem + '.checkpoint-committed.json')
        self.intent_path = self.legacy_path.with_name(self.legacy_path.stem + '.checkpoint-intent.json')
        self.shard_directory = self.legacy_path.with_name(self.legacy_path.stem + '.checkpoints')
        self.workspace = None
        self._rolling = None
        self._manifest = None
        self._legacy_sha256 = None
        self.stats = {'bytes_written': 0, 'bytes_serialized': 0, 'blob_writes': 0,
            'manifest_writes': 0, 'peak_encoder_buffer_bytes': 0}

    def exists(self):
        return self.manifest_path.exists() or self.marker_path.exists() or self.intent_path.exists() or self.legacy_path.exists()

    def _read_manifest(self, path=None):
        with (path or self.manifest_path).open('r', encoding='utf-8') as stream:
            value = json.load(stream)
        if (not isinstance(value, dict) or value.get('schema') != SCHEMA
                or type(value.get('revision')) is not int or value['revision'] <= 0
                or type(value.get('has_rolling')) is not bool
                or not isinstance(value.get('rolling'), dict)
                or not isinstance(value.get('metadata'), dict)):
            raise ValueError('checkpoint_manifest_invalid')
        if value.get('manifest_sha256') != canonical_digest({k: v for k, v in value.items() if k != 'manifest_sha256'}):
            raise ValueError('checkpoint_manifest_hash_mismatch')
        try:
            expected = _content_hash(value['metadata'], value['rolling'], value['has_rolling'])
        except (KeyError, TypeError):
            raise ValueError('checkpoint_manifest_invalid') from None
        if expected != value.get('workspace_state_hash'):
            raise ValueError('checkpoint_workspace_hash_mismatch')
        return value

    def _read_blob(self, entry, kind):
        if not isinstance(entry, dict) or not re.fullmatch(r'[a-f0-9]{64}', str(entry.get('sha256', ''))):
            raise ValueError('checkpoint_shard_reference_invalid')
        expected_name = kind + '-' + entry['sha256'] + '.json'
        if entry.get('file') != expected_name:
            raise ValueError('checkpoint_shard_path_invalid')
        path = self.shard_directory / expected_name
        if not path.is_file() or path.is_symlink():
            raise ValueError('checkpoint_shard_missing')
        if _hash_file(path) != entry['sha256']:
            raise ValueError('checkpoint_shard_hash_mismatch')
        with path.open('r', encoding='utf-8') as stream:
            return json.load(stream)

    def load(self):
        return self._load(notes_only=False)

    def load_note_index(self):
        """Verify every shard as usual. Never bind a reduced view to a writer."""
        return self._load(notes_only=True)

    def _load(self, *, notes_only):
        if self.manifest_path.exists():
            manifest = self._read_manifest()
            workspace = self._read_blob(manifest['metadata'], 'metadata')
            if not isinstance(workspace, dict) or 'rolling' in workspace:
                raise ValueError('checkpoint_metadata_invalid')
            rolling = {}
            for key, entry in manifest['rolling'].items():
                part = self._read_blob(entry, 'rolling')
                if not isinstance(part, dict) or part.get('key') != key or not isinstance(part.get('value'), dict):
                    raise ValueError('checkpoint_shard_identity_mismatch')
                if notes_only:
                    rolling[key] = _note_partition(part['value'])
                else:
                    _compact_columns(part['value'])
                    rolling[key] = part['value']
                del part
            if manifest['has_rolling']:
                workspace['rolling'] = rolling
            elif rolling:
                raise ValueError('checkpoint_rolling_presence_mismatch')
            legacy_hash = manifest.get('legacy_sha256')
            if self.legacy_path.exists() and legacy_hash and _hash_file(self.legacy_path) != legacy_hash:
                raise ValueError('checkpoint_legacy_backup_changed')
            if notes_only:
                return workspace
            self._manifest = manifest
            self._legacy_sha256 = legacy_hash
        else:
            if self.marker_path.exists() or self.intent_path.exists():
                raise ValueError('checkpoint_committed_manifest_missing')
            if not self.legacy_path.is_file():
                raise ValueError('verified_feishu_workspace_binding_required')
            legacy_hash = _hash_file(self.legacy_path)
            with self.legacy_path.open('r', encoding='utf-8') as stream:
                workspace = json.load(stream)
            if not isinstance(workspace, dict):
                raise ValueError('checkpoint_legacy_invalid')
            if 'rolling' in workspace and not isinstance(workspace['rolling'], dict):
                raise ValueError('checkpoint_legacy_rolling_invalid')
            if notes_only:
                if 'rolling' in workspace:
                    workspace['rolling'] = {key: _note_partition(v) for key, v in workspace['rolling'].items()}
                return workspace
            self._legacy_sha256 = legacy_hash
            for value in workspace.get('rolling', {}).values():
                _compact_columns(value)
            self._manifest = None
        self.workspace = workspace
        self._rolling = workspace.get('rolling')
        return workspace

    def _assert_current(self):
        if self.manifest_path.exists():
            current = self._read_manifest()
            if self._manifest is None or current['manifest_sha256'] != self._manifest['manifest_sha256']:
                raise ValueError('checkpoint_stale_writer')
        elif self._manifest is not None:
            raise ValueError('checkpoint_committed_manifest_missing')
        elif self.marker_path.exists() or self.intent_path.exists():
            raise ValueError('checkpoint_migration_manifest_missing')
        elif not self.legacy_path.is_file() or _hash_file(self.legacy_path) != self._legacy_sha256:
            raise ValueError('checkpoint_legacy_changed_during_migration')

    def _write_encoded(self, path, value):
        digest = hashlib.sha256()
        encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        parts = []; size = 0
        with path.open('xb') as stream:
            def flush_parts():
                nonlocal parts, size
                if parts:
                    content = ''.join(parts).encode('utf-8')
                    stream.write(content); digest.update(content)
                    self.stats['bytes_written'] += len(content)
                    self.stats['bytes_serialized'] += len(content)
                    self.stats['peak_encoder_buffer_bytes'] = max(self.stats['peak_encoder_buffer_bytes'], len(content))
                    parts = []; size = 0
            for part in encoder.iterencode(value):
                parts.append(part); size += len(part)
                if size >= CHUNK:
                    flush_parts()
            flush_parts()
            stream.flush(); os.fsync(stream.fileno())
        return digest.hexdigest()

    def _write_blob(self, kind, value):
        self.shard_directory.mkdir(parents=True, exist_ok=True)
        temporary = self.shard_directory / ('.pending-' + uuid.uuid4().hex + '.tmp')
        try:
            checksum = self._write_encoded(temporary, value)
            target = self.shard_directory / (kind + '-' + checksum + '.json')
            if target.exists():
                if target.is_symlink() or _hash_file(target) != checksum:
                    raise ValueError('checkpoint_existing_shard_corrupt')
                temporary.unlink()
            else:
                os.replace(temporary, target)
                _sync_directory(self.shard_directory)
                if _hash_file(target) != checksum:
                    raise ValueError('checkpoint_shard_write_readback_mismatch')
                self.stats['blob_writes'] += 1
            return {'file': target.name, 'sha256': checksum}
        finally:
            if temporary.exists():
                temporary.unlink()

    def _commit_manifest(self, value):
        temporary = self.manifest_path.with_name('.manifest-' + uuid.uuid4().hex + '.tmp')
        try:
            self._write_encoded(temporary, value)
            self._assert_current()
            self._ensure_intent()
            os.replace(temporary, self.manifest_path)
            _sync_directory(self.manifest_path.parent)
            self.stats['manifest_writes'] += 1
            actual = self._read_manifest()
            if actual != value:
                raise ValueError('checkpoint_manifest_write_readback_mismatch')
        finally:
            if temporary.exists():
                temporary.unlink()

    def _ensure_intent(self):
        # Durable before the very first manifest replacement. A process can
        # die after replacing the manifest but before writing the success
        # marker; losing that manifest must still never revive old bootstrap.
        expected = {'schema': 'unified-finance-checkpoint-intent.v1', 'legacy_sha256': self._legacy_sha256}
        if self.intent_path.exists():
            with self.intent_path.open('r', encoding='utf-8') as stream:
                if json.load(stream) != expected:
                    raise ValueError('checkpoint_migration_intent_invalid')
            return
        temporary = self.intent_path.with_name('.intent-' + uuid.uuid4().hex + '.tmp')
        try:
            self._write_encoded(temporary, expected)
            os.replace(temporary, self.intent_path)
            _sync_directory(self.intent_path.parent)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _ensure_marker(self):
        expected = {'schema': 'unified-finance-checkpoint-committed.v1', 'legacy_sha256': self._legacy_sha256}
        if self.marker_path.exists():
            with self.marker_path.open('r', encoding='utf-8') as stream:
                if json.load(stream) != expected:
                    raise ValueError('checkpoint_migration_marker_invalid')
            return
        temporary = self.marker_path.with_name('.marker-' + uuid.uuid4().hex + '.tmp')
        try:
            self._write_encoded(temporary, expected)
            os.replace(temporary, self.marker_path)
            _sync_directory(self.marker_path.parent)
        finally:
            if temporary.exists():
                temporary.unlink()

    def save(self, value, *, dirty_table=None):
        """Commit metadata and the explicitly mutated rolling table.

        The same loaded dict is required. Rolling owns the dirty-table markers;
        callers doing a bulk rolling edit must persist each table explicitly.
        New table keys and initial migration are always captured automatically.
        This method never prunes. Explicit compaction retains the active and
        last two verified checkpoints; financial batch archives remain intact.
        """
        if self.workspace is None or value is not self.workspace:
            raise ValueError('checkpoint_workspace_identity_changed')
        has_rolling = 'rolling' in value
        if has_rolling and not isinstance(value['rolling'], dict):
            raise ValueError('checkpoint_rolling_partition_invalid')
        if self._rolling is None and has_rolling:
            # The rolling client, not read-only loading, enables this mode.
            self._rolling = value['rolling']
        elif value.get('rolling') is not self._rolling:
            raise ValueError('checkpoint_workspace_identity_changed')
        rolling = value.get('rolling', {})
        if dirty_table is not None and (not isinstance(dirty_table, str) or dirty_table not in rolling):
            raise ValueError('checkpoint_dirty_table_invalid')
        self._assert_current()
        previous = self._manifest or {}
        partitions = dict(previous.get('rolling', {}))
        if set(partitions) - set(rolling):
            raise ValueError('checkpoint_rolling_table_removal_forbidden')
        dirty = set(rolling) - set(partitions)
        if dirty_table is not None:
            dirty.add(dirty_table)
        for key in sorted(dirty):
            if not isinstance(rolling[key], dict):
                raise ValueError('checkpoint_rolling_partition_invalid')
            partitions[key] = self._write_blob('rolling', {'key': key, 'value': rolling[key]})
        metadata = self._write_blob('metadata', {k: v for k, v in value.items() if k != 'rolling'})
        content_hash = _content_hash(metadata, partitions, has_rolling)
        if previous and content_hash == previous['workspace_state_hash']:
            self._ensure_marker()
            return self._receipt(previous)
        manifest = {'schema': SCHEMA, 'revision': previous.get('revision', 0) + 1,
            'has_rolling': has_rolling,
            'metadata': metadata, 'rolling': partitions, 'legacy_sha256': self._legacy_sha256,
            'workspace_state_hash': content_hash}
        manifest['manifest_sha256'] = canonical_digest(manifest)
        self._commit_manifest(manifest)
        self._ensure_marker()
        self._manifest = manifest
        return self._receipt(manifest)

    @staticmethod
    def _receipt(manifest):
        return {'schema': RECEIPT_SCHEMA, 'revision': manifest['revision'],
            'workspace_state_hash': manifest['workspace_state_hash'],
            'manifest_sha256': manifest['manifest_sha256'], 'workspace_hash_scheme': 'partitioned-v1'}

    def compact(self, *, verified=False):
        """Under bootstrap.lock, retain current and the last two verified maps.

        All production readers acquire that same lock. Only content-addressed
        checkpoint cache files are eligible; archives, SQLite, legacy bootstrap,
        unknown files and every currently referenced pending intent survive.
        """
        if self._manifest is None:
            return {'state':'not_partitioned','deleted_files':0,'deleted_bytes':0}
        self._assert_current()
        current=self._read_manifest()
        recent=self.manifest_path.with_name(self.legacy_path.stem+'.verified.manifest.json')
        previous=self.manifest_path.with_name(self.legacy_path.stem+'.previous-verified.manifest.json')
        retained=[current]
        for path in (recent,previous):
            if path.exists():
                if path.is_symlink():raise ValueError('checkpoint_retention_manifest_symlink')
                retained.append(self._read_manifest(path))
        # Verify every referenced blob before removing even one cache file.
        for manifest in retained:
            self._read_blob(manifest['metadata'],'metadata')
            for entry in manifest['rolling'].values():self._read_blob(entry,'rolling')
        def replace(path,value):
            temporary=path.with_name('.retention-'+uuid.uuid4().hex+'.tmp')
            try:
                self._write_encoded(temporary,value)
                os.replace(temporary,path);_sync_directory(path.parent)
            finally:
                if temporary.exists():temporary.unlink()
        if verified and (not recent.exists() or self._read_manifest(recent)['manifest_sha256']!=current['manifest_sha256']):
            if recent.exists():replace(previous,self._read_manifest(recent))
            replace(recent,current)
        retained=[current]+[self._read_manifest(p) for p in (recent,previous) if p.exists()]
        names={m['metadata']['file'] for m in retained}
        names.update(e['file'] for m in retained for e in m['rolling'].values())
        self._assert_current()
        directory=self.shard_directory.resolve()
        if self.shard_directory.is_symlink() or directory.parent!=self.legacy_path.parent.resolve():
            raise ValueError('checkpoint_retention_directory_invalid')
        deleted=deleted_bytes=unrecognized=0
        for path in self.shard_directory.iterdir():
            if path.name in names or not re.fullmatch(r'(?:metadata|rolling)-[0-9a-f]{64}\.json',path.name):continue
            if path.is_symlink() or not path.is_file() or path.resolve().parent!=directory:continue
            # A matching filename alone is not evidence that this program owns
            # a file. Preserve malformed/foreign files, including hash-shaped
            # names accidentally placed in the checkpoint directory.
            if _hash_file(path)!=path.stem.split('-',1)[1]:
                unrecognized+=1;continue
            try:
                with path.open('r',encoding='utf-8') as stream:body=json.load(stream)
            except (ValueError,UnicodeError):
                unrecognized+=1;continue
            if path.name.startswith('rolling-'):
                recognized=(isinstance(body,dict) and set(body)=={'key','value'}
                    and isinstance(body.get('key'),str) and isinstance(body.get('value'),dict)
                    and isinstance(body['value'].get('rows'),dict))
            else:
                recognized=(isinstance(body,dict) and all(isinstance(body.get(k),dict) for k in ('bases','tables','operations')))
            if not recognized:
                unrecognized+=1;continue
            size=path.stat().st_size
            path.unlink();deleted+=1;deleted_bytes+=size
        if deleted:_sync_directory(self.shard_directory)
        return {'state':'compacted','deleted_files':deleted,'deleted_bytes':deleted_bytes,
            'retained_shards':len(names),'retained_manifests':len(retained),
            'ignored_unrecognized_files':unrecognized,
            'archives_unchanged':True,'legacy_bootstrap_unchanged':True}
