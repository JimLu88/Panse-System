import httpx
import pytest

from app.services import unified_finance_feishu as module
from tests.test_unified_finance_feishu import http_remote

READ_PATH = '/bitable/v1/apps/app_a/tables/tbl_b/records/batch_get'


@pytest.mark.parametrize('method,path', [('GET', '/bitable/v1/apps'), ('POST', READ_PATH)])
@pytest.mark.parametrize('http_status', [200, 429])
def test_rate_limited_read_retries_identical_request(monkeypatch, method, path, http_status):
    calls = []
    waits = []
    monkeypatch.setattr(module.time, 'sleep', waits.append)
    def handler(request):
        calls.append((request.method, str(request.url), request.content))
        if len(calls) < 3:
            return httpx.Response(http_status, json={'code': 1254290, 'msg': 'TooManyRequest'})
        return httpx.Response(200, json={'code': 0, 'data': {'records': []}})
    client, _ = http_remote(monkeypatch, handler)
    with client:
        assert client.request(method, path, json={'record_ids': ['rec1']}) == {'records': []}
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]
    assert waits == [1, 2]


@pytest.mark.parametrize('method,path', [('GET', '/bitable/v1/apps'), ('POST', READ_PATH)])
def test_read_rate_retry_budget_is_finite(monkeypatch, method, path):
    calls = []; waits = []
    monkeypatch.setattr(module.time, 'sleep', waits.append)
    def handler(request):
        calls.append(request)
        return httpx.Response(429, text='rate limited')
    client, _ = http_remote(monkeypatch, handler)
    with client, pytest.raises(module.fc.FeishuError) as error:
        client.request(method, path)
    assert error.value.code == 1254290
    assert len(calls) == 4 and waits == [1, 2, 4]


@pytest.mark.parametrize('path', [READ_PATH.replace('batch_get', 'batch_update'),
    READ_PATH.replace('batch_get', 'batch_create'), READ_PATH + '/other', READ_PATH + '?write=1'])
@pytest.mark.parametrize('code',[1254290,1254291])
def test_other_posts_never_retry_rate_error(monkeypatch, path, code):
    calls = []
    monkeypatch.setattr(module.time, 'sleep', lambda _: pytest.fail('must not retry write'))
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={'code': code, 'msg': 'busy'})
    client, _ = http_remote(monkeypatch, handler)
    with client, pytest.raises(module.fc.FeishuError):
        client.request('POST', path)
    assert len(calls) == 1


def test_batch_get_refreshes_invalid_credential_once(monkeypatch):
    calls = []; refreshes = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={'code': 99991663, 'msg': 'invalid credential'})
    client, _ = http_remote(monkeypatch, handler)
    monkeypatch.setattr(client, 'refresh_read_credentials', lambda: refreshes.append(True) or True)
    with client, pytest.raises(module.fc.FeishuError):
        client.request('POST', READ_PATH)
    assert len(calls) == 2 and refreshes == [True]


@pytest.mark.parametrize('method,path', [('GET', '/bitable/v1/apps'), ('POST', READ_PATH)])
@pytest.mark.parametrize('status', [502, 503, 504])
def test_gateway_read_recovers_without_changing_request(monkeypatch, method, path, status):
    calls = []; waits = []
    monkeypatch.setattr(module.time, 'sleep', waits.append)
    def handler(request):
        calls.append((request.method, str(request.url), request.content))
        return (httpx.Response(status, text='<html>gateway timeout</html>') if len(calls) < 3
                else httpx.Response(200, json={'code': 0, 'data': {'records': []}}))
    client, _ = http_remote(monkeypatch, handler)
    with client:
        assert client.request(method, path, json={'record_ids': ['rec1']}) == {'records': []}
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]
    assert waits == [1, 2]


@pytest.mark.parametrize('status', [502, 503, 504])
def test_persistent_gateway_failure_stops_after_four_reads(monkeypatch, status):
    calls = []; waits = []
    monkeypatch.setattr(module.time, 'sleep', waits.append)
    def handler(request):
        calls.append(request)
        return httpx.Response(status, text='gateway error')
    client, _ = http_remote(monkeypatch, handler)
    with client, pytest.raises(module.fc.FeishuError) as error:
        client.request('GET', '/bitable/v1/apps')
    assert error.value.code == status
    assert len(calls) == 4 and waits == [1, 2, 4]


@pytest.mark.parametrize('method,path', [
    ('POST', READ_PATH.replace('batch_get', 'batch_update')),
    ('POST', READ_PATH.replace('batch_get', 'batch_create')),
    ('POST', READ_PATH + '/other'), ('POST', READ_PATH + '?write=1'),
    ('PATCH', '/bitable/v1/apps/app_a/tables/tbl_b/records/rec1'),
    ('DELETE', '/bitable/v1/apps/app_a/tables/tbl_b/records/rec1')])
@pytest.mark.parametrize('status', [502, 503, 504])
def test_gateway_failure_never_replays_write(monkeypatch, method, path, status):
    calls = []
    monkeypatch.setattr(module.time, 'sleep', lambda _: pytest.fail('must not replay write'))
    def handler(request):
        calls.append(request)
        return httpx.Response(status, text='gateway error')
    client, _ = http_remote(monkeypatch, handler)
    with client, pytest.raises(module.fc.FeishuError):
        client.request(method, path)
    assert len(calls) == 1


def test_gateway_and_rate_limit_share_one_budget(monkeypatch):
    calls = []; waits = []
    monkeypatch.setattr(module.time, 'sleep', waits.append)
    def handler(request):
        calls.append(request)
        return httpx.Response([504, 429, 502, 503][len(calls)-1], text='temporarily unavailable')
    client, _ = http_remote(monkeypatch, handler)
    with client, pytest.raises(module.fc.FeishuError) as error:
        client.request('POST', READ_PATH, json={'record_ids': ['rec1']})
    assert error.value.code == 503
    assert len(calls) == 4 and waits == [1, 2, 4]


@pytest.mark.parametrize("failure",["not_ready","timeout","write_conflict_read"])
def test_listing_recovers_with_smaller_page_and_same_cursor(monkeypatch,failure):
    import json
    calls=[]
    monkeypatch.setattr(module.time,"sleep",lambda _:None)
    def handler(req):
        args=dict(req.url.params)
        calls.append(args)
        if len(calls) in (2,3):
            if failure=="timeout":
                raise httpx.ReadTimeout("read timeout")
            return httpx.Response(400,json={"code":1254291 if failure=="write_conflict_read" else 1254607,"msg":"busy"})
        return httpx.Response(200,json={"code":0,"data":{"has_more":len(calls)==1,"total":2,
            "page_token":"stable","items":[{"record_id":str(len(calls)),"fields":{}}]}})
    c,_=http_remote(monkeypatch,handler)
    c.input_columns={"t":{"记录编号","批次","原流水分"}}
    with c:
        assert len(c.records("t"))==2
    assert [x["page_size"] for x in calls]==["500","500","250","125"]
    assert all(x.get("page_token")=="stable" for x in calls[1:])
    assert all(set(json.loads(x["field_names"]))==c.input_columns["t"] for x in calls)


def test_input_vs_current_formula_generation(monkeypatch):
    import json
    from app.services.unified_finance_formulas import FormulaCalculation
    names={"批次","记录编号","原流水分"}
    calls=[]
    def handler(req):
        columns=set(json.loads(req.url.params["field_names"]))
        calls.append(columns)
        return httpx.Response(200,json={"code":0,"data":{"total":1,"has_more":False,
            "items":[{"record_id":"r1","fields":{k:1 for k in columns}}]}})
    c,_=http_remote(monkeypatch,handler)
    c.input_columns={"t":names}
    c.read_concurrency=2
    calc=object.__new__(FormulaCalculation)
    calc.client=c
    calc.topology=type("Topology",(),{"physical_keys":lambda self,k:[k]})()
    calc._formula_names={"t":{"本期":"本期__g123"}}
    with c:
        result=list(c.read_many(["t"],lambda reader,key:reader.records(key)))
        assert set(result[0][1][0]["fields"])==names
        records=list(c.read_many(["t"],lambda reader,key:list(calc.records(key,reader))))
        assert records[0][1][0]["fields"]["本期"]==1
    assert calls==[names,names|{"本期__g123"}]


def test_changed_count_during_smaller_page_fails(monkeypatch):
    monkeypatch.setattr(module.time,"sleep",lambda _:None)
    def handler(req):
        if "page_token" not in req.url.params:
            return httpx.Response(200,json={"code":0,"data":{"has_more":True,"total":2,"page_token":"cursor",
                "items":[{"record_id":"r1","fields":{}}]}})
        if req.url.params["page_size"]=="500":
            return httpx.Response(400,json={"code":1254607})
        return httpx.Response(200,json={"code":0,"data":{"total":1,"has_more":False,"items":[]}})
    c,_=http_remote(monkeypatch,handler)
    with c,pytest.raises(module.fc.FeishuError,match="invalid_pagination_total"):
        c.records("t")
