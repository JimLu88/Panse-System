import { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Alert, Button, Checkbox, Collapse, Drawer, Empty, Form, Image, Input, InputNumber, message, Modal, Pagination, Rate, Select, Space, Spin, Tag, Typography } from 'antd';
import { api } from '../api/base';

type Tags = { purposes: string[]; parts: string[]; materials: string[] };
type Picture = Tags & {
  path: string; product_code: string; revision: number; fingerprint: string; rating: number;
  description?: string; sku?: string; variant?: string; length_mm?: number; depth_mm?: number; height_mm?: number;
  reviewed: boolean; external_use: boolean; customer_photo?: boolean; customer_use_approved?: boolean;
  closeup?: boolean; stale: boolean; sendable: boolean; suggestions: Tags;
};
const photo = (row: Picture, thumb = true) => `/api/gallery/file?path=${encodeURIComponent(row.path)}&${thumb ? 'thumb=1' : 'max_edge=1280'}&v=${encodeURIComponent(row.fingerprint)}`;
const defaults = ['整体实拍', '尺寸图', '部位细节', '买家秀/评价图'];

function Editor({ row, options, onClose, onSaved }: { row: Picture; options: Tags; onClose: () => void; onSaved: () => void }) {
  const [form] = Form.useForm();
  const [saving, setSaving] = useState(false);
  const [conflict, setConflict] = useState(false);
  const customerPhoto = Form.useWatch('customer_photo', form);
  const close = () => {
    if (!form.isFieldsTouched()) { onClose(); return; }
    Modal.confirm({ title: '放弃尚未保存的标注？', onOk: onClose, okText: '放弃修改', cancelText: '继续编辑' });
  };
  const save = async () => {
    const values = await form.validateFields();
    setSaving(true);
    try {
      await api.put('/api/gallery/curation/image', { ...values, path: row.path, product_code: row.product_code,
        revision: row.revision, fingerprint: row.fingerprint });
      message.success('图片标注已保存'); onSaved();
    } catch (e) {
      const error = e as { response?: { status?: number; data?: { detail?: unknown } } };
      if (error.response?.status === 409) setConflict(true);
      const detail = error.response?.data?.detail;
      message.error(typeof detail === 'string' ? detail : '保存失败，请检查用途、评分和外发条件');
    } finally { setSaving(false); }
  };
  return <Modal title="标注这张图片" open width={820} onCancel={close} maskClosable={false}
    footer={<Space><Button disabled={saving} onClick={close}>取消</Button>
      <Button type="primary" loading={saving} disabled={conflict} onClick={() => void save()}>保存标注</Button></Space>}>
    <div style={{ display: 'grid', gridTemplateColumns: '280px 1fr', gap: 20 }}>
      <div><Image width={280} src={photo(row, false)} /><Typography.Paragraph type="secondary" style={{ wordBreak: 'break-all' }}>{row.path.split('/').pop()}</Typography.Paragraph></div>
      <Form form={form} layout="vertical" initialValues={{ ...row, reviewed: row.stale ? false : row.reviewed,
        external_use: row.stale ? false : row.external_use, customer_photo: row.customer_photo ?? false,
        customer_use_approved: row.customer_use_approved ?? false, closeup: row.closeup ?? false }}>
        {conflict && <Alert type="error" message="图片或标注已经更新。当前输入仍在，请记下修改，关闭并重新打开这张图。" />}
        {row.stale && <Alert type="warning" message="原图已变化，请重新核对内容。" />}
        <Form.Item label="优先级评分" name="rating"><Rate tooltips={['不推荐', '备用', '可用', '推荐', '优先发送']} /></Form.Item>
        <Typography.Paragraph type="secondary">先满足客户要看的内容，再优先发高星图片。</Typography.Paragraph>
        {(['purposes', 'parts', 'materials'] as const).map((field) => <Form.Item key={field} name={field} label={{ purposes: '图片用途', parts: '拍到了哪些部位', materials: '图中能确认的材质' }[field]}>
          <Select mode="multiple" allowClear options={options[field].map(value => ({ value, label: value }))} placeholder="可多选，也可以输入名称搜索" />
        </Form.Item>)}
        {row.revision === 0 && (row.suggestions.purposes.length > 0 || row.suggestions.parts.length > 0) &&
          <Button size="small" onClick={() => form.setFieldsValue(row.suggestions)}>填入文件名建议（请看图核对）</Button>}
        <Form.Item name="description" label="内容说明"><Input.TextArea rows={2} maxLength={500} placeholder="如：桌腿与台面连接处近照" /></Form.Item>
        <Collapse size="small" items={[{ key: 'spec', label: '规格和款式（图片有明确规格时填写）', children: <>
          <Form.Item name="sku" label="SKU / 规格名称"><Input maxLength={128} /></Form.Item>
          <Form.Item name="variant" label="款式"><Select options={[{ value: '', label: '不指定' }, { value: 'glass', label: '玻璃款' }, { value: 'open', label: '开放款' }, { value: 'stone', label: '洞石背板款' }, { value: 'perforated', label: '洞洞板背板款' }]} /></Form.Item>
          <Space>{(['length_mm', 'depth_mm', 'height_mm'] as const).map((axis) => <Form.Item name={axis} key={axis} label={{ length_mm: '长/宽 mm', depth_mm: '深 mm', height_mm: '高 mm' }[axis]}><InputNumber min={1} max={10000} precision={0} style={{ width: 108 }} /></Form.Item>)}</Space>
        </> }]} />
        <Form.Item name="closeup" valuePropName="checked"><Checkbox>近照 / 特写</Checkbox></Form.Item>
        <Form.Item name="customer_photo" valuePropName="checked"><Checkbox>真实客户图片 / 评价截图</Checkbox></Form.Item>
        {customerPhoto && <Form.Item name="customer_use_approved" valuePropName="checked"><Checkbox>已获准使用，已处理姓名、头像等个人信息</Checkbox></Form.Item>}
        <Form.Item name="reviewed" valuePropName="checked"><Checkbox>已看图核对产品、部位和内容</Checkbox></Form.Item>
        <Form.Item name="external_use" valuePropName="checked"><Checkbox>允许客服自动发给客户</Checkbox></Form.Item>
      </Form>
    </div>
  </Modal>;
}

export default function GalleryCuration({ productCode, onClose }: { productCode: string; onClose: () => void }) {
  const client = useQueryClient();
  const [page, setPage] = useState(1);
  const [requirements, setRequirements] = useState(defaults);
  const [editing, setEditing] = useState<Picture | null>(null);
  const options = useQuery({ queryKey: ['gallery-curation-options'], queryFn: () => api.get<Tags>('/api/gallery/curation/options').then(r => r.data) });
  const images = useQuery({ queryKey: ['gallery-curation', productCode, page], queryFn: () => api.get<{ items: Picture[]; total: number }>('/api/gallery/curation/images', { params: { product_code: productCode, offset: (page - 1) * 48, limit: 48 } }).then(r => r.data) });
  const coverage = useQuery({ queryKey: ['gallery-coverage', productCode, requirements], queryFn: () => {
    const params = new URLSearchParams({ product_code: productCode }); requirements.forEach(r => params.append('required', r));
    return api.get<{ counts: Record<string, number>; missing: string[] }>('/api/gallery/curation/coverage?' + params).then(r => r.data);
  } });
  const refresh = () => { void client.invalidateQueries({ queryKey: ['gallery-curation', productCode] }); void client.invalidateQueries({ queryKey: ['gallery-coverage', productCode] }); };
  return <Drawer open width={1000} title="图片标注与评分" onClose={() => { if (!editing) onClose(); }}>
    <Space direction="vertical" style={{ width: '100%' }} size="middle">
      <Typography.Text>只管理当前产品的图片。评分和标签保存在 ERP，客服按这里的设置选图。</Typography.Text>
      <Collapse size="small" defaultActiveKey={['coverage']} items={[{ key: 'coverage', label: '图片是否齐全', children: <>
        <Select aria-label="需要哪些图片" mode="multiple" value={requirements} onChange={values => setRequirements(values.length ? values : defaults)} style={{ width: '100%' }} options={[...(options.data?.purposes ?? defaults), ...(options.data?.parts ?? []), ...(options.data?.materials ?? [])].map(value => ({ value }))} />
        <div style={{ marginTop: 10 }}>{Object.entries(coverage.data?.counts ?? {}).map(([tag, count]) => <Tag key={tag} color={count ? 'green' : 'orange'}>{tag}：{count ? `${count} 张可发` : '缺图'}</Tag>)}</div>
      </> }]} />
      {(images.isError || options.isError || coverage.isError) && <Alert type="error" message="读取图库标注失败" action={<Button onClick={() => { refresh(); void options.refetch(); }}>重试</Button>} />}
      {images.isLoading && <Spin />}
      {images.data?.total === 0 && <Empty description="当前产品暂无图片，请先在图库上传" />}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: 16 }}>
        {images.data?.items.map(row => <div key={row.path} style={{ border: '1px solid #eee', borderRadius: 8, padding: 10 }}>
          <Image height={130} width="100%" style={{ objectFit: 'contain' }} src={photo(row)} preview={{ src: photo(row, false) }} />
          <Typography.Paragraph ellipsis title={row.path}>{row.path.split('/').pop()}</Typography.Paragraph>
          <Rate disabled value={row.rating} style={{ fontSize: 16 }} />
          <div>{row.purposes.map(tag => <Tag key={tag}>{tag}</Tag>)}{row.parts.map(tag => <Tag key={tag}>{tag}</Tag>)}</div>
          <div><Tag color={row.sendable ? 'green' : 'default'}>{row.stale ? '图片已变化' : row.sendable ? '可自动发送' : '待核对'}</Tag></div>
          <Button size="small" disabled={!options.data} onClick={() => setEditing(row)}>标注 / 评分</Button>
        </div>)}
      </div>
      <Pagination current={page} pageSize={48} total={images.data?.total ?? 0} onChange={setPage} showSizeChanger={false} showTotal={n => `共 ${n} 张`} />
    </Space>
    {editing && options.data && <Editor key={editing.path} row={editing} options={options.data} onClose={() => { setEditing(null); refresh(); }} onSaved={() => { setEditing(null); refresh(); }} />}
  </Drawer>;
}
