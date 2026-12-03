"""Independent real localhost HTTP review; no real credentials or remote IO."""
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from threading import Event, Thread

import pytest

from app.services import unified_finance_feishu as feishu
from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter


@pytest.fixture
def local_http(monkeypatch):
    calls = []
    count = Counter()
    finished = Event()
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def log_message(self, *args):
            pass
        def finish(self):
            try:
                super().finish()
            finally:
                finished.set()
        def handle_call(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            calls.append((self.command, self.path, self.client_address[1], body))
            count[self.path] += 1
            if self.path == '/drop-write' or self.path == '/drop-all' or (self.path == '/drop-first' and count[self.path] == 1):
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            payload = {'code': 0, 'data': {'ok': True}}
            if self.path == '/api-error':
                payload = {'code': 99991400, 'msg': 'fixture-rate-limit'}
            endpoint=self.path.split('?',1)[0]
            if endpoint == '/not-ready-always' or (endpoint == '/not-ready-once' and count[self.path] == 1):
                payload = {'code': 1254607, 'msg': 'Data not ready'}
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers(); self.wfile.write(raw); self.wfile.flush()
        do_GET = handle_call
        do_POST = handle_call
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True); thread.start()
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    monkeypatch.setattr(feishu.fc, '_BASE', f'http://127.0.0.1:{server.server_port}')
    monkeypatch.setattr(feishu.fc, '_headers', lambda db: {})
    try:
        yield calls, count, finished
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=3)


def test_actual_tcp_connection_reuse_and_close(local_http):
    calls, _, finished = local_http
    with feishu.ShadowFeishu(None, {}, lambda state: None) as client:
        for _ in range(3):
            assert client.request('GET', '/normal') == {'ok': True}
        assert len({r[2] for r in calls}) == 1
        assert not client._http_client.is_closed
    assert client._http_client.is_closed
    assert finished.wait(2), 'server must observe socket closure'
    with pytest.raises(RuntimeError, match='shadow_feishu_client_closed'):
        client.request('GET', '/normal')
    assert len(calls) == 3


def test_dropped_write_is_never_replayed_but_get_has_one_bounded_retry(local_http):
    calls, count, _ = local_http
    with feishu.ShadowFeishu(None, {}, lambda state: None) as client:
        with pytest.raises(feishu.fc.FeishuError):
            client.request('POST', '/drop-write', json={'synthetic': 'already-consumed-by-server'})
        assert count['/drop-write'] == 1
        assert calls[0][3], 'server consumed body before connection failure'
        assert client.request('GET', '/drop-first') == {'ok': True}
        assert count['/drop-first'] == 2
        with pytest.raises(feishu.fc.FeishuError):
            client.request('GET', '/drop-all')
        assert count['/drop-all'] == 2
        with pytest.raises(feishu.fc.FeishuError) as error:
            client.request('GET', '/api-error')
        assert error.value.code == 99991400 and count['/api-error'] == 1


def test_adapter_closes_each_actual_connection_pool(local_http):
    calls, _, _ = local_http
    adapter = UnifiedFinanceFeishuAdapter(None)
    clients = []
    try:
        for i in range(3):
            client = adapter.client({}, lambda state: None)
            clients.append(client)
            client.request('GET', f'/client-{i}')
        assert len({r[2] for r in calls}) == 3
    finally:
        adapter.close()
    assert all(c._closed and c._http_client.is_closed for c in clients)
    adapter.close()
    with pytest.raises(RuntimeError, match='unified_finance_adapter_closed'):
        adapter.client({}, lambda state: None)


def test_index_lag_retries_same_read_but_never_a_write(local_http, monkeypatch):
    calls,count,_=local_http
    sleeps=[]
    monkeypatch.setattr(feishu.time,'sleep',sleeps.append)
    with feishu.ShadowFeishu(None,{},lambda state:None) as client:
        assert client.request('GET','/not-ready-once',params={'page_token':'same-page'})=={'ok':True}
        assert [row[1] for row in calls]==['/not-ready-once?page_token=same-page']*2
        assert sleeps==[1]
        with pytest.raises(feishu.fc.FeishuError) as error:
            client.request('GET','/not-ready-always')
        assert error.value.code==1254607 and count['/not-ready-always']==4
        assert sleeps==[1,1,2,4]
        with pytest.raises(feishu.fc.FeishuError):
            client.request('POST','/not-ready-always',json={'amount':19400})
        assert count['/not-ready-always']==5 and calls[-1][0]=='POST'
        assert sleeps==[1,1,2,4]
