import { Alert, Button, Select, Space, Table, Typography, message } from 'antd';
import { useQuery, useQueryClient, useMutation } from '@tanstack/react-query';
import type { QueryClient } from '@tanstack/react-query';
import { api } from '../api/base';
import { updateAccessory } from '../api/orders';

export function invalidatePurchaseCostQueries(qc: QueryClient) {
  return Promise.all(['accessories', 'acc-by-component', 'orders-kanban-acc', 'purchase-cost-evidence',
    'bulk-material-recon', 'monthly-recon', 'purchases', 'per-order-reconcile', 'finance-overview',
    'monthly-pnl', 'report', 'operating-analysis', 'sales-summary', 'sales-breakdown', 'business-monthly',
    'dashboard', 'factory-cost-comparison', 'unified-finance-status'].map(key => qc.invalidateQueries({ queryKey: [key] })));
}

export function PurchaseLinkSelect({ materialCode, value, onChange }: {
  materialCode: string; value?: number | null; onChange: (id: number | null) => void;
}) {
  const { data = [], isLoading } = useQuery({
    queryKey: ['purchase-cost-candidates', materialCode],
    queryFn: () => api.get('/api/purchases/cost-link-candidates', { params: { material_code: materialCode } }).then(r => r.data),
    enabled: !!materialCode,
  });
  return <Select style={{ width: 250 }} allowClear showSearch optionFilterProp="label"
    placeholder="选择对应采购明细" loading={isLoading} value={value}
    onChange={v => onChange(v ?? null)}
    options={data.map((p: any) => ({ value: p.id,
      label: `${p.purchase_no} · ${p.qty}件 · ${p.amount == null ? '金额待核' : `¥${p.amount}`}` }))}
    notFoundContent="暂无同编码采购明细，请先在采购单核对编码" />;
}

export function AccessoryPurchaseLink({ itemId, materialCode, value }: {
  itemId: number; orderId: number; materialCode: string; value: number | null;
}) {
  const qc = useQueryClient();
  const mutation = useMutation({ mutationFn: (id: number | null) => updateAccessory(itemId, { part_purchase_id: id }),
    onSuccess: () => invalidatePurchaseCostQueries(qc),
    onError: (e: any) => message.error(e.response?.data?.detail || '采购关联未保存'),
  });
  return <PurchaseLinkSelect materialCode={materialCode} value={value} onChange={id => mutation.mutate(id)} />;
}

export default function PurchaseCostLinks({ orderId }: { orderId: number }) {
  const qc = useQueryClient();
  const { data, isError } = useQuery({ queryKey: ['purchase-cost-evidence', orderId],
    queryFn: () => api.get(`/api/orders/${orderId}/purchase-cost-evidence`).then(r => r.data) });
  const save = useMutation({ mutationFn: (id: number | null) => api.put(`/api/orders/${orderId}/finished-purchase-link`,
    { purchase_id: id, qty: data?.order_qty }),
    onSuccess: () => invalidatePurchaseCostQueries(qc),
    onError: (e: any) => message.error(e.response?.data?.detail || '采购关联未保存') });
  if (isError) return <Alert type="warning" message="采购成本核对暂不可用，请稍后刷新" />;
  if (!data) return null;
  const integrity = data.estimate_integrity;
  return <Space direction="vertical" style={{ width: '100%', marginBottom: 16 }}>
    <Typography.Text strong>采购与成本核对</Typography.Text>
    <Typography.Text>当前订单物理成本 ¥{data.physical_cost ?? '待核'}；本次采购替换差额 ¥{data.applied_delta ?? '0.00'}</Typography.Text>
    {data.application && <Alert type="warning" message={data.application} />}
    {data.unlinked_purchase_items?.length > 0 && <Alert type="warning" message={`${data.unlinked_purchase_items.length} 项只登记了采购单号，尚未关联真实采购明细；成本仍按原估算`} />}
    {data.purchased_finished_goods && <Space><Typography.Text>外购成品采购</Typography.Text>
      <PurchaseLinkSelect materialCode={data.sku_code} value={data.entries[0]?.purchase_id}
        onChange={id => save.mutate(id)} /></Space>}
    {!data.purchased_finished_goods && (integrity.missing_price_codes.length > 0 || Number(integrity.difference) !== 0) &&
      <Alert type="warning" showIcon message="配件清单金额与原定价待核"
        description={`清单已知金额 ¥${integrity.bom_known_subtotal}；原配件估算 ${integrity.order_parts_estimate == null ? '未填写' : `¥${integrity.order_parts_estimate}`}。缺单价 ${integrity.missing_price_codes.length} 项；差额不自动加进成本。`} />}
    <Table size="small" rowKey="link_key" pagination={false} dataSource={data.entries}
      locale={{ emptyText: '尚未关联采购明细，订单继续按原估算计算' }} columns={[
        { title: '采购单', dataIndex: 'purchase_no' },
        { title: '本单分摊', dataIndex: 'allocated_amount', render: v => v == null ? '待核' : `¥${v}` },
        { title: '对应原估算', dataIndex: 'replaced_estimate', render: v => v == null ? '待核' : `¥${v}` },
        { title: '核对结果', render: (_, r: any) => r.reason || (data.applied_link_keys?.includes(r.link_key) ? '已替换对应估算' : '凭据已核对，当前保留原成本规则') },
        { title: '原票', render: (_, r: any) => r.source_file_id ? <Button size="small" href={`/api/purchases/files/${r.source_file_id}/image`} target="_blank">查看</Button> : '无原票' },
      ]} />
  </Space>;
}
