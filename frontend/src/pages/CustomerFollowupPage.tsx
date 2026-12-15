import { useState } from 'react';
import { Alert, Button, Card, Empty, Input, List, Select, Space, Tag, Typography, message } from 'antd';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from '../api/base';
import { useAuth } from '../auth/AuthProvider';

type Item = {
  key: string; revision: number; state: 'open' | 'done' | 'dismissed'; employee: string;
  day: string; alias: string; at: string; action: string; group: string; summary: string;
  due: string | null; outcome?: string; order_no: string | null; order_status?: string;
  last_update: { actor: string };
};
type Report = { employee: string; day: string; messages: number; conversations: number;
  hidden: number; images: number; model: string };
type Board = { today: string; yesterday: string; tasks: Item[]; reports: Report[] };
const path = '/api/customer-followup';
const key = ['customer-followup'];
const { Text, Title } = Typography;
const labels = { open: '待处理', done: '已完成', dismissed: '无需跟进' };

export default function CustomerFollowupPage() {
  const { user } = useAuth();
  const editable = ['admin', 'operator'].includes(user?.role ?? '');
  const [state, setState] = useState<Item['state']>('open');
  const [group, setGroup] = useState<string>();
  const [filter, setFilter] = useState('');
  const [day, setDay] = useState<string>();
  const client = useQueryClient();
  const q = useQuery({ queryKey: [...key, 'board', user?.id], queryFn: async () => (await api.get<Board>(path)).data,
    refetchInterval: 120000 });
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
  const selected = day ? data.reports.filter(r => r.day === day) : data.reports.filter(r => r.day === latest?.day);
  const staff = new Date(data.yesterday+'T00:00:00Z').getUTCDay() === 6 ? 'tb697331180593' : '鹭鸶';
  const missing = !data.reports.some(r => r.day === data.yesterday && r.employee === staff);
  const items = data.tasks.filter(x => (!day || x.day === day) && (!group || x.group === group)
    && [x.alias, x.employee, x.action, x.summary, x.order_no || ''].join(' ').toLowerCase().includes(filter.trim().toLowerCase()));
  const rows = items.filter(x => x.state === state).sort((a,b) =>
    (a.due || '9999').localeCompare(b.due || '9999') || a.day.localeCompare(b.day));
  const options = (values: string[]) => Array.from(new Set(values)).map(value => ({ label: value, value }));
  return <Space direction="vertical" size={14} style={{ width: '100%', maxWidth: 1180 }}>
    <Space wrap><Title level={3} style={{ margin: 0 }}>客服待办</Title>
      <Tag color="cyan">仅 ERP 内部提醒</Tag>
      <a href="https://myseller.taobao.com/home.htm/app-customer-service/toolpage/Message" target="_blank" rel="noreferrer">千牛历史查询</a>
      <Button loading={q.isFetching} onClick={() => q.refetch()}>刷新</Button>
    </Space>
    {missing && <Alert type="warning" showIcon message={data.yesterday + ' ' + staff + '的日报尚未收到，不能判断当天没有待办。'} />}
    {selected.map(r => <Card key={r.day + r.employee} size="small">
      <Space wrap><Text strong>{r.day}　{r.employee}</Text><Text>{r.conversations} 个会话 · {r.messages} 条消息</Text>
        <Text type="secondary">图片 {r.images} 条 · 网页无法展示 {r.hidden} 条 · 分派建议来自 {r.model}</Text></Space>
    </Card>)}
    <Text type="secondary">按客服、日期、时间和昵称前缀回查原话。未关联有效订单的客户只列明确待办。已关联表示订单号核对通过，不代表已核图。完成或忽略只改变待办状态。</Text>
    <Space wrap>
      <Select allowClear style={{ width: 160 }} value={day} onChange={setDay} placeholder="全部日期（含往日）" options={options(data.reports.map(r => r.day))} />
      <Select allowClear style={{ width: 122 }} value={group} onChange={setGroup} placeholder="全部建议组" options={options(data.tasks.map(x => x.group))} />
      <Input.Search allowClear style={{ width: 280 }} placeholder="客户代号、客服、订单号或事项" value={filter} onChange={e => setFilter(e.target.value)} />
    </Space>
    <Space wrap>{(Object.keys(labels) as Item['state'][]).map(s =>
      <Button key={s} type={state === s ? 'primary' : 'default'} onClick={() => setState(s)}>{labels[s]} {items.filter(x => x.state === s).length}</Button>)}</Space>
    <List dataSource={rows} pagination={rows.length > 15 ? { pageSize: 15, showSizeChanger: false } : false}
      locale={{ emptyText: <Empty description={missing && !latest ? '等待日报' : '当前筛选没有事项'} /> }}
      renderItem={item => <Card key={item.key} size="small" style={{ marginBottom: 10 }}>
        <Space direction="vertical" style={{ width: '100%' }}>
          <Space wrap><Text strong>{item.alias}</Text><Tag color="blue">{item.action}</Tag>
            <Tag>建议由{item.group}处理</Tag>
            {item.order_no ? <Text copyable>{item.order_no}</Text> : <Text type="secondary">未关联有效订单</Text>}
            {item.due && <Tag color={state === 'open' && item.due <= data.today ? 'volcano' : 'default'}>跟进日 {item.due}</Tag>}
          </Space>
          <Text>{item.summary}</Text>
          {item.outcome && <Text type="secondary">后续记录 · {item.outcome}</Text>}
          <Space wrap><Text type="secondary">{item.employee} · {item.day} {item.at}　{item.last_update.actor}</Text>
            {editable && (state === 'open' ? <>
              <Button size="small" type="primary" disabled={update.isPending} onClick={() => update.mutate({ item, to: 'done' })}>已完成</Button>
              <Button size="small" disabled={update.isPending} onClick={() => update.mutate({ item, to: 'dismissed' })}>无需跟进</Button>
            </> : <Button size="small" disabled={update.isPending} onClick={() => update.mutate({ item, to: 'open' })}>恢复待办</Button>)}
          </Space>
        </Space>
      </Card>} />
  </Space>;
}
