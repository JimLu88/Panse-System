import { useEffect, useState } from 'react';
import { Alert, Button, Card, DatePicker, Empty, Input, Segmented, List, Modal, Select, Space, Tag, Typography, message } from 'antd';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import dayjs from 'dayjs';
import { api } from '../api/base';
import { useAuth } from '../auth/AuthProvider';

import { Link } from 'react-router-dom';
import { canAccessPerm } from '../auth/permissions';

type Sheet = { id:number; number:number };
type Item = {
  key: string; revision: number; state: 'open' | 'done' | 'dismissed' | 'waiting'; employee: string;
  day: string; nickname?: string; peer?: string; sheets: Sheet[]; sheet_check?: boolean; at: string; action: string; group: string; summary: string;
  due: string | null; order_no: string | null; order_status?: string;
};
type Report = { employee: string; day: string; messages: number; conversations: number;
  hidden: number; images: number; model: string };
type Board = { today: string; yesterday: string; through?: string; tasks: Item[]; reports: Report[] };
const path = '/api/customer-followup';
const key = ['customer-followup'];
const { Text } = Typography;
const labels = { open: '待处理', done: '已完成', dismissed: '无需跟进', waiting: '等条件到齐' };

function SheetViewer({task,sheet,close}:{task:string;sheet:Sheet;close:()=>void}) {
  const [url,setUrl]=useState('');
  const [failed,setFailed]=useState(false);
  useEffect(()=>{
    let active=true, src='';
    api.get(path+'/'+task+'/sheets/'+sheet.id,{responseType:'blob'}).then(({data})=>{
      if(active){src=URL.createObjectURL(data);setUrl(src)}
    }).catch(()=>{if(active)setFailed(true)});
    return ()=>{active=false;if(src)URL.revokeObjectURL(src)};
  },[task,sheet.id]);
  return <Modal open title={'工厂 '+sheet.number+' 单 · 实发制单图'} onCancel={close} footer={null} width={880}>
    {failed ? <Alert type="warning" message="图片不可用，请刷新待办后核对当前订单" /> :
      url ? <img src={url} alt="实发制单图" style={{width:'100%'}} /> : '正在读取制单图…'}
  </Modal>;
}

export default function CustomerFollowupPage() {
  const { user } = useAuth();
  const editable = ['admin', 'operator'].includes(user?.role ?? '');
  const [state, setState] = useState<Item['state']>('open');
  const [group, setGroup] = useState<string>();
  const [action,setAction] = useState<string>();
  const [view,setView] = useState<{task:string;sheet:Sheet}>();
  const [filter, setFilter] = useState('');
  const [mode, setMode] = useState('单日');
  const [period, setPeriod] = useState<[string,string]>();
  const [start,end] = period ?? [];
  const client = useQueryClient();
  const q = useQuery({ queryKey: [...key, 'board', user?.id, start, end], queryFn: async () => (await api.get<Board>(path, {params:{start,end}})).data,
    gcTime:0, refetchInterval: 120000 });
  const update = useMutation({
    mutationFn: ({ item, to }: { item: Item; to: Item['state'] }) =>
      api.post(path + '/' + item.key + '/state', { revision: item.revision, state: to }),
    onSuccess: () => message.success('已更新待办，订单未改动'),
    onError: () => message.error('未能更新，请确认权限或最新内容'),
    onSettled: () => client.invalidateQueries({ queryKey: key }),
  });
  const data = q.data;
  if (q.isError) return <Alert type="error" message="读取客服待办失败" action={<Button onClick={() => q.refetch()}>重试</Button>} />;
  if (!data) return <Card loading />;
  const latest = data.reports[0];
  const through = data.through ?? data.yesterday;
  const limit = dayjs(through).add(1, 'day');
  const days = period ? dayjs(end).diff(dayjs(start),'day') + 1 : 0;
  const reported = new Set(data.reports.map(r => r.day)).size;
  const staff = dayjs(through).day() === 6 ? 'tb697331180593' : '鹭鸶';
  const missing = period ? days - reported : Number(!data.reports.some(r => r.day === through && r.employee === staff));
  const noReport = !!missing && !latest;
  const scoped = data.tasks.filter(x => (!group || x.group === group)
    && [x.nickname||'', x.employee, x.action, x.summary, x.order_no || ''].join(' ').toLowerCase().includes(filter.trim().toLowerCase()));
  const items = scoped.filter(x=>!action || x.action===action);
  const rows = items.filter(x => x.state === state).sort((a,b) =>
    (a.due || '9999').localeCompare(b.due || '9999') || a.day.localeCompare(b.day));
  const options = (values: string[]) => Array.from(new Set(values)).map(value => ({ label: value, value }));
  return <Space direction="vertical" size={14} style={{ width: '100%', maxWidth: 1180 }}>
    <Space wrap>
      <Tag color="cyan">23:30 整理 · 次日 10:00 制单图群提醒</Tag>
      <a href="https://myseller.taobao.com/home.htm/app-customer-service/toolpage/Message" target="_blank" rel="noreferrer">千牛历史查询</a>
      <Button loading={q.isFetching} onClick={() => q.refetch()}>刷新</Button>
    </Space>
    {missing > 0 && <Alert type="warning" showIcon message={period
      ? (days === 1 ? start + ' 尚未生成日报' : '已生成 ' + reported + ' 天日报，另有 ' + missing + ' 天尚未生成')
      : through + ' ' + staff + ' 的日报尚未收到'} />}
    {latest && <Text type="secondary">{days > 1 ? '已整理 ' + reported + ' 天' :
      latest.day + '　' + latest.employee + '　' + latest.conversations + ' 个会话 · ' + latest.messages + ' 条消息'}</Text>}
    <Space wrap>
      <Segmented options={['单日','区间']} value={mode} onChange={value => { setMode(String(value)); setPeriod(undefined); }} />
      {mode === '单日'
        ? <DatePicker placeholder="全部日期" value={start ? dayjs(start) : null} showToday={false}
            disabledDate={d=>!d.isBefore(limit,'day')}
            onChange={d=>setPeriod(d ? [d.format('YYYY-MM-DD'),d.format('YYYY-MM-DD')] : undefined)} />
        : <DatePicker.RangePicker placeholder={['开始日期','结束日期']} value={period ? [dayjs(start),dayjs(end)] : null}
            disabledDate={d=>!d.isBefore(limit,'day')}
            onChange={dates=>setPeriod(dates?.[0] && dates[1] ? [dates[0].format('YYYY-MM-DD'),dates[1].format('YYYY-MM-DD')] : undefined)} />}
      <Select aria-label="处理类型" allowClear style={{width:170}} value={action} onChange={setAction} placeholder="全部处理类型"
        options={options(data.tasks.map(x=>x.action)).map(({value})=>({value,label:value+' ('+scoped.filter(x=>x.action===value && x.state===state).length+')'}))} />
      <Select allowClear style={{ width: 122 }} value={group} onChange={setGroup} placeholder="全部建议组" options={options(data.tasks.map(x => x.group))} />
      <Input.Search allowClear style={{ width: 280 }} placeholder="客户昵称、客服、订单号或事项" value={filter} onChange={e => setFilter(e.target.value)} />
    </Space>
    <Space wrap>{(Object.keys(labels) as Item['state'][]).map(s =>
      <Button key={s} type={state === s ? 'primary' : 'default'} onClick={() => setState(s)}>{labels[s]} {items.filter(x => x.state === s).length}</Button>)}</Space>
    <List dataSource={rows} pagination={rows.length > 15 ? { pageSize: 15, showSizeChanger: false } : false}
      locale={{ emptyText: <Empty description={noReport ? '所选日期暂无日报' : '当前筛选没有事项'} /> }}
      renderItem={item => <Card key={item.key} size="small" style={{ marginBottom: 10 }}>
        <Space direction="vertical" style={{ width: '100%' }}>
          <Space wrap><Text strong>{item.nickname && item.peer && canAccessPerm(user,'customer-history')
            ? <Link to="/customer-history" state={{nickname:item.nickname,peer:item.peer}}>{item.nickname}</Link>
            : item.nickname || '昵称待核'}</Text><Tag color="blue">{item.action}</Tag>
            <Tag>{item.group}</Tag>
            {item.order_no ? <Text copyable>{item.order_no}</Text> : null}
            {item.due && <Tag color={state === 'open' && item.due <= data.today ? 'volcano' : 'default'}>跟进日 {item.due}</Tag>}
          </Space>
          <Text>{item.summary}</Text>
          {item.sheet_check && <Tag color="orange">请核对订单与制单图</Tag>}
          {!!item.sheets?.length && <Space wrap><Text type="secondary">备注</Text>
            {item.sheets.map(sheet=><Button key={sheet.id} size="small" onClick={()=>setView({task:item.key,sheet})}>工厂 {sheet.number} 单 · 查看制单图</Button>)}</Space>}
          <Space wrap><Text type="secondary">{item.employee} · {item.day} {item.at}</Text>
            {editable && (state === 'open' ? <>
              <Button size="small" type="primary" disabled={update.isPending} onClick={() => update.mutate({ item, to: 'done' })}>已完成</Button>
              <Button size="small" disabled={update.isPending} onClick={() => update.mutate({ item, to: 'dismissed' })}>无需跟进</Button>
            </> : <Button size="small" disabled={update.isPending} onClick={() => update.mutate({ item, to: 'open' })}>恢复待办</Button>)}
          </Space>
        </Space>
      </Card>} />
    {view && <SheetViewer key={view.sheet.id} {...view} close={()=>setView(undefined)} />}
  </Space>;
}
