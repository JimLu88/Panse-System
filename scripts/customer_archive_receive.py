"""Local-only receipt for browser history review. No access to Qianniu client or Feishu."""
from http.server import BaseHTTPRequestHandler,HTTPServer
from pathlib import Path
from datetime import date
import json, base64, io, secrets, time, re, urllib.parse, sys
from PIL import Image
from customer_archive import Archive, daily
root=Path('D:/AI/智能客服/本地数据/客服待办预览')
def save(data):
    day=date.fromisoformat(data['day']).isoformat()
    staff=data['staff']
    assert re.fullmatch(r'[\w-]{1,40}',staff)
    records=data['rows']
    daily(Archive(),data,data)
    assert 0<len(records)<=3000 and len({r['name'] for r in records})==len(records)
    shots=data.get('shots',[])
    assert len(shots)<=150
    clean=[]
    for r in records:
        assert 0<len(r['name'])<100 and isinstance(r['end'],bool)
        assert all(type(r[k])==int and r[k]>=0 for k in ('total','unknown','image'))
        assert r['total']>=r['unknown']+r['image']
        clean.append({k:r[k] for k in ('name','end','total','unknown','image')})
    screens=[]
    for s in shots:
        b=base64.b64decode(s,validate=True)
        with Image.open(io.BytesIO(b)) as im:
            assert im.format=='JPEG' and 50<im.width<1000 and im.height<=5000
            im.verify()
        screens.append(b)
    target=root/(day+'-'+staff)
    history=target/'history.json'
    obj={k:data[k] for k in ('day','staff','rows','archive')}
    if target.exists():
        inv=json.loads((target/'inventory.json').read_bytes())
        daily(Archive(),obj,inv)
        if history.exists():
            if json.loads(history.read_bytes())!=obj:
                raise ValueError('existing archive differs')
        else:
            with history.open('x',encoding='utf8') as f:
                json.dump(obj,f,ensure_ascii=False)
        return '已核对原名单并保存聊天记录'
    if not screens: raise ValueError('missing screenshots')
    target.mkdir(exist_ok=False)
    for i,b in enumerate(screens,1):
        (target/f'名单{i}.jpg').write_bytes(b)
    (target/'inventory.json').write_text(json.dumps(dict(day=day,staff=staff,rows=clean,screens=len(screens)),ensure_ascii=False,indent=2),encoding='utf8')
    history.write_text(json.dumps(obj,ensure_ascii=False),encoding='utf8')
    return f'已保存 {len(clean)} 位，{sum(r["total"] for r in clean)} 条，名单截图 {len(screens)} 张'
class Local(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def reply(self,s,status=200):
        self.send_response(status)
        self.send_header('Content-Type','text/html;charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Security-Policy',"default-src 'none';form-action 'self';frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(s.encode())
    def do_GET(self):
        if self.path!=path: return self.reply('not found',404)
        self.reply('<title>客服待办预览</title><h1>历史查询名单导入</h1><p>仅保存在本机，接收日期、员工、名单、消息计数和名单截图，含聊天原文，禁止外发。</p><form method="post"><label>名单资料<textarea name="data"></textarea></label><button>保存本地名单</button></form>')
    def do_POST(self):
        if self.path!=path or self.headers.get("Origin")!=origin or not 0<int(self.headers.get('Content-Length',0))<30000000:return self.reply('refused',403)
        try:
            d=urllib.parse.parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())['data'][0]
            status=save(json.loads(d))
        except Exception as e:return self.reply('未保存 '+type(e).__name__,400)
        self.server.done=True
        self.reply(status)
if __name__=='__main__':
    with HTTPServer(('127.0.0.1',0),Local) as server:
        origin=f'http://127.0.0.1:{server.server_port}'
        path='/roster-'+secrets.token_hex(12)
        print(origin+path,flush=True)
        server.timeout=2
        until=time.monotonic()+180
        while time.monotonic()<until and not getattr(server,'done',False):server.handle_request()
