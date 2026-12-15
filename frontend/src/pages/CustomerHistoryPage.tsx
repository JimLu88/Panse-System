import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Alert, Button, Card, Empty, Input, Pagination, Select, Space, Spin, Switch, Tag } from 'antd';
import { Link, useLocation } from 'react-router-dom';
import { api } from '../api/base';
import { useAuth } from '../auth/AuthProvider';
import { foldedMessage } from './customerHistoryDisplay';
import './customerHistory.css';

type Person = {peer:string; nickname:string; last:string|null; count:number};
type Line = {day:string|null; at:string; speaker:string; text:string; label:string; raw?:string; source:string; seq:number};
type Ref = {number:string; reason:string; matched:boolean; day:string; product:string; name?:string; address?:string};
type List = {customers:Person[]; total:number; messages:number};
type History = {contacts:{day:string;value:string}[]; messages:Line[]; sources:Record<string,number>; orders:Ref[]; total:number};
const empty = {nickname:'',number:'',start:'',end:'',keyword:''};
const path = '/api/customer-history/';
const failure = <Alert type="error" message="档案读取失败，请检查日期和权限后重试" />;
function mark(text:string, keyword:string) {
  if (!keyword) return text;
  const at = text.toLowerCase().indexOf(keyword.toLowerCase());
  return at < 0 ? text : <>{text.slice(0,at)}<mark>{text.slice(at,at+keyword.length)}</mark>{text.slice(at+keyword.length)}</>;
}
function Transcript({person, filters, uid}:{person:Person; filters:typeof empty; uid:number|undefined}) {
  const [source, setSource] = useState('');
  const [reveal, setReveal] = useState(false);
  const [page, setPage] = useState(1);
  const [context,setContext] = useState(false);
  const params = {...filters, keyword:context?'':filters.keyword, peer:person.peer, source, page, reveal};
  const {data,isError} = useQuery({queryKey:['chat-detail',uid,params],gcTime:0,retry:false,
    queryFn:async()=> (await api.post<History>(path+'messages',params)).data});
  return <section className="ch-detail">
    <header><strong>{person.nickname}</strong><Space wrap>
      <Switch checked={reveal} onChange={setReveal} size="small" />查看原始资料
    </Space></header>
    {isError ? failure : !data ? <Spin /> : <>
      <Space wrap style={{padding:'10px 14px'}}>
        <Select style={{minWidth:190}} value={source} onChange={v=>{setSource(v);setPage(1)}} options={[
          {label:'全部来源',value:''},...Object.entries(data.sources).map(([value,n])=>({value,label:value+' · '+n}))]} />
        {filters.keyword && <Button onClick={()=>{setContext(!context);setSource('');setPage(1)}}>{context?'只看匹配内容':'查看同一时段对话'}</Button>}
        <span>{data.total} 条记录 · 本页按时间正序</span>
      </Space>
      {reveal && data.contacts.length>0 && <details className="ch-orders"><summary>聊天中提到的收货资料（仅供核对，不更改订单）</summary>
        {data.contacts.map(x=><div key={x.value}>{x.day||'日期未标'}　{x.value}</div>)}</details>}
      {data.orders.length>0 && <div className="ch-orders">{data.orders.map(o=><div key={o.number}>
        {o.matched ? <><Link to={'/orders?q='+o.number} target="_blank" rel="noreferrer">{o.number} ↗</Link>　{o.day} {o.product}
          <div>收货人　{o.name||'未登记'}　　地址　{o.address||'未登记'}</div></> : <>{o.number}　{o.reason}</>}
      </div>)}</div>}
      <div className="ch-body" key={source+page+context}>{data.messages.map((m,i)=>{
        const side=m.speaker==='客户'?'buyer':['客服','助手'].includes(m.speaker)?'seller':'unknown';
        const fold = foldedMessage(m.text);
        const body = <>{mark(m.text || '［无文字］', filters.keyword)}
          {reveal && m.raw && m.raw!==m.text && <details><summary>原始记录</summary>{m.raw}</details>}</>;
        return <div key={m.source+":"+m.seq}>
          {(!i||m.day!==data.messages[i-1].day) && <div className="ch-date">{m.day||'原件未标日期'}</div>}
          <div className={'ch-msg '+side}>
            <small>{m.speaker==='客服'?'我方客服':m.speaker}　{m.at} · {m.source}</small>
            {fold && !filters.keyword ? <details><summary>{fold}</summary>{body}</details> : <article>{body}</article>}
          </div>
        </div>;
      })}{!data.messages.length && <Empty description="没有匹配的对话" />}</div>
      <Pagination size="small" current={page} pageSize={80} total={data.total} showSizeChanger={false} onChange={setPage}
        showTotal={()=>'第 1 页为最近记录'} />
    </>}
  </section>;
}
export default function CustomerHistoryPage(){
  const {user}=useAuth();
  const fromTask=useLocation().state;
  const initial={...empty,nickname:fromTask?.nickname||''};
  const [draft,setDraft]=useState(initial);
  const [values,setValues]=useState(initial);
  const [peer,setPeer]=useState(fromTask?.peer||'');
  const [page,setPage]=useState(1);
  const filters = {...values,start:values.start||undefined,end:values.end||undefined};
  const {data,isError}=useQuery({queryKey:['chat-customers',user?.id,filters,page],gcTime:0,retry:false,
    queryFn:async()=> (await api.post<List>(path+'search',{...filters,page})).data});
  const person=peer ? data?.customers.find(c=>c.peer===peer) : data?.customers[0];
  const run=(f:typeof empty)=>{setValues(f);setPeer('');setPage(1)};
  const field=(k:keyof typeof empty,name:string,type='text')=><Input aria-label={name} placeholder={name} type={type}
    style={{width:type==='date'?150:185}} maxLength={k==='number'?24:180} allowClear value={draft[k]}
    onChange={e=>setDraft({...draft,[k]:e.target.value})} />;
  return <div className="ch-archive">
    <form onSubmit={e=>{e.preventDefault();run(draft)}}><Space wrap>
      {field('nickname','客户昵称')}{field('number','完整订单号')}{field('keyword','聊天关键词')}
      {field('start','起始日期','date')}至{field('end','结束日期','date')}
      <Button htmlType="submit" type="primary">查询</Button><Button onClick={()=>{setDraft(empty);run(empty)}}>重置</Button>
    </Space></form>
    <p><Tag color="cyan">仅内部查阅</Tag>客户在左，我方在右。旧资料可能有重叠，未标日期的记录仅在不限日期时显示。仅按本店单号关联收货资料。</p>
    {isError?failure:!data?<Card loading/>:!person?<Empty description="没有匹配的客户"/>:
      <div className="ch-grid"><aside>
        <header>{data.total.toLocaleString()} 个档案 · {data.messages.toLocaleString()} 条记录</header>
        <div className="ch-list">{data.customers.map(c=><button type="button" key={c.peer} className={c.peer===person.peer?'selected':''} onClick={()=>setPeer(c.peer)}>
          <b>{c.nickname}</b><small>{c.last||'日期待核'}　{c.count} 条</small></button>)}</div>
        <Pagination simple current={page} pageSize={25} total={data.total} showSizeChanger={false} onChange={v=>{setPeer('');setPage(v)}} />
      </aside><Transcript key={person.peer+JSON.stringify(filters)} uid={user?.id} person={person} filters={filters as typeof empty} /></div>}
  </div>;
}
