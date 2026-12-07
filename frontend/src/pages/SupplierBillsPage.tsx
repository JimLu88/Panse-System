import { useEffect, useState } from 'react';
import { Alert, Button, Card, Checkbox, Collapse, Form, Input, InputNumber, Modal, Select, Space, Table, Tag, Typography, Upload, message } from 'antd';
import { useSearchParams } from 'react-router-dom';
import { api } from '../api/base';

const root = '/api/supplier-bills';
const { Title, Text, Paragraph } = Typography;
const COST_COMPONENT_OPTIONS = [
  { value: '', label: '不拆入单品配件（整批核对）' },
  { value: 'glass', label: '玻璃（按下单月玻璃原预估比例拆入每单）' },
  { value: 'electric_rail', label: '电力轨道（按下单月电力轨道原预估比例拆入每单）' },
  { value: 'rock_slab', label: '岩板（按下单月岩板原预估比例拆入每单）' },
  { value: 'rail_led', label: '轨道灯带配件（按下单月轨道+灯带原预估比例拆入每单）' },
  { value: 'hardware', label: '五金灯带小件（按下单月滑轨/灯带/连接件原预估比例拆入每单）' },
];
type Bill = { id: string; revision: number; data: any; attachments: any[]; payments: any[]; questions: {field: string; message: string}[];
  status: string; posting_status: string; payment_months: string[]; paid_amount: string; history?: any[]; match_message?: string; possible_refunds?: any[];
  completion_valid?: boolean; next_step?: string; unpaid_amount?: string | null };

export default function SupplierBillsPage() {
  const [params, setParams] = useSearchParams();
  const [rows, setRows] = useState<Bill[]>([]);
  const [page, setPage] = useState(0);
  const [more, setMore] = useState(false);
  const [bill, setBill] = useState<Bill>();
  const [suppliers, setSuppliers] = useState<{id: number; name: string}[]>([]);
  const [busy, setBusy] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [form] = Form.useForm();
  const [preview, setPreview] = useState<{url: string; mime: string; name: string}>();
  const [candidates, setCandidates] = useState<any[]>([]);
  const [paymentOpen, setPaymentOpen] = useState(false);
  const [allocation, setAllocation] = useState<Record<number, string>>({});
  const [basis, setBasis] = useState('');
  const [transactionNo, setTransactionNo] = useState('');
  const [contract, setContract] = useState('');
  const [oldSource, setOldSource] = useState<number | null>(null);
  const [refundReview, setRefundReview] = useState<any>();
  const [refundBasis, setRefundBasis] = useState('');
  const [originalReview, setOriginalReview] = useState<any>();
  const [originalBasis, setOriginalBasis] = useState('');

  const error = (e: any) => {
    const detail = e?.response?.data?.detail;
    if (detail?.bill_id) {
      Modal.info({ title: '已有对应档案', content: detail.message, okText: '查看原档案',
        onOk: () => { setDirty(false); setParams({ bill: detail.bill_id }); } });
    } else message.error(typeof detail === 'string' ? detail : (Array.isArray(detail) ? detail.map(v => v.msg).join('；') : '操作未完成，请刷新查看保存结果后再试'));
  };
  const loadList = async () => { const {data} = await api.get(root, {params: {offset: page * 30, limit: 30}}); setRows(data.items); setMore(data.has_more); };
  const accept = (data: Bill) => {
    setBill(data); form.setFieldsValue(data.data); setDirty(false);
    if (data.match_message) message.info(data.match_message);
  };
  const run = async (fn: () => Promise<void>) => { setBusy(true); try { await fn(); } catch(e) { error(e); } finally { setBusy(false); } };
  useEffect(() => { loadList().catch(error); }, [page]);
  useEffect(() => { api.get(`${root}/suppliers`).then(r => setSuppliers(r.data)).catch(error); }, []);
  useEffect(() => {
    const id = params.get('bill');
    if (id) run(async () => { const {data} = await api.get(`${root}/${id}`); accept(data); });
    else setBill(undefined);
  }, [params.get('bill')]);
  useEffect(() => () => { if (preview?.url) URL.revokeObjectURL(preview.url); }, [preview?.url]);
  useEffect(() => {
    const protect = (e: BeforeUnloadEvent) => { if (dirty) { e.preventDefault(); e.returnValue = ''; } };
    window.addEventListener('beforeunload', protect);
    return () => window.removeEventListener('beforeunload', protect);
  }, [dirty]);
  const open = (id?: string) => {
    const go = () => { setDirty(false); setParams(id ? {bill: id} : {}); };
    if (dirty) Modal.confirm({ title: '有未保存的修改', content: '离开会丢失这次尚未保存的内容。', onOk: go, okText: '离开', cancelText: '继续填写' });
    else go();
  };
  const save = () => run(async () => {
    const values = await form.validateFields();
    const { data } = await api.put(`${root}/${bill!.id}`, {expected_revision: bill!.revision, data: values});
    accept(data); await loadList(); message.success('已保存到 ERP 档案');
  });
  const act = (suffix: string) => run(async () => {
    const { data } = await api.post(`${root}/${bill!.id}/${suffix}`, {expected_revision: bill!.revision}, {timeout: 300000});
    accept(data); await loadList();
  });
  const recognize = async (archive: Bill, attachmentId: string, autoApply = false) => {
    const started = (await api.post(`${root}/${archive.id}/attachments/${attachmentId}/recognize`, {expected_revision:archive.revision})).data;
    accept(started);
    for (let attempt = 0; attempt < 150; attempt++) {
      await new Promise(resolve => setTimeout(resolve,2000));
      const current: Bill = (await api.get(`${root}/${archive.id}`)).data;
      const attachment = current.attachments.find(a => a.id === attachmentId);
      if (attachment?.ocr_state !== 'running') {
        accept(current);
        // Other colleagues may have edited the archive during OCR; leave their content intact.
        if (autoApply && attachment?.ocr_result?.proposal && current.revision === started.revision + 1) {
          accept((await api.post(`${root}/${archive.id}/attachments/${attachmentId}/apply-recognition`, {expected_revision:current.revision})).data);
        } else if (autoApply && attachment?.ocr_result?.proposal) {
          message.info('同事在识别期间修改过档案，请核对后再加入识别明细');
        }
        return;
      }
    }
    message.info('原件已存档，识别还未结束；稍后刷新查看，不用重新上传');
  };
  const loadCandidates = async (exact = '') => {
    const {data} = await api.get(`${root}/${bill!.id}/payment-candidates`, {params: exact ? {transaction_no: exact} : {}});
    setCandidates(data.items);
    if (data.has_more) message.info('付款较多，请输入精确交易流水号缩小范围');
  };
  const ask = (key: string) => bill?.questions.some(q => q.field === key);
  const fieldStyle = (key: string) => ask(key) ? {background: '#fff1f0', borderRadius: 6, padding: 8} : undefined;
  const totalLines = Form.useWatch('lines', form) || [];

  return <Space direction="vertical" size={16} style={{width: '100%'}}>
    <Space wrap style={{width: '100%', justifyContent: 'space-between'}}>
      <Title level={3} style={{margin: 0}}>供应商账单预处理</Title>
      <Space>
        <Button onClick={() => run(async () => { const {data} = await api.get(`${root}/contract`); setContract(data.instructions); })}>给同事 Codex 的说明</Button>
        <Button type="primary" disabled={busy || dirty} onClick={() => run(async () => {
          const {data} = await api.post(root); setParams({bill: data.id}); await loadList();
        })}>新建一批账单</Button>
      </Space>
    </Space>
    <Alert type="info" showIcon message="原图、明细、费用账期、付款流水放在同一份档案。预处理核准后，配件月结账单将按下单月份内各订单原预估比例拆分替换对应配件预估（跨年自动剔除2025年，如12-2月不计入上年12月）。" />
    {!bill ? <Card>
      <Table rowKey="id" dataSource={rows} pagination={false} scroll={{x: 900}} columns={[
        {title: '供应商 / 单号', render: (_, r) => <Button type="link" onClick={() => open(r.id)}>{r.data.supplier_name || '待识别'}{r.data.bill_no ? ` · ${r.data.bill_no}` : ''}</Button>},
        {title: '费用月份', render: (_, r) => r.data.expense_from ? `${r.data.expense_from} ～ ${r.data.expense_to}` : '待确认'},
        {title: '分摊子项', render: (_, r) => COST_COMPONENT_OPTIONS.find(o => o.value === (r.data.cost_component || ''))?.label.split('（')[0] || '整批核对'},
        {title: '账单金额', render: (_, r) => r.data.total_amount ?? '待识别'},
        {title: '付款月份', render: (_, r) => r.payment_months.join('、') || '待核'},
        {title: '已对应付款', dataIndex: 'paid_amount'},
        {title: '进度', render: (_, r) => <Tag color={r.completion_valid ? 'green' : 'orange'}>{r.status}{r.questions.length ? ` · ${r.questions.length} 项待补` : ''}</Tag>},
      ]}/>
      <Space style={{marginTop: 16}}><Button disabled={!page} onClick={() => setPage(page - 1)}>上一页</Button><Text>第 {page + 1} 页</Text><Button disabled={!more} onClick={() => setPage(page + 1)}>下一页</Button></Space>
    </Card> : <>
      <Space wrap>
        <Button onClick={() => open()}>返回档案列表</Button>
        <Tag color={bill.completion_valid ? 'green' : 'orange'}>{bill.status}</Tag>
        <Text>已对应付款 ¥{bill.paid_amount}　付款月份：{bill.payment_months.join('、') || '待核'}</Text>
        <Button disabled={busy || dirty} onClick={() => run(async () => accept((await api.get(`${root}/${bill.id}`)).data))}>刷新档案</Button>
        <Button type="primary" disabled={busy || dirty || bill.completion_valid} onClick={() => act('complete')}>完成预处理</Button>
      </Space>
      <Text type="secondary">{bill.next_step}。未对应付款余额：{bill.unpaid_amount == null ? '待确认' : `¥${bill.unpaid_amount}`}（如未付款，按实际说明保留）。</Text>
      {bill.questions.length > 0 && <Alert type="warning" message="需要补充（红底位置）" description={<ul style={{margin: 0, paddingLeft: 20}}>{bill.questions.map((q, i) => <li key={i}>{q.message}</li>)}</ul>}/ >}
      <Card title="1. 账单原件" style={fieldStyle('attachments')} extra={<Upload accept=".jpg,.jpeg,.png,.webp,.bmp,.pdf" showUploadList={false} disabled={busy || dirty}
        beforeUpload={file => { run(async () => {
          const body = new FormData(); body.append('file', file);
          const {data} = await api.post(`${root}/${bill.id}/attachments`, body, {params: {expected_revision: bill.revision}, headers: {'Content-Type': 'multipart/form-data'}});
          accept(data); message.success('原件已存档，正在识别');
          const a = data.attachments[data.attachments.length - 1];
          await recognize(data, a.id, true);
        }); return false; }}><Button disabled={busy || dirty}>上传并识别（可逐张追加）</Button></Upload>}>
        <Space direction="vertical" style={{width: '100%'}}>
          {bill.attachments.map(a => <div key={a.id}>
            <Space wrap><Text>{a.name}</Text><Tag>{({pending:'待识别', running:'识别中', done:'已识别', failed:'识别未成功', manual:'同事已核原件'} as Record<string,string>)[a.ocr_state]}</Tag>
              <Button onClick={() => run(async () => { const r = await api.get(`${root}/${bill.id}/attachments/${a.id}/file`, {responseType:'blob'}); setPreview({url: URL.createObjectURL(r.data), mime: a.mime, name: a.name}); })}>查看原件</Button>
              <Button disabled={busy || dirty} onClick={() => run(() => recognize(bill, a.id))}>{a.ocr_state === 'running' ? '检查 / 重试识别' : '识别'}</Button>
              {a.ocr_result?.proposal && <Button disabled={busy || dirty} onClick={() => act(`attachments/${a.id}/apply-recognition`)}>将本页明细加入下表</Button>}
              {!a.processed && <Button disabled={busy || dirty || a.ocr_state === 'running'} onClick={() => {setOriginalReview(a);setOriginalBasis('');}}>已读图回填，记录依据</Button>}
            </Space>
            {a.ocr_result?.proposal?.printed_period && <Paragraph type="secondary">原件日期原文：{a.ocr_result.proposal.printed_period}（请确认下面的费用月份）</Paragraph>}
            {(a.ocr_result?.proposal?.suggested_expense_from || a.ocr_result?.proposal?.suggested_cost_component) && <Space wrap style={{marginBottom: 8}}>
              <Tag color="blue">AI识别账期建议：{a.ocr_result.proposal.suggested_expense_from ? `${a.ocr_result.proposal.suggested_expense_from} ～ ${a.ocr_result.proposal.suggested_expense_to}` : '未标明'}{a.ocr_result.proposal.suggested_cost_component ? ` · 子项：${COST_COMPONENT_OPTIONS.find(o => o.value === a.ocr_result.proposal.suggested_cost_component)?.label.split('（')[0]}` : ''}</Tag>
              <Button size="small" disabled={busy} onClick={() => {
                const prop = a.ocr_result.proposal;
                if (prop.suggested_expense_from) form.setFieldValue('expense_from', prop.suggested_expense_from);
                if (prop.suggested_expense_to) form.setFieldValue('expense_to', prop.suggested_expense_to);
                if (prop.suggested_period_basis && !form.getFieldValue('period_basis')) form.setFieldValue('period_basis', prop.suggested_period_basis);
                if (prop.suggested_cost_component) form.setFieldValue('cost_component', prop.suggested_cost_component);
                form.setFieldValue('reviewed', false);
                setDirty(true);
              }}>一键填入识别账期与分摊项</Button>
            </Space>}
            {a.ocr_result?.error && <Paragraph type="danger">{a.ocr_result.error}</Paragraph>}
            {a.ocr_result?.proposal?.warnings?.length > 0 && <Paragraph type="warning">{a.ocr_result.proposal.warnings.join('；')}</Paragraph>}
          </div>)}
          {!bill.attachments.length && <Text type="secondary">上传后原件立即保存，识别失败也不会丢失。多页账单放在同一档案。</Text>}
          <Collapse size="small" items={[{key: 'old', label: '引用 ERP 已有采购原图', children: <Space><InputNumber min={1} value={oldSource} onChange={setOldSource} placeholder="原文件编号"/><Button disabled={!oldSource || busy || dirty} onClick={() => run(async () => { accept((await api.post(`${root}/${bill.id}/link-source`, {expected_revision: bill.revision, source_file_id: oldSource})).data); })}>关联原件</Button></Space>}]} />
        </Space>
      </Card>
      <Form form={form} layout="vertical" onValuesChange={changed => {setDirty(true); if (!('reviewed' in changed)) form.setFieldValue('reviewed', false);}} disabled={busy}>
        <Card title="2. 核对明细和费用月份">
          <Space align="start" wrap>
            <Form.Item name="supplier_id" label="已有供应商"><Select allowClear style={{width: 210}} options={suppliers.map(s => ({value:s.id,label:s.name}))} onChange={id => {if(id) form.setFieldValue('supplier_name', suppliers.find(s => s.id === id)?.name);}}/></Form.Item>
            <Form.Item name="supplier_name" label="供应商名称" style={fieldStyle('supplier_name')}><Input style={{width: 210}}/></Form.Item>
            <Form.Item name="bill_no" label="供应商账单编号（有则填）" style={fieldStyle('bill_no')}><Input/></Form.Item>
            <Form.Item name="expense_from" label="下单月份从哪月" style={fieldStyle('expense_from')}><Input type="month"/></Form.Item>
            <Form.Item name="expense_to" label="下单月份到哪月" style={fieldStyle('expense_from')}><Input type="month"/></Form.Item>
            <Form.Item name="cost_component" label="按月分摊配件子项"><Select style={{width: 280}} options={COST_COMPONENT_OPTIONS}/></Form.Item>
          </Space>
          <Form.Item name="period_basis" label="账期依据" style={fieldStyle('expense_from')}><Input placeholder="例如：供应商账单标注11月；或同事确认是11月用料"/></Form.Item>
          <Form.List name="lines">{(fields, {add, remove}) => <>
            <div style={{overflowX: 'auto'}}><table style={{width:'100%', minWidth:940, borderCollapse:'collapse'}}>
              <thead><tr>{['品名','规格','数量','单位','单价','金额','补充说明 / 看不清的地方',''].map((h,i) => <th style={{textAlign:'left',padding:8}} key={i}>{h}</th>)}</tr></thead>
              <tbody>{fields.map(({key,name,...rest}) => <tr key={key} style={fieldStyle(`lines.${name}`)}>
                {['item_name','spec','qty','unit','unit_price','amount','uncertainty'].map(field => <td key={field} style={{padding:4}}>
                  <Form.Item {...rest} name={[name,field]} style={{margin:0}}>{['qty','unit_price','amount'].includes(field) ? <InputNumber stringMode min="0" precision={field === 'qty' ? 4 : 2} style={{width:100}}/> : <Input style={{minWidth:field === 'uncertainty' ? 170 : 95}}/>}</Form.Item>
                </td>)}<td><Button type="text" danger onClick={() => {remove(name);setDirty(true);form.setFieldValue('reviewed',false);}}>移除</Button></td>
                <Form.Item name={[name,'raw_text']} hidden><Input/></Form.Item>
              </tr>)}</tbody>
            </table></div>
            <Button style={{marginTop:12}} onClick={() => {add({item_name:'', spec:'', unit:'', qty:null, unit_price:null, amount:null, raw_text:'', uncertainty:''});setDirty(true);}}>补一行</Button>
          </>}</Form.List>
          <Space wrap style={{marginTop:16}}>
            <Form.Item name="freight" label="账单另列运费"><InputNumber stringMode min="0" precision={2}/></Form.Item>
            <Form.Item name="total_amount" label="整批应付合计（含运费）" style={fieldStyle('total_amount')}><InputNumber stringMode min="0" precision={2}/></Form.Item>
            <Text type="secondary">共 {totalLines.length} 行；多页合计须核对，不自动把各页总额相加。</Text>
          </Space>
          <Form.Item name="note" label="补充说明"><Input.TextArea rows={2} placeholder="只填写需要说明的内容"/></Form.Item>
          <Form.Item name="unpaid_reason" label="尚未付清的说明（已付清可不填）"><Input placeholder="例如：11月账单尚未支付；剩余500元下月支付"/></Form.Item>
          <Form.Item name="reviewed" valuePropName="checked" style={fieldStyle('reviewed')}><Checkbox>已对照原件核实明细及合计；有疑问已写在对应行</Checkbox></Form.Item>
          <Button type="primary" loading={busy} onClick={save}>保存并自动核对付款</Button>
          {dirty && <Text type="warning" style={{marginLeft:12}}>有未保存内容，请先保存再上传或匹配</Text>}
        </Card>
      </Form>
      <Card title="3. 支付宝付款对应" style={fieldStyle('payments')} extra={<Space><Button disabled={busy || dirty} onClick={() => act('auto-match')}>自动核对</Button><Button disabled={busy || dirty} onClick={() => run(async () => {
        setAllocation(Object.fromEntries(bill.payments.map(p => [p.flow_id,p.amount]))); setBasis(''); setPaymentOpen(true); await loadCandidates();
      })}>确认付款 / 分次或合并付款</Button></Space>}>
        <Table rowKey="flow_id" pagination={false} dataSource={bill.payments} scroll={{x:900}} columns={[
          {title:'付款月份',render:(_,p)=>p.snapshot.payment_month}, {title:'账户 / 收款方',render:(_,p)=>`${p.snapshot.account} / ${p.snapshot.counterparty || ''}`},
          {title:'交易流水号',render:(_,p)=>p.snapshot.transaction_no}, {title:'本账单分配金额',dataIndex:'amount'},
          {title:'原关联订单',render:(_,p)=>p.snapshot.related_order_no || '—'},
          {title:'核对',render:(_,p)=><Tag color={p.valid?'green':'red'}>{p.valid?'已对应':'需重新核对'}</Tag>},
          {title:'已有记录',render:(_,p)=>p.existing_references.length ? '已有关联，保留原账，不新增费用' : '仅付款对应'},
        ]}/>
        {(bill.possible_refunds || []).map(r => <Alert key={r.id} type="warning" style={{marginTop:8}}
          message={`可能相关的退回款：${r.payment_month}，${r.counterparty || ''}，¥${r.amount}，流水 ${r.transaction_no}`}
          description={<Space wrap><Text>属于本批的退回款仍需核算；若同事查明是其他账单的，可记录依据。</Text><Button disabled={busy || dirty} onClick={()=>{setRefundReview(r);setRefundBasis('');}}>确认与本批无关</Button></Space>}/>)}
        <Paragraph type="secondary" style={{marginTop:12,marginBottom:0}}>费用月份与付款月份可以不同。没有逐单依据时保留“按批核对”，不会猜配家具订单。</Paragraph>
      </Card>
      <Collapse items={[{key:'history',label:'查看识别原文和修改历史',children:<>
        {bill.attachments.map(a => a.ocr_result?.raw && <Paragraph key={a.id}><Text strong>{a.name}</Text><pre style={{whiteSpace:'pre-wrap'}}>{a.ocr_result.raw}</pre></Paragraph>)}
        {(bill.history || []).map((e,i)=><div key={i}><Text>{e.at}　{e.actor}　版本 {e.revision}　{({created:'新建',edited:'修改明细',attachment:'存档原件',ocr_started:'开始识别',ocr_finished:'识别完成',ocr_applied:'加入明细',payment_links:'付款对应',auto_match:'自动核对',auto_checked:'后台自动核对',original_reviewed:'逐张原件核实',completed:'完成预处理'} as Record<string,string>)[e.action] || e.action}</Text><details><summary>查看本次保存内容</summary><pre style={{whiteSpace:'pre-wrap'}}>{JSON.stringify(e.payload,null,2)}</pre></details></div>)}
      </>}]} />
    </>}
    <Modal open={!!preview} title={preview?.name} width="85vw" footer={null} onCancel={()=>setPreview(undefined)} destroyOnClose>
      {preview?.mime === 'application/pdf' ? <iframe title="账单原件" src={preview.url} style={{width:'100%',height:'72vh'}}/> : preview && <img alt="账单原件" src={preview.url} style={{maxWidth:'100%',maxHeight:'75vh',objectFit:'contain'}}/>}
    </Modal>
    <Modal open={!!originalReview} title={`核实原件：${originalReview?.name || ''}`} onCancel={() => setOriginalReview(undefined)}
      okText="记录原件核对依据" confirmLoading={busy} onOk={() => run(async () => {
        if (originalBasis.trim().length < 4) { message.warning('请写明本张原件对应哪些明细，以及核对结果'); return; }
        accept((await api.post(`${root}/${bill!.id}/attachments/${originalReview.id}/review`, {expected_revision: bill!.revision, basis: originalBasis})).data);
        setOriginalReview(undefined); await loadList();
      })}>
      <Paragraph>用于识别失败或由同事 Codex 读图回填的原件。请先保存明细，再写明本张对应的内容；不会新增费用。</Paragraph>
      <Input.TextArea value={originalBasis} onChange={e => setOriginalBasis(e.target.value)} placeholder="例如：本张玻璃2件共100元，已填入第1行，与原图一致"/>
    </Modal>
    <Modal open={!!contract} title="复制给同事的新账单对话" onCancel={()=>setContract('')} footer={<Button onClick={()=>setContract('')}>关闭</Button>} width={760}>
      <Paragraph copyable style={{whiteSpace:'pre-wrap'}}>{contract}</Paragraph>
    </Modal>
    <Modal open={!!refundReview} title="同事确认退回款与本批无关" onCancel={()=>setRefundReview(undefined)} okText="保存确认依据" confirmLoading={busy}
      onOk={()=>run(async()=>{ const {data}=await api.post(`${root}/${bill!.id}/unrelated-refund`,{expected_revision:bill!.revision,flow_id:refundReview.id,basis:refundBasis}); accept(data);setRefundReview(undefined);})}>
      <Paragraph>请写明实际属于哪批或哪笔业务；属于本批的退回款不要排除。</Paragraph>
      <Input.TextArea value={refundBasis} onChange={e=>setRefundBasis(e.target.value)} placeholder="同事核实的归属和依据"/>
    </Modal>
    <Modal open={paymentOpen} title="核对实际付款（只关联，不付款、不新增费用）" width="90vw" onCancel={()=>setPaymentOpen(false)}
      okText="保存付款对应" confirmLoading={busy} onOk={()=>run(async()=>{
        const allocations = Object.entries(allocation).filter(([,v])=>Number(v)>0).map(([id,amount])=>({flow_id:Number(id),amount}));
        const {data}=await api.put(`${root}/${bill!.id}/payments`,{expected_revision:bill!.revision,allocations,basis}); accept(data);setPaymentOpen(false);await loadList();
      })}>
      <Space style={{marginBottom:16}}><Input placeholder="精确支付宝交易流水号" value={transactionNo} onChange={e=>setTransactionNo(e.target.value)} style={{width:320}}/><Button onClick={()=>run(()=>loadCandidates(transactionNo))}>查找</Button></Space>
      <Alert type="info" message="一笔付款可以分给多张账单；这里填写本批占用的金额。已被其他档案分配的金额不会再分。" style={{marginBottom:12}}/>
      <Table rowKey="id" dataSource={candidates} pagination={{pageSize:8}} scroll={{x:1050}} columns={[
        {title:'付款日期 / 月份',render:(_,r)=>r.transaction_time}, {title:'账户 / 对方',render:(_,r)=>`${r.account} / ${r.counterparty || ''}`},
        {title:'流水号 / 原订单',render:(_,r)=><>{r.transaction_no}<br/>{r.related_order_no || r.platform_order_no}</>},
        {title:'原备注',dataIndex:'remark'}, {title:'实际支出',render:(_,r)=>Math.abs(Number(r.amount)).toFixed(2)},
        {title:'可分配',dataIndex:'available'}, {title:'原有归属',render:(_,r)=>r.existing_references.length ? r.existing_references.map((v:any)=>`${v.table} #${v.id}`).join('、') : '无已登记关联'},
        {title:'本批分配',render:(_,r)=><InputNumber stringMode min="0" max={r.available} precision={2} value={allocation[r.id] || ''} onChange={v=>setAllocation({...allocation,[r.id]:v || ''})}/>},
      ]}/>
      <Paragraph>已选择 {Object.values(allocation).filter(v=>Number(v)>0).length} 笔，共 ¥{Object.values(allocation).reduce((s,v)=>s+Number(v||0),0).toFixed(2)}。切换查询保留选择。</Paragraph>
      <Button onClick={()=>setAllocation({})}>清空本次选择</Button>
      <Input.TextArea style={{marginTop:12}} rows={2} value={basis} onChange={e=>setBasis(e.target.value)} placeholder="确认依据，例如：同事确认这笔付款支付11月玻璃账单；合并付款中本批占800元"/>
    </Modal>
  </Space>;
}
