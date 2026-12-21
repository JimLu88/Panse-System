import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import time

import pytest

S = spec_from_file_location("rotation", Path(__file__).parents[1] / "nas_backup_retention.py")
r = module_from_spec(S)
S.loader.exec_module(r)


def put(obj, path):
    path.write_text(json.dumps(obj), encoding="utf8")


def seed(root, n):
    d = root / f"2026-12-{n:02}__010203_aaabbbcccddd"
    path = d / "state"
    path.mkdir(parents=True)
    files = {}
    for key in ["shadow.sqlite", "triggers.sqlite", "activation.json"]:
        (path / key).write_bytes(b"ok")
        files[key] = {"bytes": 2, "sha256": hashlib.sha256(b"ok").hexdigest()}
    m = {"backup_id":d.name, "schema":"panse.unified-finance.backup.v1",
         "scheduled_day":d.name[:10], "source_root":"/state", "files":files}
    m["sha256"] = hashlib.sha256(json.dumps(m, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    put(m, d / "manifest.json")
    put({"state":"completed", "backup_id":d.name, "day":d.name[:10]}, root / "daily-status.json")
    return d


@pytest.mark.parametrize("count", [1, 2, 3, 4, 10])
def test_latest_three_only(tmp_path, count):
    root = tmp_path.resolve()
    names = [seed(root, n).name for n in range(1, count + 1)]
    manual = seed(root, 18)
    put({"scheduled_day":None}, manual / "manifest.json")
    put({"state":"completed", "backup_id":names[-1], "day":names[-1][:10]}, root / "daily-status.json")
    (root / "unrelated").mkdir()
    keep, remove = r.plan(root, time.time())
    assert list(keep) == names[-3:] and remove == names[:-3]


@pytest.mark.parametrize("bad", ["manifest", "size", "extra", "running", "failed", "stale_ack", "bad_proof"])
def test_preserve_on_uncertainty(tmp_path, bad):
    root = tmp_path.resolve()
    dirs = [seed(root, n) for n in range(1, 6)]
    if bad == "manifest":
        put({"scheduled_day":"2026-12-05", "sha256":"bad"}, dirs[-1] / "manifest.json")
    elif bad == "size":
        (dirs[-2] / "state/shadow.sqlite").write_bytes(b'')
    elif bad == "extra":
        (dirs[0] / "human_document").touch()
    else:
        put({"state":bad if bad in ("failed","running") else "completed",
             "backup_id":dirs[-2].name, "day":"2026-12-04"},root / "daily-status.json")
    with pytest.raises(ValueError):
        r.plan(root, time.time(), {} if bad == 'bad_proof' else None)
    assert all(d.is_dir() for d in dirs)


def test_pending_only_with_positive_evidence(tmp_path):
    root = tmp_path.resolve()
    seed(root, 5)
    pending = root / ".pending-2026-12-06__010203_aaabbbcccddd"
    (pending / "state").mkdir(parents=True)
    put({"state":"incomplete","backup_id":pending.name[9:]},pending / "failure.json")
    assert r.plan(root,time.time())[1] == []
    assert r.plan(root,time.time()+90000)[1] == [pending.name]
    (pending / "manifest.json").touch()
    assert r.plan(root,time.time()+90000)[1] == []
