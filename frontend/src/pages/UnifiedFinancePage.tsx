import { createContext, useContext, useEffect, useMemo, useState } from 'react';
import { Alert, Button, Card, Col, Collapse, Descriptions, Drawer, Empty, Input, Select, Space, Spin, Table, Tabs, Tag, Typography, message } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { CheckCircleOutlined, DownloadOutlined, FileSearchOutlined, ReloadOutlined, SaveOutlined } from '@ant-design/icons';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  FinanceCatalogTable, FinanceNoteInput, FinanceResults, FinanceRow, editFinanceNoteDraft, financeStatusFingerprint, financeBatchReviewState, financeResultReviewState, firstFinanceAmount, financeAccountAmount, financeAccountLabel, financeCashFormulaText, formatFinanceCents, getUnifiedFinanceBatches, getUnifiedFinanceCatalog,
  getFinanceParameters,
  getUnifiedFinanceArchive, getUnifiedFinanceResults, getUnifiedFinanceStatus, restoreFinanceNoteDrafts, safeFinanceLink, saveUnifiedFinanceNote,
  FinanceAccountControl, FinancePeriodAction, changeFinancePeriod, createFinancePeriodRequestId, getFinanceAccountControls,
  getFinancePeriod, getFinancePeriodReport, getFinancePeriodStatus,
  FinanceDrilldownRow, FinanceDrilldownScope, FinanceMetric, financeDrilldownScope, financeDrilldownStatus, getFinanceDrilldown,
} from '../api/unifiedFinance';
import { useAuth } from '../auth/AuthProvider';
import './UnifiedFinancePage.css';

const { Text, Title, Paragraph } = Typography;
type DraftState = {
  drafts: Record<string, FinanceNoteInput>;
  saving: Set<string>;
  update: (key: string, draft?: FinanceNoteInput) => void;
  markSaving: (key: string, saving: boolean) => void;
  requestRefresh: () => void;
};
const FinanceDrafts = createContext<DraftState | null>(null);
const BASE_LABELS: Record<string, string> = {
  finance_results: '核心财务', finance_calculation: '统一计算', business_sources: '业务来源', tools_status: '工具状态',
};
const STATE_LABELS: Record<string, string> = {
  empty: '尚无试算批次', collected: '资料已采集', calculated: '试算完成', verified: '复核通过',
  published: '已发布', pending: '待处理', checking: '复核中', failed: '处理失败', blocked: '仍有待核项目',
  draft: '准备中', shadow: '并行试算', source_not_connected: '来源尚未接入', not_provisioned: '飞书表尚未建立',
  not_verified: '待回读确认', awaiting_batch: '等待试算批次', passed: '通过', pass: '通过', ok: '通过',
  error: '有错误', warning: '待核实', incomplete: '资料未齐', ready: '结果已生成',
  connected: '来源已接入', connected_empty: '本批来源无记录', source_only: '仅来源资料', not_connected: '来源尚未接入',
  source_missing: '实际来源表缺失',
  financial_blocked: '计算已核对，凭据待补', verified_preview: '计算已核对，尚未发布',
  awaiting_feishu: '等待飞书计算与回读', verification_failed: '计算核对未通过',
};
const CATEGORY_LABELS: Record<string, string> = {
  wood: '木作', parts: '配件材料', packing: '打包', freight: '物流', logistics: '物流', install: '安装上楼',
  platform: '平台费用', platform_fee: '平台费用', tax: '税费', aftersales: '售后', rent: '房租', salary: '人员工资',
  personnel: '人员工资', promotion: '营销推广', software: 'AI与软件', ai_software: 'AI与软件',
  sample: '样品开发', development: '样品开发', cash: '现金账户', restricted: '受限资金', investment: '理财投资',
  non_product_charge: '非商品款项', product_formula_adjustment: '整单补差',
};
const FIELD_LABELS: Record<string, string> = {
  next_recheck_at: '下次自动复核', next_action: '下一步处理', responsibility: '处理入口',
  resolution: '处理结果', first_seen_at: '首次发现', last_checked_at: '最近复核', resolved_at: '核清时间',
  review_count: '已复核次数', resolution_batch_id: '核清依据批次',
  month: '归属月份', date: '日期', as_of: '来源截至', source_date: '来源日期', account: '账户', account_id: '账户标识',
  id: '记录标识', row_id: '记录标识', order_id: '订单', order_no: '订单号', item: '内容', name: '项目', category: '分类',
  status: '处理状态', source: '来源', source_id: '凭证来源', basis: '金额依据', note: '你的备注',
  cash_scope: '资金范围', formula: '计算方式', kind: '账户类型', stale: '来源日期待更新',
  revenue_cents: '收入', gross_cents: '实付', refund_cents: '退款', actual_cents: '已确认费用', reserve_cents: '保留预估',
  cost_cents: '成本', amount_cents: '金额', balance_cents: '余额', profit_cents: '利润', net_profit_cents: '净利润',
  paid_cents: '已付', outstanding_cents: '仍欠', order_cost_cents: '订单成本', period_cost_cents: '期间费用',
  fixed_scope:'固定费用口径', refund_excess_cents:'退款超过实付（待核）', fixed_cost_cents: '固定费用', total_expense_cents: '支出合计', expected_cents: '应有金额', actual_value_cents: '读回金额',
  rent_cents: '其中：房租', received_cents: '已到账净额', merchant_cents:'商家实扣', platform_credit_cents:'平台待归单', debit_cents:'扣款', credit_cents:'返还', business_date:'平台业务日', coupon_clearing_cents: '消费券清算', receivable_cents: '客户待收',
  refund_due_cents: '待退款', settlement_fee_cents: '结算扣费', net_future_cents: '预计净流入',
  available_cents: '可用现金', forecast_cents: '预计剩余现金', remaining_cash_cents: '预计剩余现金',
  budget_asset_cents: '预算未用余额', asset_cents: '未用余额', funded_cents: '预算拨入',
  used_cents: '预算已用', returned_cents: '预算退回', refunded_cents: '预算退回',
  future_reserve_cents: '后续保留预估', future_cash_reserve_cents: '后续待付预留',
  unallocated_payment_cents: '待分配付款', unallocated_cents: '待分配金额',
  difference_cents: '差额', reason: '原因', explanation: '说明', message: '说明', code: '检查项',
};

function display(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'boolean') return value ? '是' : '否';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}
function displayField(key: string, value: unknown): string {
  if (typeof value === 'string') {
    if (key === 'status') return STATE_LABELS[value] || value;
    if (key === 'category' || key === 'kind') return CATEGORY_LABELS[value] || value;
    if (key === 'formula') return financeCashFormulaText(value);
    if (key === 'cash_scope' && value === 'all_supplied_facts_through_as_of') return '截至来源日期的全部已提供资料';
  }
  return display(value);
}
function first(row: FinanceRow, ...keys: string[]): unknown {
  for (const key of keys) if (row[key] !== undefined && row[key] !== null) return row[key];
  return undefined;
}
function rowId(row: FinanceRow): string | undefined {
  const id = first(row, 'id', 'row_id');
  return typeof id === 'string' || typeof id === 'number' ? String(id) : undefined;
}
function resultError(error: unknown): string {
  const e = error as { response?: { data?: { detail?: unknown } }; message?: string };
  return typeof e?.response?.data?.detail === 'string' ? e.response.data.detail : e?.message || '读取失败，请重试。';
}
function StatusTag({ state }: { state?: string }) {
  const good = ['verified', 'published', 'passed', 'pass', 'ok', 'verified_preview'].includes(state || '');
  const bad = ['failed', 'blocked', 'error', 'verification_failed'].includes(state || '');
  return <Tag color={good ? 'green' : bad ? 'red' : 'gold'}>{STATE_LABELS[state || ''] || state || '尚未复核'}</Tag>;
}
function Details({ row }: { row: FinanceRow }) {
  return <Descriptions size="small" column={{ xs: 1, sm: 2, lg: 3 }} bordered items={Object.entries(row)
    .filter(([key, value]) => key !== 'note' && key !== 'row_version'
      && !(key === 'remaining_cash_cents' && row.forecast_cents !== undefined && row.forecast_cents === value))
    .map(([key, value]) => ({ key, label: FIELD_LABELS[key] || key,
      children: key.endsWith('_cents') ? formatFinanceCents(value) : <span className="uf-detail-value">{displayField(key, value)}</span> }))} />;
}

function IncomeParameters({ batchId }: { batchId: string }) {
  const [search, setSearch] = useState('');
  const params = useQuery({queryKey:['finance-parameters',batchId],queryFn:()=>getFinanceParameters(batchId)});
  if (params.isLoading) return <Spin />;
  if (params.isError || !params.data) return <Alert type="error" message="参数读取失败，请检查本批存档。" />;
  const { rules, orders, cost_switches, costs = [] } = params.data;
  const filtered = costs.filter(r => [r.order_id,r.rule,r.month,r.category,r.status,r.basis].some(v => v.includes(search.trim())));
  if (!rules) return <Empty description="历史批次未保存渠道参数。不会用今天的规则倒推旧账。" />;
  const day = (v:number) => String(v).replace(/^(\d{4})(\d{2})(\d{2})$/, '$1-$2-$3');
  const held = orders.filter(o=>o.income_deferred);
  const total = held.reduce((sum,o)=>sum+(o.gross_cents ?? 0),0);
  return <Space direction="vertical" className="uf-full-width">
    {params.data.master && <Card title="本批财务参数" extra={<a href={params.data.master.url} target="_blank" rel="noopener noreferrer">打开飞书参数总表</a>}>
      <Text>房租年额 {formatFinanceCents(params.data.master.rent)}，自 {params.data.master.rent_start} 起按月分摊。总表修改后在新批次复核，历史批次保留原值。</Text>
    </Card>}
    {!!params.data.fee_rows?.length && <Card title="本批费率和生效日期">
      <Descriptions column={2} items={params.data.fee_rows.map(r=>({key:r.规则,label:r.规则,children:r.设置}))} />
      {params.data.coupon_windows?.map(w=><p key={w.start_date}>临时消费券预估 {w.start_date} 至 {w.end_date} 按 {Number(w.estimate_rate)*100}%，优先于常规费率。实账按原订单核对。</p>)}
    </Card>}
    {cost_switches && <Card title="订单成本核定" extra={costs.length+' 项'}>
      <Space wrap>{Object.entries(cost_switches).map(([name,on]) =>
        <Tag key={name} color={on?'blue':'default'}>{name} · {on?'启用':'暂停'}</Tag>)}</Space>
      <p>核定预算只替换对应预估。月结已覆盖的部分按实账计入，付款不再扣一次。</p>
      <Input.Search allowClear placeholder="搜订单号、月份、规则或状态" style={{maxWidth:400}}
        value={search} onChange={e=>setSearch(e.target.value)} />
      <Table rowKey="id" size="small" scroll={{x:1080}} dataSource={filtered}
        pagination={{pageSize:10,showSizeChanger:false}} columns={[
        {title:'月份',dataIndex:'month',width:94},{title:'订单号',dataIndex:'order_id',width:200},
        {title:'规则',dataIndex:'rule',width:116},{title:'费用',dataIndex:'category',width:88},
        {title:'核定前',render:(_,r)=>formatFinanceCents(r.before_cents),width:104},
        {title:'核定预算',render:(_,r)=>formatFinanceCents(r.target_cents),width:104},
        {title:'计入成本',render:(_,r)=>r.effective_cents==null?'待核':formatFinanceCents(r.effective_cents),width:108},
        {title:'状态',render:(_,r)=><Tag color={r.status==='已采用'?'green':'orange'}>{r.status}</Tag>,width:100},
        {title:'依据',dataIndex:'basis'},
      ]}/>
    </Card>}
    <Card title="小红书收入计入利润">
      <Descriptions column={2} items={[
        {key:'on',label:'本批口径',children:<Tag color={rules.小红书收入计入利润?'green':'orange'}>{rules.小红书收入计入利润?'计入实收':rules.小红书暂停实收时按成本暂计?'按成本暂计':'暂不计入'}</Tag>},
        {key:'dates',label:'按下单日',children:day(rules.小红书生效日)+' 至 '+day(rules.小红书截止日)},
        {key:'held',label:'暂缓计入的已知实收',children:formatFinanceCents(total)},
        {key:'missing',label:'暂缓订单中实收待补',children:held.filter(o=>o.gross_cents==null).length+' 笔'},
      ]} />
      <Text>{rules.小红书暂停实收时按成本暂计 && !rules.小红书收入计入利润 ? '有效期内按每单最终成本暂计等额收入，利润为零。原收款、退款和应收单独核对，不新增现金。':'暂停实收期间销售和退款均不计入，成本保留。'} 历史批次按当时参数展示。</Text>
    </Card>
    <Table rowKey="id" size="small" dataSource={orders} columns={[
      {title:'小红书订单',dataIndex:'id'}, {title:'下单日',dataIndex:'order_date'},
      {title:'实收',render:(_,o)=>o.gross_cents==null?'待补':formatFinanceCents(o.gross_cents)},
      {title:'收入处理',render:(_,o)=>o.income_deferred?(rules.小红书暂停实收时按成本暂计?'按成本暂计':'暂缓'):'计入'},
    ]}/>
    <Collapse items={[{key:'all',label:'全部计价参数',children:<Descriptions column={2}
      items={Object.entries(rules).map(([k,v])=>({key:k,label:k,children:k.endsWith('分')?formatFinanceCents(v):String(v)}))}/>}]} />
  </Space>;
}

function NoteCell({ row, batchId, tableKey, writable }: { row: FinanceRow; batchId: string; tableKey: string; writable: boolean }) {
  const savedNote = typeof row.note === 'string' ? row.note : '';
  const drafts = useContext(FinanceDrafts)!;
  const key = JSON.stringify([batchId, tableKey, rowId(row)]);
  const draft = drafts.drafts[key];
  const note = draft?.note ?? savedNote;
  const dirty = !!draft;
  const needsReconfirmation = row.note_state === 'stale_source';
  const queryClient = useQueryClient();
  const source: FinanceNoteInput = { batch_id: batchId, table_key: tableKey, row_id: rowId(row)!,
    note: savedNote, expected_row_version: typeof row.row_version === 'number' ? row.row_version : 0,
    force_revision: needsReconfirmation };
  const mutation = useMutation({
    mutationFn: (payload: FinanceNoteInput) => saveUnifiedFinanceNote(payload),
    onSuccess: async () => {
      message.success('备注已保存，等待重新核对。');
      drafts.update(key);
      drafts.requestRefresh();
      await queryClient.invalidateQueries({ queryKey: ['unified-finance-status'] });
    },
    onError: (error) => message.error(resultError(error)),
    onSettled: () => drafts.markSaving(key, false),
  });
  if (!writable || !rowId(row)) return <Text type="secondary">{savedNote || '只读'}</Text>;
  return <div className="uf-note-cell">
    <Input.TextArea aria-label="你的备注" placeholder="只填这一列，如：这是7月房租" value={note} maxLength={2000} disabled={drafts.saving.has(key)}
      autoSize={{ minRows: 1, maxRows: 4 }} onChange={event => drafts.update(key, event.target.value === savedNote ? undefined
        : editFinanceNoteDraft(draft, source, event.target.value))} />
    {(dirty || needsReconfirmation) && <Button size="small" icon={<SaveOutlined />} loading={mutation.isPending}
      onClick={() => { drafts.markSaving(key, true); mutation.mutate(draft || source); }}>{needsReconfirmation ? '重新确认备注' : '保存'}</Button>}
    {!dirty && savedNote && typeof row.note_reason === 'string' && <Text type="secondary">{row.note_reason}</Text>}
  </div>;
}

function EmptyResult({ result }: { result?: FinanceResults }) {
  return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={result?.message ||
    (result?.status === 'source_not_connected' ? '这张表的来源尚未接入，当前没有可核对结果。' : '当前范围没有结果记录。')} />;
}

type OpenAmount = (metric: FinanceMetric, month?: string) => void;
function MonthResults({ data, loading, onAmount }: { data?: FinanceResults; loading: boolean; onAmount: OpenAmount }) {
  const amount = (row: FinanceRow, metric: FinanceMetric, label: string, value: unknown = row[metric]) =>
    <Button type="link" style={{ height: 'auto', padding: 0 }} aria-label={`查看${row.month}${label}明细`}
      onClick={() => onAmount(metric, String(row.month))}>{formatFinanceCents(value)}</Button>;
  const columns: ColumnsType<FinanceRow> = [
    { title: '月份', dataIndex: 'month', width: 110 },
    { title: '收入', align: 'right', render: (_, row) => amount(row, 'revenue_cents', '收入') },
    { title: '订单成本', align: 'right', render: (_, row) => amount(row, 'order_cost_cents', '订单成本') },
    { title: '期间费用', align: 'right', render: (_, row) => amount(row, 'period_cost_cents', '期间费用') },
    { title: '其中固定费用', align:'right', render: (_,row) => row.fixed_scope==='all_fixed_v1'
        ? amount(row,'fixed_cost_cents','固定费用') : <Text type="secondary">旧批见期间费用</Text> },
    { title: '其中：房租', align: 'right', render: (_, row) => amount(row, 'rent_cents', '房租', firstFinanceAmount(row, 'rent_cents', 'fixed_cost_cents')) },
    { title: '净利润', align: 'right', render: (_, row) => <strong>{amount(row, 'profit_cents', '净利润', firstFinanceAmount(row, 'profit_cents', 'net_profit_cents'))}</strong> },
    { title: '核对情况', render: (_, row) => <StatusTag state={typeof row.status === 'string' ? row.status : data?.verification?.state} /> },
  ];
  return <Table rowKey={row => String(row.month)} columns={columns} dataSource={data?.rows || []} loading={loading}
    pagination={false} size="middle" locale={{ emptyText: <EmptyResult result={data} /> }}
    expandable={{ expandedRowRender: row => <Details row={row} /> }} scroll={{ x: 760 }} />;
}

function OperatingSummary({ data, onAmount }: { data?: FinanceResults; onAmount: OpenAmount }) {
  const totals = data?.totals;
  if (!totals || !data?.rows.length) return <EmptyResult result={data} />;
  const cards: [string, FinanceMetric, unknown][] = [
    ['收入', 'revenue_cents', totals.revenue_cents], ['订单成本', 'order_cost_cents', totals.order_cost_cents],
    ['期间费用', 'period_cost_cents', totals.period_cost_cents], ['净利润', 'profit_cents', firstFinanceAmount(totals, 'profit_cents', 'net_profit_cents')],
  ];
  return <div className="uf-operating">
    <Paragraph type="secondary">直接引用上方所选月份的月表合计。没有另一套利润算法。</Paragraph>
    <div className="uf-summary-grid">{cards.map(([label, metric, amount]) => <Card key={label} size="small">
      <Text type="secondary">{label}</Text><div className="uf-stat-number"><Button type="link" style={{ height: 'auto', padding: 0, fontSize: 'inherit' }}
        aria-label={`查看所选期间${label}明细`} onClick={() => onAmount(metric)}>{formatFinanceCents(amount)}</Button></div>
    </Card>)}</div>
    <Text>所选月份：{data.rows.map(row => display(row.month)).join('、')}</Text>
  </div>;
}

function AmountDetails({ selection, onClose }: { selection: FinanceDrilldownScope; onClose: () => void }) {
  const [page, setPage] = useState(1);
  const query = useQuery({
    queryKey: ['unified-finance-drilldown', selection, page],
    queryFn: () => getFinanceDrilldown(selection, (page - 1) * 50),
    staleTime: Infinity, refetchOnWindowFocus: false, refetchOnReconnect: false,
  });
  const result = query.data;
  const state = result ? financeDrilldownStatus(result) : undefined;
  const columns: ColumnsType<FinanceDrilldownRow> = [
    { title: '月份', dataIndex: 'month', width: 95 },
    { title: '内容', width: 190, render: (_, row) => <Space direction="vertical" size={0}>
      <Text>{row.order_id ? `订单 ${row.order_id}` : row.scope}</Text><Text type="secondary">{row.source_row_id}</Text></Space> },
    { title: '分类', width: 110, render: (_, row) => CATEGORY_LABELS[row.category || ''] || row.category || row.scope },
    { title: '对本项的贡献', width: 175, align: 'right', render: (_, row) => <Space direction="vertical" size={0}>
      <Text strong>{formatFinanceCents(row.contribution_cents)}</Text>
      {(row.scope === '订单成本' || row.scope === '期间费用') && <Text type="secondary" style={{ fontSize: 12 }}>
        已确认 {formatFinanceCents(row.actual_cents)}<br />保留预估 {formatFinanceCents(row.reserve_cents)}</Text>}</Space> },
    { title: '依据', dataIndex: 'evidence_status', width: 170 },
  ];
  return <Drawer open onClose={onClose} width={1000} title={`${FIELD_LABELS[selection.metric]}逐笔明细`}>
    <Space direction="vertical" className="uf-full-width" size="middle">
      <Text>固定查看批次 {selection.batchId} · {selection.from_month === selection.to_month ? selection.from_month : `${selection.from_month} 至 ${selection.to_month}`}</Text>
      <Text type="secondary">明细保留打开时的批次与月份；刷新主页面不会换掉这里的依据。</Text>
      {query.isError ? <Alert type="error" message={resultError(query.error)} action={<Button onClick={() => query.refetch()}>重试</Button>} /> : <>
        {result && <>
          <Alert showIcon type={state!.type} message={state!.message} description={result.note} />
          <Descriptions size="small" bordered column={2} items={[
            { key: 'expected', label: '原总数', children: formatFinanceCents(result.expected_cents) },
            { key: 'details', label: '逐笔合计', children: formatFinanceCents(result.detail_total_cents) },
            { key: 'difference', label: '逐笔合计减原总数', children: formatFinanceCents(result.difference_cents) },
            { key: 'known', label: '已知部分小计', children: formatFinanceCents(result.known_subtotal_cents) },
          ]} />
          <Text type="secondary">共 {result.total} 条；合计覆盖整个所选范围，不随翻页变化。待核金额 {result.unknown_amount_count} 条，计算输入未存档 {result.missing_source_evidence_count} 条。</Text>
          {!!result.missing_datasets.length && <Alert type="warning" message={`本批缺少：${result.missing_datasets.map(key => ({ months: '月度汇总', historical_months: '历史月度汇总', orders: '订单收入', refunds: '退款', components: '费用组成' }[key] || key)).join('、')}。`} />}
          {!!result.missing_months?.length && <Alert type="warning" message={'仅核对已列月份，缺少 ' + result.missing_months.join('、')} />}
          {!!result.missing_summary_months?.length && <Alert type="warning" message={`${result.missing_summary_months.join('、')} 有逐笔来源，却缺少对应月汇总；这些明细已保留，不能认定完整合计相等。`} />}
        </>}
        <Table<FinanceDrilldownRow> rowKey="id" size="small" columns={columns} dataSource={result?.rows || []} loading={query.isFetching}
          scroll={{ x: 800 }} pagination={{ current: page, pageSize: 50, total: result?.total || 0, showSizeChanger: false, onChange: setPage }}
          expandable={{ expandedRowRender: row => <Space direction="vertical" className="uf-full-width">
            <Text strong>本批保留的结果</Text><Details row={row.evidence.stored_result} />
            <details><summary>查看计算输入与覆盖依据</summary><pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', maxHeight: 420, overflow: 'auto' }}>
              {JSON.stringify({ '计算输入': row.evidence.original_input, '费用覆盖依据': row.evidence.coverage }, null, 2)}</pre></details>
          </Space> }} />
      </>}
    </Space>
  </Drawer>;
}

function DetailResults({ batchId, table, version, active, accounts = false, category, month, reviewOnly, onCategorySelect }: {
  batchId: string; table?: FinanceCatalogTable; version?: string | number | null; active: boolean; accounts?: boolean;
  category?: string; month?: string; reviewOnly?: boolean; onCategorySelect?: (category: string) => void;
}) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);
  useEffect(() => { setPage(1); }, [batchId, table?.table_key, category, month, reviewOnly]);
  const result = useQuery({
    queryKey: ['unified-finance-results', batchId, version, table?.table_key, page, pageSize, category, month, reviewOnly],
    queryFn: () => getUnifiedFinanceResults(batchId, { table_key: table!.table_key, offset: (page - 1) * pageSize, limit: pageSize,
      category, from_month: month || undefined, to_month: month || undefined, review_only: reviewOnly }),
    enabled: !!batchId && !!table && active,
    staleTime: Infinity, refetchOnWindowFocus: false, refetchOnReconnect: false,
  });
  if (!table) return <Empty description="对应目录尚未加载。" />;
  if (result.isError) return <Alert type="error" showIcon message={resultError(result.error)} action={<Button onClick={() => result.refetch()}>重试</Button>} />;
  const data = result.data;
  const columns: ColumnsType<FinanceRow> = table.table_key === 'calculation_19' ? [
    {title:'账户',dataIndex:'account',width:125,render:(v:string)=>v?.replace(/^account:/,'')},
    ...Object.entries({start:'上次取数',end:'本次取数'}).map(([key,title])=>({title,dataIndex:key,width:170,render:(v:string)=>v?.replace('T',' ')})),
    ...Object.entries({opening_cents:'起点余额',closing_cents:'终点余额',change_cents:'余额变动',net_cents:'期间流水净额',gap_cents:'余额核对差额'}).map(([key,title])=>({title,width:135,render:(_:unknown,row:FinanceRow)=>row[key]==null?'待核':formatFinanceCents(Number(row[key]))})),
    {title:'核对状态',dataIndex:'treatment',width:210},
  ] : table.table_key === 'calculation_17' ? [
    {title:'月份',dataIndex:'month',width:100},
    ...Object.entries({inflow_cents:'流入',outflow_cents:'流出',movement_cents:'流水净增',transfer_net_cents:'内部划转净额',external_candidate_cents:'扣除划转后',profit_cents:'账面利润',timing_difference_cents:'现金与利润差额'}).map(([key,title])=>({title,width:138,render:(_:unknown,row:FinanceRow)=>row[key]==null?'待核':formatFinanceCents(Number(row[key]))})),
    {title:'核对状态',dataIndex:'treatment',width:280},
  ] : table.table_key === 'foundation_24' ? [
    { title: '分类', width: 140, render: (_, row) => onCategorySelect
      ? <Button type="link" onClick={() => onCategorySelect(String(row.category))}>{display(row.name)}</Button> : display(row.name) },
    { title: '怎样计算', dataIndex: 'treatment' },
    { title: '本批流水笔数', render: (_, row) => display(row.record_count ?? 0), width: 120 },
    { title: '规则版本', dataIndex: 'version', width: 230 },
  ] : table.table_key === 'calculation_15' ? [
    { title: '起始月', dataIndex: 'from_month', width: 110 },
    { title: '结束月', dataIndex: 'to_month', width: 110 },
    { title: '月数', dataIndex: 'month_count', width: 70 },
    ...[['净销售额','revenue_cents'],['总成本','cost_cents'],['净利润','profit_cents'],['其中房租','rent_cents']].map(([title,key]) =>
      ({ title, width: 140, align: 'right' as const, render: (_: unknown,row: FinanceRow) => formatFinanceCents(row[key]) })),
  ] : table.table_key === 'calculation_14' ? [
    { title: '业务日', dataIndex: 'business_date', width: 112 },
    { title: '入账日', dataIndex: 'date', width: 112 },
    { title: '订单号', width: 200, render: (_,row) => row.order_id ? display(row.order_id) : '待归单' },
    { title: '清算类型', dataIndex: 'category', width: 150 },
    { title: '本项金额', width: 140, align: 'right', render: (_,row) => {
      const field = new Map([['订单代垫','coupon_clearing_cents'],['平台返款待归单','platform_credit_cents'],['商家实扣','merchant_cents']]).get(String(row.category));
      return field ? formatFinanceCents(row[field]) : '待核';
    } },
    { title: '流水或结算编号', dataIndex: 'id', width: 260 },
  ] : table.table_key === 'calculation_10' ? [
    { title: '月份', dataIndex: 'month', width: 110 },
    { title: '分类', width: 120, render: (_, row) => CATEGORY_LABELS[String(row.category)] || display(row.category) },
    { title: '最终扣费', width: 140, align: 'right', render: (_,row) => formatFinanceCents(row.cost_cents) },
  ] : table.table_key.startsWith('coverage_') ? [
    { title: '费用月份', dataIndex: 'month', width: 110 },
    { title: '订单', dataIndex: 'order_id', width: 210 },
    { title: '费用项目', dataIndex: 'name', width: 120 },
    { title: '最终扣费', width: 130, align: 'right', render: (_,row) => formatFinanceCents(row.cost_cents) },
    { title: '覆盖依据', dataIndex: 'treatment', width: 280 },
  ] : table.table_key === 'foundation_25' ? [
    { title: '付款 / 账单月份', dataIndex: 'month', width: 140 },
    { title: '内容', dataIndex: 'name', width: 240 },
    { title: '分类', width: 120, render: (_, row) => CATEGORY_LABELS[String(row.category)] || display(row.category) },
    { title: '待核销金额', align: 'right', width: 140, render: (_, row) => formatFinanceCents(row.pending_cents) },
    { title: '处理结果', dataIndex: 'treatment', width: 300 },
  ] : table.table_key === 'calculation_11' ? [
    { title: '费用月份', dataIndex: 'month', width: 110 },
    { title: '订单', dataIndex: 'order_id', width: 210 },
    { title: '采购单', dataIndex: 'purchase_no', width: 150 },
    { title: '分配数量 / 采购数量', width: 170, render: (_, row) => `${display(row.quantity)} / ${display(row.purchase_quantity)}` },
    { title: '整票金额', width: 130, align: 'right', render: (_, row) => formatFinanceCents(row.bill_total_cents ?? row.amount_cents) },
    ...[['本期分摊总额','amount_cents'],['本单分摊','allocated_cents']].map(([title,key]) =>
      ({ title, width: 130, align: 'right' as const, render: (_: unknown,row: FinanceRow) => formatFinanceCents(row[key]) })),
    { title: '处理结果', width: 280, render: (_, row) => row.status === 'applied' ? '已替换对应预估，付款已核销' : display(row.reason || '待核') },
  ] : table.table_key === 'control_08' ? [
    { title: '原件截止日期', dataIndex: 'date', width: 120 },
    { title: '账单原件', dataIndex: 'name', width: 280 },
    { title: '交易统计', width: 120, render: (_, row) => row.statistics_verified === true ? '已对上' : '待核对' },
    { title: '账户资金', width: 140, render: (_, row) => row.cash_verified === true ? '已核对' : '另行核对' },
    { title: '核对明细', dataIndex: 'treatment', width: 460 },
  ] : table.table_key === 'control_07' ? [
    { title: '项目', dataIndex: 'name', width: 160 },
    { title: '计算公式', dataIndex: 'formula', width: 400 },
    { title: '处理规则', dataIndex: 'treatment', width: 380 },
  ] : accounts ? [
    { title: '账户 / 项目', render: (_, row) => financeAccountLabel(row), width: 180 },
    { title: '金额', align: 'right', render: (_, row) => formatFinanceCents(financeAccountAmount(row)), width: 150 },
    { title: '来源截至', render: (_, row) => <Text type={first(row, 'as_of', 'source_date', 'date') ? undefined : 'warning'}>{display(first(row, 'as_of', 'source_date', 'date')) === '—' ? '日期未登记' : display(first(row, 'as_of', 'source_date', 'date'))}</Text>, width: 170 },
    { title: '金额依据', render: (_, row) => CATEGORY_LABELS[String(row.kind)] || (typeof row.formula === 'string'
      ? financeCashFormulaText(row.formula) : display(first(row, 'basis', 'source', 'source_kind') ?? STATE_LABELS[String(row.status)] ?? row.status)), width: 240 },
    { title: '处理结果', render: (_, row) => row.stale === true
      ? (first(row, 'as_of', 'source_date', 'date') ? '来源早于本批截止日' : '来源日期未登记')
      : display(first(row, 'message', 'reason', 'explanation') ?? STATE_LABELS[String(row.status)] ?? row.status) },
    { title: '你的备注', width: 220, render: (_, row) => <NoteCell row={row} batchId={batchId} tableKey={table.table_key} writable={table.allowed_note && !table.read_only} /> },
  ] : [
    { title: '日期', width: 110, render: (_, row) => display(first(row, 'date', 'month', 'as_of', 'source_date')) },
    { title: '内容 / 订单', width: 210, render: (_, row) => <div><Text>{display(first(row, 'item', 'name', 'description', 'order_no', 'order_id', 'id'))}</Text>{row.order_id && row.item ? <div><Text type="secondary">{display(row.order_id)}</Text></div> : null}</div> },
    { title: '金额', width: 140, align: 'right', render: (_, row) => formatFinanceCents(firstFinanceAmount(row, 'amount_cents', 'cost_cents', 'balance_cents', 'revenue_cents', 'reserve_cents')) },
    { title: '系统分类', width: 120, render: (_, row) => <>{row.direction ? `${row.direction} · ` : ''}{CATEGORY_LABELS[String(row.category || row.kind)] || display(first(row, 'category', 'type', 'kind'))}</> },
    { title: '处理结果', width: 180, render: (_, row) => row.actual_cents !== undefined || row.reserve_cents !== undefined
      ? <div>已确认 {formatFinanceCents(row.actual_cents)}<br /><Text type="secondary">保留预估 {formatFinanceCents(row.reserve_cents)}</Text></div>
      : display(first(row, 'treatment', 'message', 'reason', 'explanation', 'status')) },
    ...(table.allowed_note && !table.read_only ? [{ title: '你的备注', width: 240, render: (_: unknown, row: FinanceRow) => <NoteCell row={row} batchId={batchId} tableKey={table.table_key} writable /> }] : []),
  ];
  return <Space direction="vertical" className="uf-full-width" size="middle">
    <div className="uf-result-heading"><Space wrap><Text strong>{table.name}</Text><StatusTag state={financeResultReviewState(data)} /><Text type="secondary">{data ? `共 ${data.total} 条` : '正在读取'}</Text></Space>
      <Space wrap>{safeFinanceLink(table.feishu_url) && <a href={safeFinanceLink(table.feishu_url)} target="_blank" rel="noopener noreferrer">查看对应飞书表</a>}
        {safeFinanceLink(table.retained_notes_url) && <a href={safeFinanceLink(table.retained_notes_url)} target="_blank" rel="noopener noreferrer">查看保留的备注</a>}</Space></div>
    {data?.message && data.rows.length > 0 && <Alert type="info" message={data.message} />}
    <Table rowKey={(row, index) => rowId(row) || `${page}-${index}`} columns={columns} dataSource={data?.rows || []} loading={result.isFetching}
      size="small" locale={{ emptyText: <EmptyResult result={data} /> }} scroll={{ x: accounts ? 900 : 1000 }}
      expandable={{ expandedRowRender: row => <Details row={row} /> }}
      pagination={{ current: page, pageSize, total: data?.total || 0, showSizeChanger: true, pageSizeOptions: [25, 50, 100],
        onChange: (next, size) => { setPage(size !== pageSize ? 1 : next); setPageSize(size); }, showTotal: total => `共 ${total} 条` }} />
  </Space>;
}

function CheckResults({ batchId, version, active }: { batchId: string; version?: string | number | null; active: boolean }) {
  const [page, setPage] = useState(1);
  useEffect(() => { setPage(1); }, [batchId]);
  const result = useQuery({ queryKey: ['unified-finance-results', batchId, version, 'checks', page],
    queryFn: () => getUnifiedFinanceResults(batchId, { table_key: 'checks', offset: (page - 1) * 50, limit: 50 }), enabled: !!batchId && active,
    staleTime: Infinity, refetchOnWindowFocus: false, refetchOnReconnect: false });
  if (result.isError) return <Alert type="error" showIcon message={resultError(result.error)} />;
  return <Table rowKey={(row, index) => rowId(row) || String(index)} size="small" loading={result.isFetching} dataSource={result.data?.rows || []}
    scroll={{ x: 620 }}
    locale={{ emptyText: <EmptyResult result={result.data} /> }} columns={[
      { title: '检查内容', render: (_, row) => display(first(row, 'name', 'item', 'code', 'id')) },
      { title: '结果', render: (_, row) => <StatusTag state={typeof row.status === 'string' ? row.status : row.passed === true ? 'passed' : row.passed === false ? 'failed' : undefined} /> },
      { title: '说明', render: (_, row) => display(first(row, 'message', 'reason', 'detail')) },
    ]} expandable={{ expandedRowRender: row => <Details row={row} /> }}
    pagination={{ current: page, pageSize: 50, total: result.data?.total || 0, onChange: setPage }} />;
}

function PeriodRecords({ batchId, version, active, cutoff, onEditing }: {
  batchId: string; version: number; active: boolean; cutoff?: string | null; onEditing: (value: boolean) => void;
}) {
  const [selectedMonth, setSelectedMonth] = useState('');
  const month = selectedMonth || (cutoff || '').slice(0, 7);
  const [view, setView] = useState<'original' | 'restated'>('original');
  const [reason, setReason] = useState('');
  const [attempt, setAttempt] = useState<{ month: string; operation: 'close' | 'restate'; body: FinancePeriodAction }>();
  const client = useQueryClient();
  const enabled = active && !!batchId && /^\d{4}-\d{2}$/.test(month);
  const controls = useQuery({ queryKey: ['finance-account-controls', batchId, version], queryFn: () => getFinanceAccountControls(batchId), enabled: active && !!batchId });
  const periods = useQuery({ queryKey: ['finance-period-status', version], queryFn: getFinancePeriodStatus, enabled: active });
  const detail = useQuery({ queryKey: ['finance-period-detail', month, batchId, version], queryFn: () => getFinancePeriod(month, batchId), enabled });
  const report = useQuery({ queryKey: ['finance-period-report', month, view, detail.data?.revision], queryFn: () => getFinancePeriodReport(month, view), enabled });
  const mutation = useMutation({ mutationFn: (value: NonNullable<typeof attempt>) => changeFinancePeriod(value.month, value.operation, value.body),
    onSuccess: async () => {
      message.success('月结记录已保存，原报与更新后的结果均可查看。'); setReason(''); setAttempt(undefined);
      await Promise.all(['finance-period-status', 'finance-period-detail', 'finance-period-report'].map(key => client.invalidateQueries({ queryKey: [key] })));
    }, onError: error => { message.error(resultError(error)); client.invalidateQueries({ queryKey: ['finance-period-detail'] }); },
  });
  useEffect(() => { onEditing(!!reason || mutation.isPending); return () => onEditing(false); }, [reason, mutation.isPending, onEditing]);
  const locked = !!reason || mutation.isPending;
  const years = new Set([Number((cutoff || '').slice(0, 4)) || new Date().getFullYear()]);
  for (const entry of [...(controls.data?.months || []), ...(periods.data?.periods || [])]) years.add(Number(entry.month.slice(0, 4)));
  const options = [...years].sort((a, b) => b - a).flatMap(year => Array.from({ length: 12 }, (_, i) => ({ value: `${year}-${String(i + 1).padStart(2, '0')}`, label: `${year}年${i + 1}月` })));
  const rows = Object.values(controls.data?.months.find(item => item.month === month)?.controls || {});
  const submit = (operation: 'close' | 'restate') => {
    if (!detail.data || !reason.trim()) return;
    const value = attempt && attempt.month === month && attempt.operation === operation && attempt.body.batch_id === Number(batchId)
      && attempt.body.expected_revision === detail.data.revision && attempt.body.reason === reason.trim() ? attempt : {
        month, operation, body: { batch_id: Number(batchId), expected_revision: detail.data.revision,
          reason: reason.trim(), request_id: createFinancePeriodRequestId() },
      };
    setAttempt(value); mutation.mutate(value);
  };
  return <Space direction="vertical" className="uf-full-width" size="middle">
    <Space wrap><label>月份 <Select aria-label="月结月份" value={month || undefined} options={options} disabled={locked} style={{ width: 150 }} onChange={value => { setSelectedMonth(value); setAttempt(undefined); }} /></label>
      <Tag color={detail.data?.status === 'closed' ? 'green' : 'gold'}>{detail.data?.status === 'closed' ? '已关账' : '未关账'}</Tag>
      <Text type="secondary">只记录明确确认的月份；不会自动关闭历史月份。</Text></Space>
    {[controls.error, periods.error, detail.error, report.error].filter(Boolean).map((error, index) => <Alert key={index} type="error" message={resultError(error)} />)}
    <Card size="small" title="账户原账单核对">
      <Table<FinanceAccountControl> rowKey="account" size="small" loading={controls.isFetching} dataSource={rows} pagination={false}
        locale={{ emptyText: '这个月尚无账户原账单核对结果。' }} columns={[
          { title: '账户', dataIndex: 'account' },
          { title: '笔数', render: (_, row) => String(row.erp_controls.row_count ?? '待核') },
          { title: '收入', render: (_, row) => formatFinanceCents(row.erp_controls.income_cents) },
          { title: '支出', render: (_, row) => formatFinanceCents(row.erp_controls.expense_cents) },
          { title: '核对结果', render: (_, row) => row.ok ? <Tag color="green">{row.full_month ? '整月通过' : '截至时点通过'}</Tag> : <Space direction="vertical" size={0}>
            {row.fragment_check && <Text>已对原件 {row.fragment_check.matched_rows}/{row.fragment_check.original_rows} 笔，系统另有 {row.fragment_check.erp_without_unique_match} 笔待核</Text>}
            {row.movements_verified && <Text>流水与收支已对上</Text>}<Text type="warning">{row.issue_messages?.join('；') || '凭据仍待补齐'}</Text></Space> },
        ]} expandable={{ expandedRowRender: row => <Descriptions size="small" column={3} items={[
          { key: 'asof', label: '账单截至', children: row.as_of || '未确认' },
          { key: 'opening', label: '原件期初余额', children: formatFinanceCents(row.source_controls.opening_cents) },
          { key: 'closing', label: '原件期末余额', children: formatFinanceCents(row.source_controls.closing_cents) },
        ]} /> }} />
    </Card>
    <Card size="small" title="关账与重述">
      <Space direction="vertical" className="uf-full-width">
        {detail.data?.readiness?.reasons.map(item => <Text key={item.code} type="warning">{item.message}</Text>)}
        <Text>只填写一条说明。首次关账保存原报；后来有新依据，重述会保留原报，更新该月结果。</Text>
        <Input.TextArea aria-label="月结说明" placeholder="填写本次关账或重述的说明" value={reason} maxLength={2000}
          disabled={mutation.isPending} autoSize={{ minRows: 1, maxRows: 4 }} onChange={event => { setReason(event.target.value); setAttempt(undefined); }} />
        <Space wrap><Button type="primary" disabled={!reason.trim() || !detail.data?.readiness?.can_close || mutation.isPending} loading={mutation.isPending && attempt?.operation === 'close'} onClick={() => submit('close')}>确认关闭本月</Button>
          <Button disabled={!reason.trim() || !detail.data?.readiness?.can_restate || mutation.isPending} loading={mutation.isPending && attempt?.operation === 'restate'} onClick={() => submit('restate')}>按新依据重述本月</Button>
          {reason && <Button disabled={mutation.isPending} onClick={() => { setReason(''); setAttempt(undefined); }}>清空说明</Button>}</Space>
      </Space>
    </Card>
    <Card size="small" title="原报与重述结果" extra={<Select aria-label="月结报表口径" value={view} onChange={setView} style={{ width: 135 }} options={[{ value: 'original', label: '首次关账原报' }, { value: 'restated', label: '最新重述结果' }]} />}>
      {report.data?.missing_months.length ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该月尚未关账，没有已确认的月结报表。" /> : <Table<FinanceRow> rowKey="month" loading={report.isFetching} size="small" pagination={false} dataSource={report.data?.months || []} columns={[
        { title: '月份', dataIndex: 'month' }, { title: '依据批次', dataIndex: 'batch_id' },
        { title: '收入', dataIndex: 'revenue_cents', render: formatFinanceCents },
        { title: '成本费用', dataIndex: 'cost_cents', render: formatFinanceCents },
        { title: '利润', dataIndex: 'profit_cents', render: formatFinanceCents },
      ]} />}
      <Text type="secondary">重述差额已经计入该月，汇总不会再加扣一次。</Text>
    </Card>
    {!!detail.data?.events.length && <Table rowKey="request_id" size="small" dataSource={detail.data.events} pagination={false} columns={[
      { title: '时间', dataIndex: 'recorded_at', render: value => new Date(value).toLocaleString('zh-CN') },
      { title: '操作', dataIndex: 'operation', render: value => value === 'close' ? '首次关账' : '重述' },
      { title: '依据批次', dataIndex: 'batch_id' }, { title: '说明', dataIndex: 'reason' },
    ]} />}
  </Space>;
}

export default function UnifiedFinancePage() {
  const { user } = useAuth();
  const draftStorageKey = `unified-finance-drafts:${user?.id ?? 'anonymous'}`;
  const [initialDrafts] = useState(() => {
    try { return restoreFinanceNoteDrafts(sessionStorage.getItem(draftStorageKey)); } catch { return {}; }
  });
  const initialDraft = Object.values(initialDrafts)[0];
  const [activeTab, setActiveTab] = useState(new URLSearchParams(window.location.search).get('view')==='cash'?'cash':initialDraft ? initialDraft.table_key === 'expenses' ? 'expenses' : 'catalog' : 'monthly');
  const [classificationCategory, setClassificationCategory] = useState<string>();
  const [classificationView, setClassificationView] = useState('monthly');
  const [coverageTable, setCoverageTable] = useState('coverage_parts');
  const [classificationMonth, setClassificationMonth] = useState('');
  const [classificationReviewOnly, setClassificationReviewOnly] = useState(false);
  const [selectedBatch, setSelectedBatch] = useState<string | undefined>(initialDraft?.batch_id);
  const [automaticBatch, setAutomaticBatch] = useState('');
  const [visible, setVisible] = useState(() => document.visibilityState !== 'hidden');
  const [drafts, setDrafts] = useState<Record<string, FinanceNoteInput>>(initialDrafts);
  const [draftStorageFailed, setDraftStorageFailed] = useState(false);
  const [saving, setSaving] = useState<Set<string>>(new Set());
  const [requestedRefresh, setRequestedRefresh] = useState(0);
  const [acceptedRefresh, setAcceptedRefresh] = useState(0);
  const [acceptedStatus, setAcceptedStatus] = useState('');
  const [dataVersion, setDataVersion] = useState(0);
  const draftCount = Object.keys(drafts).length;
  const [periodEditing, setPeriodEditing] = useState(false);
  const editing = draftCount > 0 || saving.size > 0 || periodEditing;
  const [yearSelection, setYearSelection] = useState<{ batchId: string; year: number }>();
  const [monthFilter, setMonthFilter] = useState<{ batchId: string; year?: number; from: string; to: string }>();
  const [amountSelection, setAmountSelection] = useState<FinanceDrilldownScope>();
  const [cashTableKey, setCashTableKey] = useState(new URLSearchParams(window.location.search).get('view')==='cash'?'calculation_17':'assets');
  const [catalogSearch, setCatalogSearch] = useState('');
  const [catalogClass, setCatalogClass] = useState<string>();
  const [inspectTable, setInspectTable] = useState<string | undefined>(initialDraft && initialDraft.table_key !== 'expenses' ? initialDraft.table_key : undefined);
  const [includeSupport, setIncludeSupport] = useState(false);
  const status = useQuery({ queryKey: ['unified-finance-status'], queryFn: getUnifiedFinanceStatus,
    refetchInterval: visible ? 30_000 : false, refetchIntervalInBackground: false });
  const batches = useQuery({ queryKey: ['unified-finance-batches'], queryFn: getUnifiedFinanceBatches,
    staleTime: Infinity, refetchOnWindowFocus: false, refetchOnReconnect: false });
  const catalog = useQuery({ queryKey: ['unified-finance-catalog'], queryFn: getUnifiedFinanceCatalog,
    staleTime: Infinity, refetchOnWindowFocus: false, refetchOnReconnect: false });
  const queryClient = useQueryClient();
  const latest = status.data?.latest_batch || status.data?.batch;
  const reviewed = status.data && 'reviewed_batch' in status.data ? status.data.reviewed_batch : latest;
  const latestId = reviewed ? String(reviewed.id) : '';
  const batchId = selectedBatch || automaticBatch;
  const requestedYear = yearSelection?.batchId === batchId ? yearSelection.year : undefined;
  const filterMatches = monthFilter?.batchId === batchId && monthFilter?.year === requestedYear;
  const fromMonth = filterMatches ? monthFilter?.from || '' : '';
  const toMonth = filterMatches ? monthFilter?.to || '' : '';
  const version = dataVersion;
  const publishedVersion = status.data?.active_version_id || status.data?.published_version_id;
  const statusFingerprint = financeStatusFingerprint(status.data);
  const waitingForRefresh = statusFingerprint !== acceptedStatus || requestedRefresh !== acceptedRefresh;
  useEffect(() => {
    const changed = () => setVisible(document.visibilityState !== 'hidden');
    document.addEventListener('visibilitychange', changed);
    return () => document.removeEventListener('visibilitychange', changed);
  }, []);
  useEffect(() => {
    try {
      if (Object.keys(drafts).length) sessionStorage.setItem(draftStorageKey, JSON.stringify(Object.values(drafts)));
      else sessionStorage.removeItem(draftStorageKey);
      setDraftStorageFailed(false);
    } catch { setDraftStorageFailed(true); }
  }, [drafts, draftStorageKey]);
  useEffect(() => {
    if (!editing) return;
    const protectDrafts = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ''; };
    window.addEventListener('beforeunload', protectDrafts);
    return () => window.removeEventListener('beforeunload', protectDrafts);
  }, [editing]);
  useEffect(() => {
    if (!visible || editing || !statusFingerprint || !waitingForRefresh) return;
    if (!selectedBatch) {
      if (automaticBatch && automaticBatch !== latestId) {
        setYearSelection(current => current?.batchId === automaticBatch ? { ...current, batchId: latestId } : current);
        setMonthFilter(current => current?.batchId === automaticBatch ? { ...current, batchId: latestId } : current);
      }
      setAutomaticBatch(latestId);
    }
    if (acceptedStatus && statusFingerprint !== acceptedStatus) {
      queryClient.invalidateQueries({ queryKey: ['unified-finance-batches'] });
      queryClient.invalidateQueries({ queryKey: ['unified-finance-catalog'] });
    }
    setAcceptedStatus(statusFingerprint);
    setAcceptedRefresh(requestedRefresh);
    setDataVersion(value => value + 1);
  }, [visible, editing, statusFingerprint, waitingForRefresh, selectedBatch, automaticBatch, latestId, acceptedStatus, requestedRefresh, queryClient]);
  const monthRangeInvalid = !!fromMonth && !!toMonth && fromMonth > toMonth;
  const months = useQuery({
    queryKey: ['unified-finance-results', batchId, version, 'reports_monthly', requestedYear, fromMonth, toMonth],
    queryFn: () => getUnifiedFinanceResults(batchId, { table_key: 'reports_monthly', limit: 100,
      year: requestedYear, from_month: fromMonth || undefined, to_month: toMonth || undefined }),
    enabled: !!batchId && !monthRangeInvalid && visible && ['monthly', 'operating'].includes(activeTab),
    staleTime: Infinity, refetchOnWindowFocus: false, refetchOnReconnect: false,
  });
  const selectedYear = months.data?.selected_year ?? requestedYear ?? months.data?.report_year;
  const openAmount: OpenAmount = (metric, month) => {
    if (!months.data || String(months.data.batch_id) !== batchId) return;
    const selection = financeDrilldownScope(String(months.data.batch_id), metric, selectedYear, fromMonth, toMonth, month);
    if (selection) setAmountSelection(selection);
  };
  const yearOptions = [...new Set([...(months.data?.available_years || []), months.data?.report_year, selectedYear]
    .filter((year): year is number => typeof year === 'number' && Number.isInteger(year)))].sort((a, b) => b - a);
  const monthOptions = selectedYear === undefined ? [] : Array.from({ length: 12 }, (_, index) => ({
    value: `${selectedYear}-${String(index + 1).padStart(2, '0')}`, label: `${index + 1}月`,
  }));
  const changeMonthFilter = (from: string, to: string) => {
    if (selectedYear !== undefined) setYearSelection({ batchId, year: selectedYear });
    setMonthFilter({ batchId, year: selectedYear, from, to });
  };
  const tableFor = (key: string) => catalog.data?.tables.find(table => table.table_key === key);
  const allCatalog = [...(catalog.data?.tables || []), ...(includeSupport ? catalog.data?.support_tables || [] : [])];
  const filteredCatalog = allCatalog.filter(table => (!catalogClass || table.classification === catalogClass)
    && (!catalogSearch || `${table.name} ${table.table_key}`.toLowerCase().includes(catalogSearch.toLowerCase())));
  const batchOptions = useMemo(() => {
    const available = [...(batches.data?.batches || status.data?.batches || []), ...(latest ? [latest] : []), ...(reviewed ? [reviewed] : [])];
    return [...new Map(available.map(batch => [String(batch.id), batch])).values()].map(batch => ({ value: String(batch.id),
      label: `${batch.cutoff || batch.as_of || batch.created_at || batch.id} · ${STATE_LABELS[financeBatchReviewState(batch)] || financeBatchReviewState(batch)}` }));
  }, [status.data, batches.data, latest, reviewed]);
  const currentBatch = (batches.data?.batches || status.data?.batches)?.find(batch => String(batch.id) === batchId) || (String(latest?.id) === batchId ? latest : String(reviewed?.id) === batchId ? reviewed : undefined);
  const downloadArchive = useMutation({
    mutationFn: async () => ({ blob: await getUnifiedFinanceArchive(batchId), selectedId: batchId }),
    onSuccess: ({ blob, selectedId }) => {
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url; link.download = `unified-finance-batch-${selectedId}.json.gz`;
      link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
    onError: () => message.error('本批依据暂时无法下载，请确认归档已经生成后重试。'),
  });
  const refresh = async () => {
    await status.refetch();
    setRequestedRefresh(value => value + 1);
    if (!editing) { batches.refetch(); catalog.refetch(); }
  };
  const draftContext: DraftState = {
    drafts, saving,
    update: (key, draft) => setDrafts(current => { const next = { ...current }; if (draft) next[key] = draft; else delete next[key]; return next; }),
    markSaving: (key, pending) => setSaving(current => { const next = new Set(current); if (pending) next.add(key); else next.delete(key); return next; }),
    requestRefresh: () => setRequestedRefresh(value => value + 1),
  };
  const noBatch = <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={status.data?.message || '尚未建立试算批次。采集并核对资料后，这里会显示真实结果。'} />;
  const monthlyPanel = <Space direction="vertical" className="uf-full-width" size="middle">
    <Space wrap><label>年度 <Select aria-label="选择核算年度" value={selectedYear} placeholder="读取年度" style={{ width: 110 }}
      options={yearOptions.map(year => ({ value: year, label: `${year}年` }))} onChange={year => setYearSelection({ batchId, year })} /></label>
      <label>起始月份 <Select aria-label="起始月份" value={fromMonth || undefined} placeholder="不限" allowClear style={{ width: 100 }}
        options={monthOptions} onChange={value => changeMonthFilter(value || '', toMonth)} /></label>
      <label>结束月份 <Select aria-label="结束月份" value={toMonth || undefined} placeholder="不限" allowClear style={{ width: 100 }}
        options={monthOptions} onChange={value => changeMonthFilter(fromMonth, value || '')} /></label>
      <Button onClick={() => changeMonthFilter('', '')}>全年</Button></Space>
    <Text type="secondary">按所选批次查看年度数据；查看历史批次时保留当时的结果。</Text>
    {monthRangeInvalid ? <Alert type="warning" message="起始月份不能晚于结束月份。" /> : months.isError ? <Alert type="error" message={resultError(months.error)} /> : <>
      {!!months.data?.missing_months?.length && <Alert type="warning" showIcon
        message="所选期间有月份未收录，以下合计只含已列月份。"
        description={'未收录月份 ' + months.data.missing_months.join('、')} />}
      {months.data?.overall_incomplete && <Alert type="warning" showIcon
        message="本批资料尚未齐全，完整汇总仍待核实。"
        description={months.data.message || '下方仅显示已采集范围。待核金额没有按 0 计算，也不能据此认定完整利润。'} />}
      <MonthResults data={months.data} loading={months.isFetching} onAmount={openAmount} />
      <Text type="secondary">房租和人工已计入期间费用。固定费用含房租，两列不再相加。</Text>
      <OperatingSummary data={months.data} onAmount={openAmount} />
    </>}
  </Space>;

  const catalogPanel = <Space direction="vertical" className="uf-full-width" size="middle">
    {!!catalog.data?.directories?.length && <Space wrap><Text>飞书总目录：</Text>{catalog.data.directories.map(directory => safeFinanceLink(directory.feishu_url)
      ? <a key={directory.table_key} href={safeFinanceLink(directory.feishu_url)} target="_blank" rel="noopener noreferrer">{directory.name || ({ finance_results_directory: '核心财务', business_sources_directory: '业务来源', tools_status_directory: '工具状态' }[directory.table_key] || '结果目录')}</a> : null)}</Space>}
    <Paragraph type="secondary">{catalog.data?.result_table_count ?? '—'} 张独立结果表。一个标签对应一个物理表，同一笔费用始终只计一次。</Paragraph>
    <Space wrap><Input.Search placeholder="查表名" aria-label="查找结果表" allowClear value={catalogSearch} onChange={event => setCatalogSearch(event.target.value)} style={{ width: 230 }} />
      <Select aria-label="筛选表分类" placeholder="全部分类" allowClear value={catalogClass} onChange={setCatalogClass} style={{ width: 150 }} options={['财务直接', '来源', '非财务'].map(value => ({ value, label: value }))} />
      <Button onClick={() => setIncludeSupport(value => !value)}>{includeSupport ? '收起计算与复核目录' : '计算与复核目录'}</Button></Space>
    <Table rowKey="table_key" size="small" loading={catalog.isFetching} dataSource={filteredCatalog} scroll={{ x: 850 }} pagination={{ pageSize: 20, showSizeChanger: false }} columns={[
      { title: '结果表', dataIndex: 'name', width: 300 }, { title: '分类', dataIndex: 'classification', width: 100, render: value => value || '计算 / 控制' },
      { title: '所在分组', dataIndex: 'base_key', render: value => BASE_LABELS[value] || value, width: 110 },
      { title: '飞书状态', render: (_, table) => <StatusTag state={table.binding_status || 'not_provisioned'} />, width: 150 },
      { title: '查看', render: (_, table) => <Space><Button size="small" onClick={() => setInspectTable(table.table_key)}>本批结果</Button>
        {safeFinanceLink(table.feishu_url) ? <a href={safeFinanceLink(table.feishu_url)} target="_blank" rel="noopener noreferrer">飞书表</a> : <Text type="secondary">链接待建立</Text>}
        {safeFinanceLink(table.retained_notes_url) && <a href={safeFinanceLink(table.retained_notes_url)} target="_blank" rel="noopener noreferrer">保留的备注</a>}</Space> },
    ]} expandable={{ expandedRowRender: table => <Descriptions size="small" column={1} items={[
      { key: 'sources', label: '资料来源', children: table.source_datasets?.join('、') || '同批次计算与复核记录' },
      { key: 'mode', label: '用途', children: table.read_only ? '只读状态，不能修改业务记录。' : '核对结果；只允许补充你的备注。' },
    ]} /> }} />
    {inspectTable && (batchId ? <Card size="small" title="所选表的本批结果" extra={<Button size="small" onClick={() => setInspectTable(undefined)}>收起</Button>}>
      <DetailResults batchId={batchId} version={version} active={visible && activeTab === 'catalog'} table={[...(catalog.data?.tables || []), ...(catalog.data?.support_tables || [])].find(table => table.table_key === inspectTable)} />
    </Card> : noBatch)}
  </Space>;

  if (status.isLoading || catalog.isLoading) return <div className="uf-page"><Spin tip="正在读取财务批次与目录"><div style={{ minHeight: 180 }} /></Spin></div>;
  return <FinanceDrafts.Provider value={draftContext}><div className="uf-page">
    <div className="uf-page-heading"><div><Title level={3} style={{ margin: 0 }}>统一财务核对</Title><Text type="secondary">每个总数都能查到月份、订单和费用。</Text></div>
      <Space><Tag color="blue">并行试算</Tag><Button icon={<ReloadOutlined />} onClick={refresh}>刷新</Button></Space></div>
    {(status.isError || catalog.isError) && <Alert className="uf-alert" type="error" showIcon message={resultError(status.error || catalog.error)} action={<Button onClick={refresh}>重试</Button>} />}
    {editing && <Alert className="uf-alert" type="info" showIcon message={periodEditing ? '月结说明正在填写，当前批次保持不变。' : saving.size ? '正在保存备注，当前来源保持不变。' : `有 ${draftCount} 条备注尚未保存，当前来源保持不变。`}
      description={periodEditing ? '完成本次操作或清空月结说明后再切换批次。' : draftStorageFailed ? '浏览器暂时不能保留草稿，请保存后再离开页面。' : waitingForRefresh ? '有新结果等待更新。先保存备注，再自动载入；草稿不会套到新批次。' : '切换表页不会丢失草稿；保存后再切换批次。'} />}
    <Card size="small" className="uf-batch-card">
      <div className="uf-result-heading"><Space wrap><Text strong>查看批次</Text><Select aria-label="选择财务批次" style={{ minWidth: 260 }} value={batchId || undefined}
        placeholder="尚无批次" options={batchOptions} disabled={editing} onChange={setSelectedBatch} /><StatusTag state={financeBatchReviewState(currentBatch)} />
        {selectedBatch ? <Button size="small" disabled={editing} onClick={() => { setSelectedBatch(undefined); setAutomaticBatch(latestId); }}>跟随已复算批次</Button> : <Text type="secondary">自动跟随已复算批次</Text>}{latest && latest.id !== reviewed?.id && <Text type="warning">第{latest.id}批尚未通过复算，{reviewed ? `最近通过的是第${reviewed.id}批` : '暂时没有可用结果'}</Text>}</Space>
        <Space wrap><Text type="secondary">待处理备注：{status.data?.pending_notes_count ?? '—'}{status.data?.attention_notes_count ? `，需补充说明：${status.data.attention_notes_count}` : ''}</Text>
          <Button size="small" icon={<DownloadOutlined />} disabled={!batchId} loading={downloadArchive.isPending} onClick={() => downloadArchive.mutate()}>下载本批依据</Button></Space></div>
      <div className="uf-version-line"><span>资料截至：{currentBatch?.cutoff || currentBatch?.as_of || '未登记'}</span>
        <span>已发布版本：{publishedVersion || '尚未发布'}</span><span>来源版本：{currentBatch?.source_version || '未登记'}</span>
        {status.data?.recalculation && <span>自动核对：{({ idle: '已处理现有变更', pending: '变更已排队', running: '正在核对',
          retry_wait: '等待自动重试', needs_attention: '重试后仍有问题，处理结果已保留', queue_unavailable: '队列读取失败' } as Record<string, string>)[status.data.recalculation.state || 'idle'] || '等待处理'}</span>}</div>
      {status.data?.production_unchanged === true && <Text type="secondary">当前为独立试算，原账目和原页面继续保留。</Text>}
    </Card>
    <Tabs activeKey={activeTab} onChange={setActiveTab} items={[
      { key: 'monthly', label: '月度经营', children: batchId ? monthlyPanel : noBatch },
      { key: 'operating', label: '经营状况', children: batchId ? monthlyPanel : noBatch },
      { key: 'parameters', label: '财务参数', children: batchId && activeTab==='parameters' ? <IncomeParameters batchId={batchId} /> : noBatch },
      { key: 'periods', label: '月结记录', children: batchId ? <PeriodRecords batchId={batchId} version={version} active={visible && activeTab === 'periods'} cutoff={currentBatch?.cutoff || currentBatch?.as_of} onEditing={setPeriodEditing} /> : noBatch },
      { key: 'cash', label: '资产与剩余流水', children: batchId ? <Space direction="vertical" className="uf-full-width" size="middle">
        {cashTableKey==='calculation_17' && <Alert type="info" message="只统计有日期的已导入流水。扣除划转后的净额仍含跨月结算和非经营款，差额用于核对，不计入利润。" />}
        {cashTableKey==='calculation_19' && <Alert type="info" message="按同日自动取数记录的更新时间核对。仅供定位差额，仍需完整原账单确认余额。"/>}
        <Select aria-label="选择资金结果" value={cashTableKey} onChange={setCashTableKey} options={[{ value: 'assets', label: '账户与资产来源' }, { value: 'cashflow', label: '预计支出与剩余流水' }, {value:'calculation_17',label:'现金与利润月核对'},{value:'calculation_19',label:'余额与流水时点核对'}]} style={{ width: 240 }} />
        <Text type="secondary">逐账户显示各自的来源日期；预计支出与实际账户余额分开核对。</Text>
        <DetailResults batchId={batchId} version={version} active={visible && activeTab === 'cash'} table={tableFor(cashTableKey) || catalog.data?.support_tables.find(t=>t.table_key===cashTableKey)} accounts />
      </Space> : noBatch },
      { key: 'expenses', label: '逐笔费用', children: batchId ? <Space direction="vertical" className="uf-full-width" size="middle">
        <Text type="secondary">只填“你的备注”；处理结果由系统更新，备注不会直接改金额或凭证。</Text>
        <DetailResults batchId={batchId} version={version} active={visible && activeTab === 'expenses'} table={tableFor('expenses')} />
      </Space> : noBatch },
      { key: 'classification', label: '分类与支出核对', children: batchId ? <Space direction="vertical" className="uf-full-width" size="middle">
        <Text>分类规则统一控制计算。每笔支出显示费用、核销、预留或资金往来的去向；待核金额单独列出。</Text>
        <Tabs activeKey={classificationView} onChange={setClassificationView} items={[
        { key: 'coverage', label: '分类费用覆盖', children: <Space direction="vertical" className="uf-full-width">
          <Text>每类费用单独列账。付款核销请查看付款表。</Text>
          <Select aria-label="选择费用分类表" value={coverageTable} onChange={setCoverageTable} style={{ width: 260 }}
            options={(catalog.data?.support_tables || []).filter(t => t.table_key.startsWith('coverage_')).map(t => ({ value: t.table_key, label: t.name }))} />
          <DetailResults batchId={batchId} version={version} active={visible && activeTab === 'classification' && classificationView === 'coverage'} table={catalog.data?.support_tables.find(t => t.table_key === coverageTable)} />
        </Space> },
        { key:'monthly', label:'每月分类费用', children:<Space direction="vertical" className="uf-full-width" size="middle">
        <DetailResults batchId={batchId} version={version} active={visible && activeTab === 'classification' && classificationView === 'monthly'} table={catalog.data?.support_tables.find(t => t.table_key === 'calculation_10')} />
        <Text>展开明细可查看计算依据。待核销款项单列，不重复计入成本。</Text>
        <Collapse items={[{key: 'formulas', label: '查看统一计算规则', children:
          <DetailResults batchId={batchId} version={version} active={visible && activeTab === 'classification' && classificationView === 'monthly'} table={catalog.data?.support_tables.find(t => t.table_key === 'control_07')} />
        }]} />
        </Space> },
        { key:'pending', label:'待核销款项', children:
          <DetailResults batchId={batchId} version={version} active={visible && activeTab === 'classification' && classificationView === 'pending'} table={catalog.data?.support_tables.find(t => t.table_key === 'foundation_25')} /> },
        { key:'purchase', label:'采购分摊', children:<Space direction="vertical" className="uf-full-width" size="middle">
          <Text>跨年账单先分账期，再按对应订单分摊。合计只加“本单分摊”，整票和本期总额仅供核对。付款不重复扣费。</Text>
          <DetailResults batchId={batchId} version={version} active={visible && activeTab === 'classification' && classificationView === 'purchase'} table={catalog.data?.support_tables.find(t => t.table_key === 'calculation_11')} />
        </Space> },
        { key:'flows', label:'分类与逐笔流水', children:<Space direction="vertical" className="uf-full-width" size="middle">
        <DetailResults batchId={batchId} version={version} active={visible && activeTab === 'classification' && classificationView === 'flows'} table={catalog.data?.support_tables.find(t => t.table_key === 'foundation_24')} onCategorySelect={setClassificationCategory} />
        <Space wrap><Text>下方明细：{classificationCategory || '全部分类'}</Text>
          {classificationCategory && <Button onClick={() => setClassificationCategory(undefined)}>查看全部分类</Button>}
          <Input type="month" aria-label="核对月份" value={classificationMonth} onChange={e => setClassificationMonth(e.target.value)} style={{ width: 170 }} />
          <Select aria-label="核对范围" value={classificationReviewOnly} onChange={setClassificationReviewOnly} style={{ width: 160 }} options={[{ value: false, label: '全部流水' }, { value: true, label: '仅待核明细' }]} />
        </Space>
        <DetailResults batchId={batchId} version={version} active={visible && activeTab === 'classification' && classificationView === 'flows'} table={catalog.data?.support_tables.find(t => t.table_key === 'foundation_02')}
          category={classificationCategory} month={classificationMonth} reviewOnly={classificationReviewOnly} />
        </Space> }]} />
      </Space> : noBatch },
      { key: 'checks', label: <span><CheckCircleOutlined /> 复核与版本</span>, children: batchId ? <Space direction="vertical" className="uf-full-width" size="middle">
        <Descriptions size="small" bordered column={2} items={[
          { key: 'id', label: '本次批次', children: batchId }, { key: 'state', label: '处理状态', children: <StatusTag state={financeBatchReviewState(currentBatch)} /> },
          { key: 'formula', label: '计算规则版本', children: currentBatch?.formula_version || '未登记' },
          { key: 'verified', label: '计算复核时间', children: currentBatch?.verified_at || '尚无完整复核时间记录' },
        ]} /><CheckResults batchId={batchId} version={version} active={visible && activeTab === 'checks'} />
      </Space> : noBatch },
      { key: 'catalog', label: <span><FileSearchOutlined /> 全部结果表</span>, children: catalogPanel },
    ]} />
    {amountSelection && <AmountDetails key={JSON.stringify(amountSelection)} selection={amountSelection} onClose={() => setAmountSelection(undefined)} />}
  </div></FinanceDrafts.Provider>;
}
