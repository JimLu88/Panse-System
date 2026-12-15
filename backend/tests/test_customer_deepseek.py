import json
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from app.api import admin
from app.cli import customer_deepseek as cli
from app.database import get_db
from app.models.settings import SystemSetting
from app.services import customer_deepseek as ds
from app.services import settings_service as settings
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import customer_deepseek_review as runner

FAKE = "sk-" + "dummy-for-unit-test-only"
URL = "/api/admin/customer-deepseek"


def test_store_is_separate(db_session, monkeypatch):
    monkeypatch.setenv(ds.SETTING.upper(), FAKE)
    settings.set_value(db_session, "ai_diagnose_api_key", "unrelated")
    assert ds.configured_key(db_session) == ""
    ds.save(db_session, FAKE)
    row = db_session.query(SystemSetting).filter_by(key=ds.SETTING).one()
    assert row.is_secret and row.value_plain is None and FAKE not in row.value_encrypted
    assert ds.configured_key(db_session) == FAKE
    assert ds.status(db_session) == {
        "configured": True,
        "tail": "only",
        "model": ds.MODEL,
    }
    with pytest.raises(ds.ReviewError):
        ds.save(db_session, " ")
    assert ds.configured_key(db_session) == FAKE
    admin.customer_deepseek_remove(db_session, None)
    assert ds.configured_key(db_session) == ""
    assert settings.get(db_session, "ai_diagnose_api_key") == "unrelated"


@pytest.mark.parametrize(
    "value", ["", "sk-abc", "not-a-token", "sk-" + "x" * 21 + "\nmore"]
)
def test_no_bad_keys(db_session, value):
    with pytest.raises(ds.ReviewError):
        ds.save(db_session, value)


def test_api_flow(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SystemSetting.__table__.create(engine)
    app = FastAPI()
    app.include_router(admin.router)

    def db():
        with sessionmaker(bind=engine)() as session:
            yield session

    app.dependency_overrides[get_db] = db
    with TestClient(app) as client:
        assert client.get(URL).status_code in (401, 403)
        for route in app.routes:
            if getattr(route, "path", "").startswith(URL):
                for dep in route.dependant.dependencies:
                    if dep.call != get_db:
                        app.dependency_overrides[dep.call] = lambda: object()
        assert not client.get(URL).json()["configured"]
        r = client.put(URL, files={"api_key": (None, FAKE)})
        assert (
            r.status_code == 200 and FAKE not in r.text and r.json()["tail"] == "only"
        )

        def send(url, **kwargs):
            assert (
                url == ds.URL and kwargs["headers"]["Authorization"] == "Bearer " + FAKE
            )
            assert (
                not kwargs["follow_redirects"] and kwargs["json"]["model"] == ds.MODEL
            )
            assert kwargs["json"]["messages"][-1]["content"] == '{"probe": true}'
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": '{"ok":true}'}}
                    ]
                },
            )

        monkeypatch.setattr(ds.httpx, "post", send)
        assert client.post(URL + "/test").json()["ok"]
        assert not client.delete(URL).json()["configured"]
        assert not client.post(URL + "/test").json()["ok"]
    engine.dispose()


@pytest.mark.parametrize("code", [401, 402, 403, 429, 500, 307])
def test_errors_do_not_echo(code, monkeypatch):
    monkeypatch.setattr(
        ds.httpx, "post", lambda *a, **kw: httpx.Response(code, text=FAKE)
    )
    with pytest.raises(ds.ReviewError) as caught:
        ds.test_key(FAKE)
    assert FAKE not in str(caught.value)


def test_no_key_no_call(db_session, monkeypatch, capsys):
    monkeypatch.setattr(cli, "SessionLocal", lambda: db_session)
    with patch.object(ds.httpx, "post") as post:
        cli.main()
        post.assert_not_called()
    assert json.loads(capsys.readouterr().out) == {"error": "deepseek_key_missing"}


def test_ssh_stream(db_session, monkeypatch, capsys):
    ds.save(db_session, FAKE)
    monkeypatch.setattr(cli, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(cli, "complete", lambda k, p, data: {"items": []})
    monkeypatch.setattr(
        cli.sys,
        "stdin",
        SimpleNamespace(buffer=BytesIO(b'{"instruction":"classify","input":[]}\n')),
    )
    cli.main()
    output = capsys.readouterr().out
    assert FAKE not in output
    assert [json.loads(s) for s in output.splitlines()] == [
        {"ready": True},
        {"response": {"items": []}},
    ]


def test_scrub_and_shape():
    for private in [
        "客户甲",
        "上海市普陀区某路123号",
        "138 0000 1234",
        "收件人王某某",
        FAKE,
        "https://example.test",
        "1234567890123456789",
        "foo@example.org",
    ]:
        assert private not in runner.redact(private, "客户甲")
    assert "报价" in runner.redact("能给我报价吗", "客户甲")
    with pytest.raises(ValueError):
        runner.validate({"result": "编造"}, runner.DECISION)
    with pytest.raises(ValueError):
        runner.validate({"line": True}, {"line": {"type": "integer"}})
    with pytest.raises(ValueError):
        runner.validate(
            {"items": [], "extra": "ignored"},
            {"items": {"type": "array", "maxItems": 4}},
        )
