import json
import pytest
from app.services.unified_finance_checkpoint import CheckpointStore
from app.services.unified_finance_notes import pull_feishu_notes
from tests.test_unified_finance_partition_notes_directory import NotesClient, note_catalog, prepare


def make_checkpoint(path, partitioned=True):
    value = NotesClient(3).state
    part = value['rolling']['review']
    row = next(iter(part['rows'].values()))
    row.update(names=['金额（分）', '实际账单', '付款月份'], numeric=['金额（分）'],
               retired=False, record_batch_id='B3', signature='00123')
    part['rows']['extra'] = dict(row, record_id='b')
    part['pending'] = {'after': {'金额（分）': 300}, 'reason': 'unknown'}
    path.write_text(json.dumps(value), 'utf8')
    if partitioned:
        store = CheckpointStore(path)
        store.save(store.load())
    return value


@pytest.mark.parametrize('partitioned', [True, False])
def test_shared_strings_preserve_mutable_lists_and_unknown_write(tmp_path, partitioned):
    path = tmp_path / 'bootstrap.json'
    original = make_checkpoint(path, partitioned)
    store = CheckpointStore(path)
    obj = store.load()
    first, other = obj['rolling']['review']['rows'].values()
    assert obj == original
    assert first['names'][0] is other['numeric'][0]
    assert first['names'] is not other['names']
    first['names'].append('新增字段')
    assert other['names'] == original['rolling']['review']['rows']['extra']['names']
    store.save(obj, dirty_table='review')
    assert CheckpointStore(path).load() == obj


@pytest.mark.parametrize('partitioned', [True, False])
def test_note_index_keeps_identity_and_never_becomes_writer(tmp_path, partitioned):
    path = tmp_path / 'bootstrap.json'
    original = make_checkpoint(path, partitioned)
    store = CheckpointStore(path)
    index = store.load_note_index()
    owner = index['rolling']['review']['rows']['extra']
    assert owner == dict(batch_id=3, record_id='b', retired=False, record_batch_id='B3')
    assert store.workspace is None
    with pytest.raises(ValueError, match='workspace_identity_changed'):
        store.save(index)
    full = store.load()
    assert full == original
    view = store.load_note_index()
    assert store.workspace is full and view == index
    with pytest.raises(ValueError, match='workspace_identity_changed'):
        store.save(view)
    assert CheckpointStore(path).load() == original


def test_corrupt_unused_partition_still_rejected(tmp_path):
    path = tmp_path / 'bootstrap.json'
    make_checkpoint(path)
    store = CheckpointStore(path)
    meta = json.loads(store.manifest_path.read_text('utf8'))
    part = store.shard_directory / meta['rolling']['review__part_002']['file']
    part.write_text('{}', 'utf8')
    with pytest.raises(ValueError, match='checkpoint_shard_hash_mismatch'):
        store.load_note_index()


def test_notes_cursors_survive_projection_and_same_remote_id(tmp_path, finance_db_session, monkeypatch):
    note_catalog(monkeypatch)
    _, batch = prepare(finance_db_session)
    client = NotesClient(batch.id)
    path = tmp_path / 'bootstrap.json'
    path.write_text(json.dumps(client.state), 'utf8')
    store = CheckpointStore(path)
    store.save(store.load())
    client.state = store.load_note_index()
    def pull():
        return pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    assert pull()['imported'] == 2
    assert pull()['unchanged'] == 2
    client.rows['review'][0]['fields']['记录编号'] = 'different'
    assert pull()['source_missing'][0]['reason'] == 'owned_remote_identity_changed'
