/**
 * 订单配件清单抽屉 — 列出该单所有配件 (BOM 自动 + 客户备注新增),
 * 跟踪采购/物流状态, 可填快递单号并实时刷新物流轨迹。
 */
import { useState } from 'react';
import PurchaseCostLinks, { AccessoryPurchaseLink } from './PurchaseCostLinks';
import {
  Alert, Button, Drawer, Input, Popconfirm, Popover, Select, Space, Table, Tag, Timeline,
  Tooltip, Typography, message,
} from 'antd';
import { ReloadOutlined, TruckOutlined } from '@ant-design/icons';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  listAccessories, getAccessoryBomStatus, updateAccessory, refreshAccessoryTracking,
  markAllAccessoriesArrived,
  type AccessoryItem,
} from '../api/orders';

const STATUS_OPTIONS = ['未采购', '已下单', '运输中', '已到货', '工厂提供'];
const STATUS_COLOR: Record<string, string> = {
  未采购: 'default', 已下单: 'blue', 运输中: 'gold', 已到货: 'green', 工厂提供: 'cyan',
};

export default function AccessoryChecklistDrawer({
  orderId, orderNo, open, onClose,
}: { orderId: number | null; orderNo?: string; open: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const [trackingEdit, setTrackingEdit] = useState<Record<number, string>>({});

  const { data: items = [], isLoading } = useQuery({
    queryKey: ['accessories', orderId],
    queryFn: () => listAccessories(orderId!),
    enabled: orderId !== null && open,
  });

  const { data: bomStatus, isError: bomStatusError } = useQuery({
    queryKey: ['accessory-bom-status', orderId],
    queryFn: () => getAccessoryBomStatus(orderId!),
    enabled: orderId !== null && open,
  });
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['accessories', orderId] });
    qc.invalidateQueries({ queryKey: ['accessory-bom-status', orderId] });
  };

  const patchMut = useMutation({
    mutationFn: ({ id, patch }: { id: number; patch: Partial<AccessoryItem> }) =>
      updateAccessory(id, patch),
    onSuccess: () => { invalidate(); },
  });

  const refreshMut = useMutation({
    mutationFn: (id: number) => refreshAccessoryTracking(id),
    onSuccess: (row) => {
      if (row.alert_reason && row.status !== '已到货') {
        message.warning(row.alert_reason);  // 多为「物流未配置」之类提示
      } else {
        message.success(`物流已刷新：${row.tracking_last_status ?? row.status}`);
      }
      invalidate();
    },
    onError: () => message.error('物流刷新失败'),
  });

  const markAllMut = useMutation({
    mutationFn: () => markAllAccessoriesArrived(orderId!),
    onSuccess: () => {
      message.success('已把本单配件全部标为到货');
      invalidate();
      qc.invalidateQueries({ queryKey: ['orders-kanban-acc'] });
    },
  });

  const purchaseItems = items.filter((i) => !i.is_factory_provided);
  const factoryItems = items.filter((i) => i.is_factory_provided);
  const pendingCount = purchaseItems.filter((i) => i.status !== '已到货').length;
  const criticalCount = items.filter((i) => i.alert_level === 'critical').length;

  const columns = [
    {
      title: '配件', dataIndex: 'material_name', ellipsis: true,
      render: (v: string, r: AccessoryItem) => (
        <Space size={4}>
          <span>{v ?? r.material_code}</span>
          {r.source === '客户备注' && <Tag color="orange">客户加配</Tag>}
          {bomStatus?.retained_item_ids.includes(r.id) && <Tag color="orange">BOM待核</Tag>}
          {r.alert_level === 'critical' && <Tag color="red">急</Tag>}
          {r.alert_level === 'warn' && <Tag color="gold">催</Tag>}
        </Space>
      ),
    },
    { title: '编码', dataIndex: 'material_code', width: 100, render: (v: string) => <code>{v}</code> },
    { title: '需求量', dataIndex: 'qty_required', width: 80, align: 'right' as const,
      render: (v: string, r: AccessoryItem) => `${v}${r.unit ?? ''}` },
    { title: '关联采购', width: 260, render: (_: unknown, r: AccessoryItem) => r.is_factory_provided ? '工厂提供' :
      <AccessoryPurchaseLink itemId={r.id} orderId={r.order_id} materialCode={r.material_code} value={r.part_purchase_id} /> },
    {
      title: '状态', dataIndex: 'status', width: 120,
      render: (v: string, r: AccessoryItem) =>
        r.is_factory_provided ? (
          <Tag color="cyan">工厂提供</Tag>
        ) : (
          <Select
            size="small" value={v} style={{ width: 100 }}
            options={STATUS_OPTIONS.filter((s) => s !== '工厂提供').map((s) => ({ value: s, label: s }))}
            onChange={(s) => patchMut.mutate({ id: r.id, patch: { status: s } })}
          />
        ),
    },
    {
      title: '快递单号 / 物流', width: 280,
      render: (_: unknown, r: AccessoryItem) => {
        if (r.is_factory_provided) return <span style={{ color: '#aaa' }}>—</span>;
        const events = r.tracking_events ?? [];
        return (
          <Space>
            <Input
              size="small" style={{ width: 130 }} placeholder="快递单号"
              value={trackingEdit[r.id] ?? r.tracking_no ?? ''}
              onChange={(e) => setTrackingEdit({ ...trackingEdit, [r.id]: e.target.value })}
              onBlur={(e) => {
                const v = e.target.value.trim();
                if (v && v !== (r.tracking_no ?? '')) {
                  patchMut.mutate({ id: r.id, patch: { tracking_no: v } });
                }
              }}
            />
            <Tooltip title="实时刷新物流">
              <Button
                size="small" icon={<ReloadOutlined />}
                loading={refreshMut.isPending && refreshMut.variables === r.id}
                disabled={!r.tracking_no}
                onClick={() => refreshMut.mutate(r.id)}
              />
            </Tooltip>
            {events.length > 0 && (
              <Popover
                title={`${r.carrier_name ?? '物流'} 轨迹`}
                content={
                  <Timeline
                    style={{ maxWidth: 360, maxHeight: 320, overflow: 'auto' }}
                    items={events.map((ev, i) => ({
                      color: i === 0 ? 'green' : 'gray',
                      children: (
                        <span style={{ fontSize: 12 }}>
                          <div style={{ color: '#999' }}>{ev.time}</div>
                          {ev.context}
                        </span>
                      ),
                    }))}
                  />
                }
              >
                <Button size="small" type="link" icon={<TruckOutlined />}>
                  {r.tracking_last_status ? `${r.tracking_last_status.slice(0, 10)}…` : '查看'}
                </Button>
              </Popover>
            )}
          </Space>
        );
      },
    },
  ];

  return (
    <Drawer
      title={`配件清单 · ${orderNo ?? `#${orderId}`}`}
      open={open}
      onClose={onClose}
      width={1080}
      destroyOnClose
      extra={
        <Space>
          {/* 「按 BOM 补全」已去掉: 改 BOM 现在自动重算在制订单配件 (2026-06-12) */}
          <Popconfirm
            title="把本单所有配件标为已到货？" description="清掉缺料报警(历史单常用)。"
            okText="确认" cancelText="取消" onConfirm={() => markAllMut.mutate()}
          >
            <Button size="small" type="primary" loading={markAllMut.isPending}
              disabled={bomStatus?.status !== 'matched'}>一键配齐</Button>
          </Popconfirm>
        </Space>
      }
    >
      {open && orderId !== null && <PurchaseCostLinks orderId={orderId} />}
      {(bomStatus?.status === 'pending_review' || bomStatusError) && (
        <Alert type="warning" showIcon style={{ marginBottom: 12 }} message="配件清单待核"
          description={bomStatusError ? '暂时无法核对该规格的 BOM，请稍后重试。' : bomStatus?.message} />
      )}
      {criticalCount > 0 && (
        <Alert
          type="error" showIcon style={{ marginBottom: 12 }}
          message={`${criticalCount} 项配件临近发货仍未到货，请尽快处理`}
        />
      )}
      <Space style={{ marginBottom: 12 }}>
        <Typography.Text type="secondary">
          需采购 {purchaseItems.length} 项 · 待到货 <b>{pendingCount}</b> · 工厂提供 {factoryItems.length} 项
        </Typography.Text>
      </Space>
      <Table<AccessoryItem>
        rowKey="id"
        loading={isLoading}
        dataSource={items}
        columns={columns}
        pagination={false}
        size="small"
        scroll={{ x: 1000 }}
        rowClassName={(r) => (r.source === '客户备注' ? 'extra-accessory-row' : '')}
        locale={{ emptyText: bomStatus?.match_type === 'purchased_finished_goods' ? '外购成品，无需配件 BOM' : '该规格尚无明确配件清单，请先核对并补齐 BOM' }}
      />
      <style>{`.extra-accessory-row td { background: #fff7e6; }`}</style>
    </Drawer>
  );
}
