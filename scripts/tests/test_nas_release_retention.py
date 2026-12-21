from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

S = spec_from_file_location("retention", Path(__file__).parents[1] / "nas_release_retention.py")
r = module_from_spec(S)
S.loader.exec_module(r)


def sample():
    refs = {}
    for repo, tag in r.LIVE.items():
        refs[repo + ":" + tag] = repo + "current"
        refs[repo + ":rollback-20261210-102030"] = repo + "old"
        refs[repo + ":rollback-20261217-132000"] = repo + "prev"
        refs[repo + ":rollback-20261221-061200"] = repo + "current"
        refs[repo + ":manual"] = repo + "manual"
    return refs, {name + "current" for name in r.LIVE}


def test_both_images_older_only():
    refs, used = sample()
    refs["panse-review-program:rollback-20261030-120000"] = "other"
    keep, stale = r.plan(refs, used)
    assert set(keep.values()) == {repo + ":rollback-20261217-132000" for repo in r.LIVE}
    assert set(stale) == {repo + ":rollback-20261210-102030" for repo in r.LIVE}
    assert not r.plan({n: v for n, v in refs.items() if n not in stale}, used)[1]


def test_missing_pair_and_stopped_references():
    refs, used = sample()
    used.add("panse-system-apiold")
    assert r.plan(refs, used)[1] == ["panse-system-web:rollback-20261210-102030"]
    assert not r.plan({n: v for n, v in refs.items() if v not in {"panse-system-webprev", "panse-system-webold"}}, used)[1]
    with pytest.raises(RuntimeError):
        r.plan(refs, set())


def test_foreign_or_missing_lock(tmp_path, monkeypatch):
    p = tmp_path / "owner"
    monkeypatch.setattr(r, "LOCK", p)
    p.write_text("abc123|JimPC|release\n")
    r.verify_lock("abc123")
    for value in ("abc", "a|b", "", "abc1234"):
        with pytest.raises(RuntimeError):
            r.verify_lock(value)


@pytest.mark.parametrize("match,apply", [(True, True), (False, True), (True, False)])
def test_exact_delete(monkeypatch, match, apply):
    refs, used = sample()
    ops = []
    monkeypatch.setattr(r, "inventory", lambda: refs)
    monkeypatch.setattr(r, "live_images", lambda: used)
    monkeypatch.setattr(r, "verify_lock", lambda key: None)
    monkeypatch.setattr(r, "revision", lambda n: "a"*40 if match or "-api:" in n else "b"*40)

    def fake(*args):
        if args[1] == "inspect":
            return "\n".join(refs[n] for n in args[4:])
        assert args[:3] == ("image", "rm", "--no-prune")
        ops.extend(args[3:])
        return "\n".join("Untagged: " + n for n in args[3:])

    monkeypatch.setattr(r, "docker", fake)
    if not match:
        with pytest.raises(RuntimeError):
            r.clean("owner", apply)
    else:
        r.clean("owner", apply)
    assert ops == (r.plan(refs, used)[1] if apply and match else [])


def test_changed_tag(monkeypatch):
    monkeypatch.setattr(r, "docker", lambda *a: "changed")
    with pytest.raises(RuntimeError):
        r.check_tags(["tag"], {"tag": "original"})


def test_retire_failed_only(tmp_path, monkeypatch):
    import time
    from unittest.mock import Mock
    root = tmp_path.resolve()
    for i in range(6):
        d = root / (".pending-2026-12-09__092425_e949b245a81" + str(i))
        (d / "state").mkdir(parents=True)
        if i != 1:
            (d / "failure.json").write_text(r.json.dumps({
                "state": "incomplete" if i != 2 else "completed",
                "backup_id": d.name[9:] if i != 3 else "unrelated"}))
        if i == 4:
            (d / "manifest.json").touch()
        if i == 5:
            (d / "unrecognized").touch()
    (root / '2026-12-09__092425_e949b245a810').mkdir()
    clear = Mock()
    clear.avoids_symlink_attacks = True
    monkeypatch.setattr(r.shutil, 'rmtree', clear)
    assert r.clean_failed(root, time.time(), True) == []
    matched = r.clean_failed(root, time.time()+90000, False)
    clear.assert_not_called()
    expected = '.pending-2026-12-09__092425_e949b245a810'
    assert matched == [expected]
    assert r.clean_failed(root, time.time()+90000, True) == matched
    clear.assert_called_once_with(root / expected)
