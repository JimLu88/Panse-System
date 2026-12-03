import { useEffect, useState } from 'react';
import { Alert, Button, Card, DatePicker, Form, Input, InputNumber, Modal, Select, Space, Table, Tag, Typography, Upload, message } from 'antd';
import dayjs, { Dayjs } from 'dayjs';
import { api } from '../api/base';

type PriceRow = { item_id: string; sku_id: string; sku_code: string | null; product_name: string; spec: string;
  original_target: string | null; target_price: string | null; actual_signup_price: string | null;
  official_discount: string | null; new_single_discount: string | null; status: string; issues: string[]; formula: string };
type Config = { series: string; name: string; tier: string; start_at: string; end_at: string; activation: string;
  divisor: string; official_rate: string; official_rounding: string; window_source: string; official_rule_source: string };
type Version = { id: string; revision: number; config: Config; rows?: PriceRow[]; erp_price_version?: string;
  platform_evidence?: Record<string, unknown>[]; summary: Record<string, number>; created_at: string; executions?: { item_id:string; sku_id:string; status:string; effective_at:string|null }[] };
type Rule = { name: string; start_date: string; end_date: string; mode: 'full' | 'normal'; estimate_rate: string };
type FeeRow = { order_no: string; order_date: string; old_platform_cost: string; new_platform_cost: string; profit_change: string;
  detail: { actual: string; reserve: string; unreceived: string; basis: string; issues: string[] } };
const root = '/api/campaigns/temporary';
const amount = (v: string | number | null | undefined) => v == null ? '—' : Number(v).toFixed(2);
const failure = (e: unknown) => message.error((e as { response?: { data?: { detail?: string } } })?.response?.data?.detail || '未保存，请刷新查看');

export default function TemporaryCampaignPanel() {
  const [month, setMonth] = useState<Dayjs>(dayjs());
  const [versions, setVersions] = useState<Version[]>([]);
  const [selected, setSelected] = useState<Version | null>(null);
  const [loading, setLoading] = useState(false);
  const [editor, setEditor] = useState(false);
  const [form] = Form.useForm();
  const [policyId, setPolicyId] = useState<string | null>(null);
  const [rules, setRules] = useState<Rule[]>([]);
  const [ruleEditor, setRuleEditor] = useState(false);
  const [ruleForm] = Form.useForm();
  const [calculationId, setCalculationId] = useState<string | null>(null);
  const [calculationSummary, setCalculationSummary] = useState<{ orders: number; changed: number; profit_change: string } | null>(null);
  const [feeRows, setFeeRows] = useState<FeeRow[]>([]);
  const [feeOpen, setFeeOpen] = useState(false);
  const [previewTime, setPreviewTime] = useState<Dayjs>(dayjs());
  const [previewText, setPreviewText] = useState('');
  const [receiptRow, setReceiptRow] = useState<PriceRow | null>(null);
  const [receiptForm] = Form.useForm();
  const [coverageOrder, setCoverageOrder] = useState<string | null>(null);
  const [coverageId, setCoverageId] = useState<string | null>(null);
  const [coverageEvidence, setCoverageEvidence] = useState('');
  const [feeVersions, setFeeVersions] = useState<{id:string;revision:number}[]>([]);
  const [importedEvidence, setImportedEvidence] = useState<Record<string,unknown>[] | null>(null);
  const [signupEdits, setSignupEdits] = useState<Record<string, string>>({});

  const refresh = async () => {
    const [v, p] = await Promise.all([api.get<Version[]>(`${root}/versions`), api.get(`${root}/coupon-policy`)]);
    setVersions(v.data); setPolicyId(p.data.policy?.id || null); setRules(p.data.policy?.windows || []);
    setCalculationId(p.data.calculation?.id || null); setCalculationSummary(p.data.calculation?.summary || null);
  };
  useEffect(() => { refresh().catch(failure); }, []);
  const openVersion = async (id: string) => {
    setLoading(true);
    try { setSelected((await api.get<Version>(`${root}/versions/${id}`)).data); setSignupEdits({}); }
    catch (e) { failure(e); } finally { setLoading(false); }
  };
  const edit = (v?: Version) => {
    if (!v) setSelected(null);
    const c = v?.config;
    form.setFieldsValue(c ? { ...c, range: [dayjs(c.start_at), dayjs(c.end_at).subtract(1, 'second')], rate: Number(c.official_rate)*100 } :
      { series: `temporary-${Date.now()}`, name: '', tier: 'mid', range: [month.startOf('month'), month.endOf('month').millisecond(0)],
        activation: 'after_success', divisor: '0.90', rate: 10, official_rounding: 'ceil_yuan', window_source: '', official_rule_source: '' });
    setImportedEvidence(null); setEditor(true);
  };
  const save = async () => {
    const data = await form.validateFields(); setLoading(true);
    try {
      const { range, rate, ...base } = data;
      const config = { ...base, official_rate: String(rate/100), start_at: range[0].format('YYYY-MM-DDTHH:mm:ssZ'),
        end_at: range[1].add(1, 'second').format('YYYY-MM-DDTHH:mm:ssZ') };
      const evidence = importedEvidence || selected?.platform_evidence || [];
      const next = await api.post<Version>(`${root}/versions`, { config, platform_evidence: evidence, previous_id: selected?.id || null });
      setSelected(next.data); setEditor(false); await refresh(); message.success('已保存新版本，旧版保留');
    } catch (e) { failure(e); } finally { setLoading(false); }
  };
  const savePrices = async () => {
    if (!selected) return; setLoading(true);
    try {
      const previous = new Map((selected.platform_evidence || []).map(x => [`${x.item_id}:${x.sku_id}`, x]));
      const evidence = (selected.rows || []).map(r => {
        const key = `${r.item_id}:${r.sku_id}`;
        return { ...(previous.get(key) || {}), item_id: r.item_id, sku_id: r.sku_id,
          signup_price: signupEdits[key] ?? r.actual_signup_price,
          ...(signupEdits[key] != null ? { price_source: 'ERP人工录入本场报名价', official_discount: undefined } : {}) };
      });
      const next = await api.post<Version>(`${root}/versions`, { config: selected.config, platform_evidence: evidence, previous_id: selected.id });
      setSelected(next.data); setSignupEdits({}); await refresh(); message.success('已重新计算，旧版保留');
    } catch (e) { failure(e); } finally { setLoading(false); }
  };
  const download = async () => {
    if (!selected) return;
    try {
      const response = await api.get(`${root}/versions/${selected.id}/summary.csv`, { responseType: 'blob' });
      const url = URL.createObjectURL(response.data); const a = document.createElement('a');
      a.href = url; a.download = `${selected.config.name}-V${selected.revision}.csv`; a.click(); URL.revokeObjectURL(url);
    } catch (e) { failure(e); }
  };
  const saveRule = async () => {
    const data = await ruleForm.validateFields(); setLoading(true);
    try {
      const newRule: Rule = { name: data.name, start_date: data.range[0].format('YYYY-MM-DD'), end_date: data.range[1].format('YYYY-MM-DD'),
        mode: data.mode, estimate_rate: String(data.rate/100) };
      const nextRules = [...rules.filter((_, i) => i !== data.index), newRule].sort((a,b) => a.start_date.localeCompare(b.start_date));
      await api.post(`${root}/coupon-policy`, { windows: nextRules, previous_id: policyId });
      setRuleEditor(false); await refresh(); message.success('日期规则已保存，旧版本保留');
    } catch (e) { failure(e); } finally { setLoading(false); }
  };
  const recalculate = async () => {
    setLoading(true);
    try { await api.post(`${root}/recalculate-fees`, { previous_id: calculationId }, { timeout: 120000 }); await refresh(); message.success('已重算并保留旧结果'); }
    catch (e) { failure(e); } finally { setLoading(false); }
  };
  const openFees = async () => {
    if (!calculationId) return;
    try { setFeeRows((await api.get(`${root}/fee-calculations/${calculationId}`)).data.rows); setFeeVersions((await api.get(`${root}/fee-calculations`)).data); setFeeOpen(true); }
    catch (e) { failure(e); }
  };
  const previewDiscount = async (r:PriceRow) => {
    if (!selected) return;
    try {const v=(await api.get(`${root}/versions/${selected.id}/discount-at`,{params:{item_id:r.item_id,sku_id:r.sku_id,at:previewTime.format('YYYY-MM-DDTHH:mm:ssZ')}})).data;
      setPreviewText(`${v.basis==='normal'?'正常ERP价':'已执行临时价'}：目标 ${amount(v.target_price)} 元，单品立减 ${amount(v.single_discount)} 元`);
    } catch(e){failure(e);}
  };
  const saveReceipt = async () => {
    if (!selected || !receiptRow) return;
    try {
      const v = await receiptForm.validateFields();
      await api.post(`${root}/versions/${selected.id}/executions`, { ...v, item_id:receiptRow.item_id, sku_id:receiptRow.sku_id,
        modified_at:v.modified_at?.format('YYYY-MM-DDTHH:mm:ssZ'), signup_price:receiptRow.actual_signup_price,
        single_discount:receiptRow.new_single_discount });
      setReceiptRow(null); await openVersion(selected.id); message.success('回执已保存');
    } catch(e) { failure(e); }
  };
  const openCoverage = async (orderNo:string) => {
    try { const r = await api.get(`${root}/fee-coverage/${orderNo}`); setCoverageId(r.data.coverage?.id || null);
      setCoverageEvidence(''); setCoverageOrder(orderNo); } catch(e) { failure(e); }
  };
  const saveCoverage = async () => {
    if (!coverageOrder || !coverageEvidence.trim()) { message.error('请填写核齐依据'); return; }
    try { await api.post(`${root}/fee-coverage/${coverageOrder}`, {evidence_ref:coverageEvidence,previous_id:coverageId});
      setCoverageOrder(null); message.success('已确认；新账单变化后会重新待核。请重算查看费用。'); } catch(e) { failure(e); }
  };
  const visible = versions.filter(v => dayjs(v.config.start_at).isBefore(month.add(1,'month').startOf('month')) && dayjs(v.config.end_at).isAfter(month.startOf('month')));
  return <Space direction="vertical" size="middle" style={{ width:'100%' }}>
    <Space wrap><Typography.Title level={4} style={{ margin:0 }}>临时活动调价</Typography.Title>
      <DatePicker picker="month" value={month} allowClear={false} onChange={v => { if (v) setMonth(v); }} />
      <Button onClick={() => edit()}>新建调价单</Button>
      <Typography.Text type="secondary">按活动日期生效，到期恢复正常价；旧记录保留。</Typography.Text></Space>
    <Table rowKey="id" size="small" dataSource={visible} pagination={{pageSize:8}} loading={loading} columns={[
      {title:'活动',dataIndex:['config','name']}, {title:'开始',render:(_,r:Version) => dayjs(r.config.start_at).format('MM-DD HH:mm')},
      {title:'结束',render:(_,r:Version) => dayjs(r.config.end_at).subtract(1,'second').format('MM-DD HH:mm')},
      {title:'版本',render:(_,r:Version) => `V${r.revision}`}, {title:'已算 / 待处理',render:(_,r:Version) => `${r.summary.calculated||0} / ${r.summary.blocked||0}`},
      {title:'查看',render:(_,r:Version) => <Button size="small" onClick={() => openVersion(r.id)}>打开</Button>},
    ]}/>
    {selected && <Card size="small" title={`${selected.config.name} · V${selected.revision}`} extra={<Space><Button onClick={() => edit(selected)}>修改日期 / 规则</Button><Button onClick={savePrices} loading={loading}>重新计算并留旧版</Button><Button onClick={download}>导出汇总</Button></Space>}>
      <Alert type="info" showIcon message="保持报名价，优先减少单品立减。计算完成不代表淘宝已修改。" style={{marginBottom:12}}/>
      <Table rowKey={r=>`${r.item_id}:${r.sku_id}`} size="small" dataSource={selected.rows} pagination={{pageSize:15}} scroll={{x:1200}}
        expandable={{expandedRowRender:r=><Space direction="vertical"><span>商家编码：{r.sku_code||'待核'}　商品ID：{r.item_id}　SKU ID：{r.sku_id}</span><span>{r.formula}　价格版本：{selected.erp_price_version}</span><Space><DatePicker showTime value={previewTime} allowClear={false} onChange={v=>{if(v)setPreviewTime(v);}}/><Button onClick={()=>previewDiscount(r)}>按此时间试算</Button><span>{previewText}</span></Space></Space>}}
        columns={[{title:'商品 / 规格',width:280,render:(_,r:PriceRow)=><>{r.product_name}<br/><Typography.Text type="secondary">{r.spec}</Typography.Text></>},
          {title:'原目标',dataIndex:'original_target',render:amount},{title:'临时目标',dataIndex:'target_price',render:amount},
          {title:'本场报名价',width:130,render:(_,r:PriceRow)=><InputNumber aria-label={`报名价 ${r.sku_id}`} min={0.01} precision={2} value={Number(signupEdits[`${r.item_id}:${r.sku_id}`] ?? r.actual_signup_price)||null} onChange={v=>{if(v!=null)setSignupEdits(s=>({...s,[`${r.item_id}:${r.sku_id}`]:String(v)}));}}/>},
          {title:'官方立减',dataIndex:'official_discount',render:amount},{title:'新单品立减',dataIndex:'new_single_discount',render:amount},
          {title:'执行',width:130,render:(_,r:PriceRow)=>{const e=selected.executions?.filter(e=>e.item_id===r.item_id&&e.sku_id===r.sku_id).slice(-1)[0]; return <Space direction="vertical"><span>{({success:'已成功',failed:'失败',unknown:'待核实',in_progress:'在途'} as Record<string,string>)[e?.status||'']||'未执行'}</span><Button size="small" onClick={()=>{receiptForm.setFieldsValue({request_id:`receipt-${Date.now()}`,status:'unknown',evidence_ref:'',modified_at:dayjs()});setReceiptRow(r);}}>登记回执</Button></Space>;}},
          {title:'结果',width:200,render:(_,r:PriceRow)=>r.issues.length?<Typography.Text type="danger">{r.issues.join('；')}</Typography.Text>:<Tag color="blue">已计算，待平台执行</Tag>}]} />
    </Card>}
    <Card title="消费券由谁承担" size="small" extra={<Button onClick={()=>{ruleForm.setFieldsValue({index:-1,name:`${month.format('YYYY年M月')}消费券`,range:[month.startOf('month'),month.endOf('month')],mode:'full',rate:10});setRuleEditor(true);}}>新增日期规则</Button>}>
      <Typography.Paragraph>日期内按设置计算；日期外恢复原财务费率。实际扣费和未出账预留分开显示，不重复扣。</Typography.Paragraph>
      <Table size="small" rowKey={r=>r.start_date} dataSource={rules} pagination={false} columns={[
        {title:'日期',render:(_,r:Rule)=>`${r.start_date} 至 ${r.end_date}`},{title:'规则',render:(_,r:Rule)=>r.mode==='full'?'消费券全额承担':'正常分摊'},
        {title:'未出账预留',render:(_,r:Rule)=>`${Number(r.estimate_rate)*100}%`},
        {title:'设置',render:(_,r:Rule)=><Button size="small" onClick={()=>{ruleForm.setFieldsValue({...r,index:rules.indexOf(r),range:[dayjs(r.start_date),dayjs(r.end_date)],rate:Number(r.estimate_rate)*100});setRuleEditor(true);}}>修改</Button>},
      ]}/>
      <Space style={{marginTop:12}}><Button onClick={recalculate} loading={loading} disabled={!policyId}>重算全部并保留旧结果</Button>
        {calculationSummary && <Button onClick={openFees}>查看逐单变化（{calculationSummary.changed} 单有变化）</Button>}</Space>
    </Card>
    <Modal title="活动日期与调价规则" open={editor} onCancel={()=>setEditor(false)} onOk={save} confirmLoading={loading} width={640}>
      <Form form={form} layout="vertical"><Form.Item name="series" hidden><Input/></Form.Item>
        <Form.Item name="name" label="活动名称" rules={[{required:true}]}><Input/></Form.Item>
        <Form.Item name="range" label="起止时间（北京时间）" rules={[{required:true}]}><DatePicker.RangePicker showTime format="YYYY-MM-DD HH:mm:ss"/></Form.Item>
        <Form.Item name="tier" label="原目标价"><Select options={[{value:'mid',label:'ERP中促到手价'},{value:'big',label:'ERP大促到手价'}]}/></Form.Item>
        <Form.Item name="activation" label="生效方式"><Select options={[{value:'after_success',label:'平台修改成功后生效'},{value:'scheduled',label:'活动开始时生效（须有执行回执）'}]}/></Form.Item>
        <Space align="start"><Form.Item name="divisor" label="原价除以" rules={[{required:true}]}><Input/></Form.Item><Form.Item name="rate" label="官方立减 %" rules={[{required:true}]}><InputNumber min={0} max={99}/></Form.Item></Space>
        <Form.Item name="official_rounding" label="官方立减取整"><Select options={[{value:'ceil_yuan',label:'向上取整到元（本次活动）'},{value:'floor_cent',label:'向下取整到分'},{value:'half_up_cent',label:'四舍五入到分'},{value:'ceil_cent',label:'向上取整到分'}]}/></Form.Item>
        <Form.Item label="导入本场官方已报名结果"><Upload accept=".xlsx" showUploadList={false} beforeUpload={async file=>{
          const data=new FormData();data.append('file',file);
          try { const r=await api.post(`${root}/read-official-file`,data,{headers:{'Content-Type':'multipart/form-data'}});
            setImportedEvidence(r.data.rows);message.success(`已读入 ${r.data.rows.length} 个规格`); } catch(e){failure(e);} return false;
        }}><Button>选择官方结果表</Button></Upload>{importedEvidence && <span>已读入 {importedEvidence.length} 个规格</span>}</Form.Item>
        <Form.Item name="window_source" label="活动日期依据" rules={[{required:true}]}><Input placeholder="已确认活动记录或文件"/></Form.Item>
        <Form.Item name="official_rule_source" label="官方立减依据" rules={[{required:true}]}><Input placeholder="平台规则或已报名结果"/></Form.Item>
      </Form>
    </Modal>
    <Modal title="消费券承担日期" open={ruleEditor} onCancel={()=>setRuleEditor(false)} onOk={saveRule} confirmLoading={loading}>
      <Form form={ruleForm} layout="vertical"><Form.Item name="index" hidden><Input/></Form.Item>
        <Form.Item name="name" label="名称" rules={[{required:true}]}><Input/></Form.Item>
        <Form.Item name="range" label="起止日期" rules={[{required:true}]}><DatePicker.RangePicker/></Form.Item>
        <Form.Item name="mode" label="承担方式"><Select options={[{value:'full',label:'本店全额承担消费券'},{value:'normal',label:'正常分摊'}]}/></Form.Item>
        <Form.Item name="rate" label="账单未齐时预留比例 %" rules={[{required:true}]}><InputNumber min={0} max={99} precision={2}/></Form.Item>
      </Form>
    </Modal>
    <Modal title="消费券费用重算对照" open={feeOpen} onCancel={()=>setFeeOpen(false)} footer={null} width={1100}>
      <Typography.Paragraph>原始订单、流水和成交收入保留。核齐账单后，实际费用替换预留。</Typography.Paragraph>
      <Select style={{width:200,marginBottom:12}} placeholder="查看历史计算版本" options={feeVersions.map(v=>({value:v.id,label:`计算版本 V${v.revision}`}))} onChange={async id=>{try {setFeeRows((await api.get(`${root}/fee-calculations/${id}`)).data.rows);}catch(e){failure(e);}}}/>
      <Table size="small" rowKey="order_no" dataSource={feeRows.filter(r=>r.order_date?.startsWith(month.format('YYYY-MM')))} pagination={{pageSize:15}} scroll={{x:1000}} columns={[
        {title:'订单号',dataIndex:'order_no'},{title:'日期',dataIndex:'order_date'},{title:'旧费用',dataIndex:'old_platform_cost',render:amount},
        {title:'新费用',dataIndex:'new_platform_cost',render:amount},{title:'实际费用',render:(_,r:FeeRow)=>amount(r.detail.actual)},
        {title:'未出账预留',render:(_,r:FeeRow)=>amount(r.detail.reserve)},{title:'未到账货款',render:(_,r:FeeRow)=>amount(r.detail.unreceived)},
        {title:'说明',render:(_,r:FeeRow)=>r.detail.issues.join('；')},
        {title:'核对',render:(_,r:FeeRow)=><Button size="small" onClick={()=>openCoverage(r.order_no)}>确认账单核齐</Button>},
      ]}/>
    </Modal>
    <Modal title="登记平台执行结果" open={!!receiptRow} onCancel={()=>setReceiptRow(null)} onOk={saveReceipt}>
      <Typography.Paragraph>只记录已有平台结果，不会操作淘宝。成功回执必须与本版报名价、单品立减一致。</Typography.Paragraph>
      <Form form={receiptForm} layout="vertical"><Form.Item name="request_id" label="回执编号" rules={[{required:true}]}><Input/></Form.Item>
        <Form.Item name="status" label="结果"><Select options={[{value:'unknown',label:'待核实'},{value:'in_progress',label:'在途'},{value:'failed',label:'失败'},{value:'success',label:'已成功'}]}/></Form.Item>
        <Form.Item name="modified_at" label="实际修改成功时间"><DatePicker showTime/></Form.Item>
        <Form.Item name="evidence_ref" label="官方结果依据" rules={[{required:true}]}><Input/></Form.Item>
      </Form>
    </Modal>
    <Modal title={`确认账单核齐：${coverageOrder||''}`} open={!!coverageOrder} onCancel={()=>setCoverageOrder(null)} onOk={saveCoverage}>
      <Typography.Paragraph>确认本单全部扣费、返还和退款已核对。还有未到账或未出账的部分，请保留待核。</Typography.Paragraph>
      <Input.TextArea aria-label="核齐依据" value={coverageEvidence} onChange={e=>setCoverageEvidence(e.target.value)} placeholder="填写核对的账单、日期和结论"/>
    </Modal>
  </Space>;
}
