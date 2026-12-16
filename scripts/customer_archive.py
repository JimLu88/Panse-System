"""Read private exports locally. Use --publish only after ERP migration, over SSH stdin.
No credentials, order writes, clients, external AI, messages or public shares.
"""
from collections import Counter, defaultdict
import argparse
import base64
import csv
from datetime import date, datetime, timezone, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import subprocess

MAIN = "tb697331180593"
CLOCK = re.compile(r'(?<!\d)(20\d\d[-/]\d{1,2}[-/]\d{1,2})\s*((?:(?<=\s)\d|\d{2}):\d{2}:\d{2})(?!\d)')
NUMBER = re.compile(r'(?<!\d)[1-9]\d{15,21}(?!\d)')
LABEL = re.compile(r'(?:订单号|订单编号|主单号|订单号码|交易订单号)\s*[:：]?\s*$')
SH = timezone(timedelta(hours=8))


def digest(s):
    return sha256(s.encode()).hexdigest()


def shift(day):
    return MAIN if date.fromisoformat(day).weekday()==5 else '鹭鸶'


def clock(s):
    # OCR usually retains a two-digit hour but drops the separating space.
    if not s:
        return None, ''
    m = CLOCK.fullmatch(str(s).strip())
    if not m:
        return None, ''
    try:
        d = datetime.strptime(m[1].replace('/','-'),'%Y-%m-%d').date()
        t = datetime.strptime(m[2],'%H:%M:%S').time()
        if d > datetime.now(SH).date() or d.year < 2010:
            return None, ''
        return str(d), t.isoformat()
    except ValueError:
        return None, ''


def kind(body):
    b=body.strip()
    if not b:
        return '时间与界面标记'
    if re.fullmatch(r'(?:已读|未读|更多|推荐|进入店铺|发送|商品详情页|当前用户来自|点击恢复|去处理|取消本条翻译|已失效|已选|已撤回)',b):
        return '界面提示'
    if re.fullmatch(r'(?:嗯+|好的?|谢谢|谢谢您|收到|不客气|您好|你好|明白|再见|好哒|OK|亲)[啊呀呢哦~～。！!，、]*',b,re.I):
        return '简短回应'
    if re.fullmatch(r'(?:https?://\S+|\[链接\])',b):
        return '链接'
    if len(b)<220 and not re.search(r'\d|改成|确认|发货|退款|报价|尺寸',b) and re.match(
            r'^(?:欢迎光临|欢迎您光临|Hi，我是畔色|您好，麻烦您描述|专注实木，诚实选料|亲亲很抱歉，目前人工客服不在线|客服工作时间为)',b):
        return '固定话术'
    return ''


def encode(x):
    return json.dumps(x,ensure_ascii=False,separators=(',',':'))


class Archive:
    def __init__(self):
        self.rows=[]
        self.refs=set()
        self.counts=Counter()
        self.names={}
        self.seen={}
        self.duplicates=0

    def add(self, source, name, speaker, when, body, raw=None, namespace='431991266', certain=True):
        name=name.strip()
        if not name or not isinstance(body,str) or speaker not in ('客户','客服','助手','方向待核'):
            raise ValueError('missing identity or invalid line')
        raw=raw if raw is not None else body
        if '\0' in raw+name+body:
            raise ValueError('unsupported source encoding')
        peer=digest(namespace+'|'+name)
        self.names[peer]=name
        day,at=clock(when)
        if namespace=='431991266':
            for m in NUMBER.finditer(body):
                if re.search(r'https?://\S*$',body[:m.start()]):
                    continue
                prefix=body[:m.start()]
                label=(certain and LABEL.search(prefix)) or re.search(r'当前用户来自\s*订单\s*[:：]?\s*$',prefix)
                self.refs.add((peer,m[0],'label' if label else 'mention'))
        # Keep repetitions in a conversation. Merge only exact cross-export copies, with provenance.
        key=(peer,day,at,speaker,body)
        if day and body and key in self.seen and self.seen[key]['source']!=source:
            match=self.seen[key]
            if raw==match['original'] and source not in match['copies']:
                match['copies'].append(source)
                self.duplicates+=1
                return
        self.counts[source]+=1
        row=dict(source=source,seq=self.counts[source],peer=peer,day=day,clock=at,
                 speaker=speaker,body=body,original=raw,label=kind(body),copies=[])
        self.rows.append(row)
        if day and body:
            self.seen[key]=row

    def finalize(self):
        for r in self.rows:
            copies=r.pop('copies')
            if copies:
                r['original']+='\n〔同文另见 '+'、'.join(copies)+'〕'
            r['digest']=digest(encode(r))
        return dict(customers=len(self.names), records=len(self.rows), dated=sum(bool(x['day']) for x in self.rows),
                    speakers=dict(Counter(x['speaker'] for x in self.rows)), sources=dict(self.counts),
                    references=len(self.refs), duplicate_copies=self.duplicates,
                    folded=sum(bool(x['label']) for x in self.rows))


def read(path):
    return json.loads(path.read_bytes())


def daily(a, packet, inventory):
    from customer_followup_packet import last_shift_day
    day,staff=packet['day'],packet['staff']
    rows=packet['rows']
    if (shift(day)!=staff or date.fromisoformat(day)>last_shift_day() or
        any(inventory[k]!=packet[k] for k in ['day','staff','rows']) or
        len(rows)!=len(packet['archive']) or len({x['name'].strip() for x in rows})!=len(rows)
        or (not rows and not packet.get('confirmed_empty'))):
        raise ValueError('shift or roster mismatch')
    for person,lines in zip(rows,packet['archive']):
        name=person['name']
        if person['end'] is not True or not lines or len(lines)!=person['total']:
            raise ValueError('incomplete conversation')
        for m in lines:
            author=m['author']
            when=day+' '+m['at']
            if m['date']!=day or clock(when)[0]!=day:
                raise ValueError('wrong timestamp')
            role=('客户' if author==name else '客服' if author==MAIN or author.startswith(MAIN+':')
                  else '助手' if author=='服务助手' else None)
            if not role:
                raise ValueError('unverified speaker')
            a.add(day+' · '+staff,name,role,when,m['text'] or ('[图片]' if m['image'] else '[无文字]'),encode(m))


def excel(a, root):
    source=read(root/'qa-clean-review-20261121/parsed.json')
    old=source['sources'][0]
    if sha256(Path(old[1]).read_bytes()).hexdigest()!=old[3]:
        raise ValueError('archive workbook changed')
    segments=read(root/'qa-classification-20261121/raw_segments.json')
    by_segment=defaultdict(list)
    for m in source['messages']:
        by_segment[m['segment']].append(m)
    codes={}
    for i,segment in enumerate(segments,1):
        nick=segment['customer']
        code=codes.setdefault(nick,'C%04d'%(len(codes)+1))
        raw=dict(segment['lines'])
        groups=by_segment['SEG%04d'%i]
        cursor=0
        for j,m in enumerate(groups):
            if code!=m['customer'] or not all(x['row'] in raw for x in m['lines']):
                raise ValueError('unsafe segment mapping')
            last=m['lines'][-1]['row']
            begin=cursor
            while cursor<len(raw) and (j==len(groups)-1 or segment['lines'][cursor][0]<=last):
                cursor+=1
            original='\n'.join(x[1] for x in segment['lines'][begin:cursor])
            body='\n'.join(x['text'] for x in m['lines'])
            a.add('旧客服 · 原表',nick,{'客服':'客服','买家':'客户','未知':'方向待核'}[m['role']],m['time'],body,original)
        if cursor<len(raw):
            a.add('旧客服 · 原表',nick,'方向待核','', '\n'.join(x[1] for x in segment['lines'][cursor:]))


def ocr(a,folder):
    with (folder/'chat_history_raw.csv').open(encoding='utf-8-sig',newline='') as f:
        records=list(csv.reader(f))[1:]
    seen={(n,t) for n,t,_ in records}
    # Each header starts a new unit. A bare clock resets direction unless an adjacent sender identifies it.
    def direction(text,nick):
        t=text.strip()
        if t==nick or ('-->' in t and t.split('-->')[0].strip()==nick):
            return '客户'
        if re.fullmatch(r'(?:t?b697331180593(?:[:：]\S{1,15})?|畔色木作)',t,re.I):
            return '客服'
        return '方向待核'
    def flush():
        if raw:
            a.add('11月 · 截图识别',person,role,stamp,'\n'.join(content),'\n'.join(raw))
    person=stamp=''
    raw,content=[],[]
    role='方向待核'
    for i,(n,text,_) in enumerate(records):
        t=text.strip()
        m=CLOCK.search(t)
        prefix=t[:m.start()].strip() if m else t
        split_header=not m and (direction(t,n)!='方向待核' or '-->' in t) and i+1<len(records) and records[i+1][0]==n and CLOCK.fullmatch(records[i+1][1].strip())
        header=m and m.end()==len(t) and (not prefix or direction(prefix,n)!='方向待核' or '-->' in prefix or (len(prefix)<35 and not re.search('时间|付款|下单|创建|交易|订单|发货',prefix)))
        if n!=person or split_header or header or len(raw)>=60:
            if header and not prefix and len(raw)==1 and not content and not stamp and person==n:
                stamp=m[0]
                raw.append(text)
                continue
            flush()
            person=n
            raw,content=[],[]
            role=direction(prefix,n) if split_header or header else '方向待核'
            stamp=m[0] if header else ''
        raw.append(text)
        if not header and not split_header:
            content.append(text)
    flush()
    with (folder/'chat_history_pages.jsonl').open(encoding='utf-8-sig') as f:
        for line in f:
            item=json.loads(line)
            for t in item['lines']:
                entry=(item['customer'],t)
                if entry not in seen:
                    seen.add(entry)
                    a.add('11月 · 截图补行',entry[0],'方向待核','',t,certain=False)


def qa(a,root):
    old=read(Path.home()/'outputs/chat-qa-20260728/processed_chat_qa.json')
    for x in old['pairs']:
        for role,when,body in [('客户','问题时间','客户问题'),('客服','回答时间','客服回答')]:
            a.add('7月 · 整理稿',x['客户昵称'],role if x['配对置信度']!='低' else '方向待核',
                  x[when],x[body],raw=role+'（旧稿配对置信度'+x['配对置信度']+'）\n'+x[body],certain=False)
    for x in old['unmatched']:
        a.add('7月 · 未配对',x['客户昵称'],'客户',x['问题时间'],x['客户内容'],certain=False)
    for x in read(root/'qa-classification-20261121/input.json'):
        for k,role in [('q','客户'),('a','客服')]:
            body=str(x[k])
            if body.startswith('【') or '【未回复】' in body:
                role='方向待核'
            a.add('11月 · 问答摘录',x['customer'],role,x['time'] if k=='q' else '',body,certain=False)


def local_db(a):
    # Old client installation is a distinct account. Never join it to Taobao store orders.
    known=set()
    for sub in ['local-data','local-data-v02018-candidate']:
        path=Path('E:/AI/千牛AI客服')/sub/'panse.sqlite3'
        with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as db:
            for sql,role in [
                ("select shop,buyer,source_id,created,body from messages join conversations using(scope) order by n",'客户'),
                ("select account,buyer,message_id,platform_time,body from review_seller_messages order by platform_time,message_id",'客服')]:
                for shop,nick,key,t,body in db.execute(sql):
                    identity=(shop,nick,role,key,body)
                    if identity in known:
                        continue
                    known.add(identity)
                    when=datetime.fromtimestamp(t,SH).strftime('%Y-%m-%d %H:%M:%S') if t else ''
                    a.add('独立客服端 · '+shop,nick,role,when,body,namespace='client:'+shop)
    dbfile=Path('D:/AI/智能客服/客服相关/千牛AI客服/qn_ai.db')
    with sqlite3.connect(dbfile.as_uri()+'?mode=ro',uri=True) as db:
        for t,n,body,s in db.execute('select ts,nick,content,is_shop from messages order by id'):
            a.add('旧采集器',n,'客服' if s else '客户',t,body,namespace='legacy-client')


def collect(folder):
    a=Archive()
    if folder:
        daily(a,read(folder/'history.json'),read(folder/'inventory.json'))
    else:
        root=Path('D:/AI/智能客服')
        excel(a,root/'outputs')
        ocr(a,root/'客服相关/聊天记录/客服聊天输出')
        qa(a,root/'outputs')
        local_db(a)
    return a


SSH=['ssh','-o','BatchMode=yes','-o','ConnectTimeout=15','-i',str(Path.home()/'.ssh/panse_nas'),
     '-p','2222','15068803006@DS923plus']
PSQL='sudo -n /usr/local/bin/docker exec -i panse-system-db-1 psql -X -q -At -v ON_ERROR_STOP=1 -U panse -d panse_erp'


def copy_lines(table, values):
    yield 'COPY '+table+' FROM STDIN;'
    for obj in values:
        yield base64.b64encode(encode(obj).encode()).decode('ascii')
    yield r'\.'


def sql_batch(rows, names, refs, source):
    # Nothing from the conversation is ever interpolated as SQL or a psql meta-command.
    yield """BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='90s';
SELECT pg_advisory_xact_lock(431991266,166);
CREATE TEMP TABLE incoming(payload text) ON COMMIT DROP;
CREATE TEMP TABLE people(payload text) ON COMMIT DROP;
CREATE TEMP TABLE numbers(payload text) ON COMMIT DROP;"""
    for table,items in [('incoming',rows),('people',names),('numbers',refs)]:
        yield from copy_lines(table,items)
    yield """CREATE TEMP VIEW persons AS SELECT j->>0 peer,j->>1 nickname FROM
        (SELECT convert_from(decode(payload,'base64'),'UTF8')::jsonb j FROM people) p;
CREATE TEMP VIEW links AS SELECT j->>0 peer,j->>1 number,j->>2 evidence FROM
        (SELECT convert_from(decode(payload,'base64'),'UTF8')::jsonb j FROM numbers) r;
CREATE TEMP TABLE batch ON COMMIT DROP AS SELECT (jsonb_populate_record(NULL::chat_messages,
       convert_from(decode(payload,'base64'),'UTF8')::jsonb)).* FROM incoming;
INSERT INTO chat_customers SELECT * FROM persons ON CONFLICT DO NOTHING;
INSERT INTO chat_order_refs SELECT * FROM links ON CONFLICT DO NOTHING;
WITH added AS (INSERT INTO chat_messages SELECT * FROM batch ON CONFLICT DO NOTHING RETURNING 1)
SELECT count(*) FROM added;
DO $$ BEGIN
IF EXISTS(SELECT * FROM batch EXCEPT SELECT c.* FROM chat_messages c JOIN batch b USING(source,seq))
OR EXISTS(SELECT * FROM persons EXCEPT SELECT * FROM chat_customers)
OR EXISTS(SELECT * FROM links EXCEPT SELECT * FROM chat_order_refs) THEN
 RAISE EXCEPTION 'source mismatch'; END IF;
END $$;
COMMIT;"""


def run_sql(lines):
    result=subprocess.run(SSH+[PSQL],input=('\n'.join(lines)+'\n').encode(),capture_output=True,timeout=240,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        error=result.stderr.decode('utf8','replace')
        raise RuntimeError('archive rejected: '+next((s for s in ('source mismatch','lock timeout','statement timeout',
                        'permission denied','does not exist','invalid input','Connection refused') if s in error),'check connection or schema'))
    return result.stdout.decode('utf8').strip()


def publish(a):
    if not a.rows:
        return dict(inserted=0,verified=0)
    by_source=defaultdict(list)
    for row in a.rows:
        by_source[row['source']].append(row)
    # Refuse a changed/truncated export before any insert. Compare the ordered private digests.
    preflight=run_sql(["SELECT json_build_array(source, count(*), max(seq), md5(string_agg(digest,'' ORDER BY seq))) FROM chat_messages GROUP BY source;"])
    from hashlib import md5
    for line in preflight.splitlines():
        src,n,end,signature=json.loads(line)
        if src not in by_source:
            continue
        rows=by_source[src]
        if end!=n or n>len(rows) or signature!=md5(''.join(x['digest'] for x in rows[:n]).encode()).hexdigest():
            raise ValueError('source has changed, preserve the earlier import')
    inserted=0
    for source,records in by_source.items():
        for offset in range(0,len(records),8000):
            batch=records[offset:offset+8000]
            keys={row["peer"] for row in batch}
            result=run_sql(sql_batch(batch,[(p,a.names[p]) for p in keys],
                                      sorted(t for t in a.refs if t[0] in keys),source))
            inserted+=int(result.splitlines()[-1])
    # Check committed results from a different session, including historical rows.
    existing={src:(n,h) for src,n,h in map(json.loads,run_sql(["SELECT json_build_array(source,count(*),md5(string_agg(digest,'' ORDER BY seq))) FROM chat_messages GROUP BY source;"]).splitlines())}
    for src,rows in by_source.items():
        if existing.get(src)!=(len(rows),md5(''.join(x['digest'] for x in rows).encode()).hexdigest()):
            raise RuntimeError('incomplete readback')
    return dict(inserted=inserted,verified=len(a.rows))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--history',action='store_true')
    group.add_argument('--daily',type=Path)
    parser.add_argument('--publish',action='store_true')
    args=parser.parse_args()
    archive=collect(args.daily)
    report=archive.finalize()
    if args.publish:
        report.update(publish(archive))
    print(encode(report))
