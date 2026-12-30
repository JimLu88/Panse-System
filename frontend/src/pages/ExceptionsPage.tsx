import {
  Alert,
  Badge,
  Button,
  Collapse,
  Descriptions,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Radio,
  Segmented,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
  message,
} from 'antd';
import { DownOutlined, EditOutlined, ReloadOutlined, RobotOutlined, UpOutlined } from '@ant-design/icons';
import { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AiDiagnoseResult,
  DataException,
  aiDiagnose,
  factoryDeadOrderCandidates,
  factoryDeadOrderRematch,
  fixException,
  getExceptionsSummary,
  listExceptions,
  refreshExceptions,
  resolveException,
  resolveImportConflict,
  resolvePriceVariance,
} from '../api/client';

const severityColor: Record<string, string> = {
  info: 'blue',
  warning: 'orange',
  error: 'red',
};

const severityLabel: Record<string, string> = {
  info: '提示',
  warning: '警告',
  error: '严重',
};

const statusLabel: Record<string, string> = {
  open: '待处理',
  resolved: '已解决',
  ignored: '已忽略',
};

// 来源表英文 → 中文 (与飞书绑定一致, 额外含对账等虚拟来源)
const SOURCE_TABLE_LABELS: Record<string, string> = {
  products: '产品表', pricing_sku: '定价表', bom_lines: 'BOM 表', materials: '物料价格',
  product_inventory: '成品库存', part_inventory: '配件库存', orders: '销售订单',
  factory_orders: '工厂下单', factory_reconciliations: '工厂对账', alipay_flows: '支付宝流水',
  account_balances: '账户余额', wood_losses: '木材损耗', samples: '样品',
  brand_marketing: '品牌营销', promotion_flows: '推广记录', daily_operations: '日常经营',
  order_details: '订单细节', outsourcing_expenses: '人员外包', after_sales: '售后',
  customers: '客户', wanshifu_bills: '万师傅安装账单', logistics_bills: '物流费账单',
  refill_records: '补单对账', suppliers: '供应商', part_purchases: '配件采购',
  reconciliation: '财务对账',
};

// ============ 异常分类体系 (产品经理视角, 让非技术同事看得懂) ============
// 6 大类: 产品资料 / 订单 / 对账财务 / 库存 / 售后 / 系统导入
type CategoryKey = 'sync' | 'product' | 'order' | 'finance' | 'inventory' | 'aftersales' | 'system';

const CATEGORY_META: Record<CategoryKey, { label: string; color: string; desc: string }> = {
  sync: { label: '同步冲突', color: 'red', desc: '飞书与系统同一条数据两边都改过，需要你裁决以哪边为准' },
  product: { label: '产品资料问题', color: 'magenta', desc: '产品、物料或定价的资料有缺失或填错' },
  order: { label: '订单问题', color: 'blue', desc: '订单本身缺少必要信息（成本、物流、数量等）' },
  finance: { label: '对账 / 财务问题', color: 'gold', desc: '支付宝流水、工厂对账、外包费用对不上账' },
  inventory: { label: '库存问题', color: 'volcano', desc: '库存数量异常，如负库存、超卖' },
  aftersales: { label: '售后问题', color: 'purple', desc: '售后 / 退货数据缺失' },
  system: { label: '系统 / 导入问题', color: 'geekblue', desc: '数据导入、AI 核查、状态变更相关' },
};

// 每种异常: 归到哪一类 + 友好名称 + 一句话大白话(发生了什么 / 该去哪修)
type TypeMeta = { category: CategoryKey; label: string; hint: string };
const TYPE_META: Record<string, TypeMeta> = {
  finance_flow_review: { category: 'finance', label: '财务复核 · 流水用途和订单成本',
    hint: '财务核付款凭证和已计成本。同事只填飞书现有清单，已答的不用再填。回复须经核实后才能销账。' },
  coupon_batch_review: { category: 'finance', label: '消费券批次扣费返还待核',
    hint: '按支付日核对官方规则、确收期限、扣费、退券及返还；核清实际后才冲抵预估。' },
  finance_order_fee_review: { category: 'finance', label: '消费券流水缺原订单归属',
    hint: '逐单核原订单及所属年度，不将历史扣款直接重复加到本年费用。' },
  // —— 产品资料问题 ——
  dangling_product_code: { category: 'product', label: '订单的产品编码在产品表里找不到',
    hint: '订单上填的产品编码，在「产品总表」里查不到对应产品。多半是产品还没建档，或编码填错了。请去产品页新建该产品，或修正订单里的编码。' },
  custom_material_missing_price: { category: 'product', label: '定制物料没填价格',
    hint: '这是定制类物料，但没有设置价格，会导致报价 / 成本算不出来。请去「物料表」补上该物料的价格。' },
  non_positive_price: { category: 'product', label: '物料价格 ≤ 0',
    hint: '物料价格是 0 或负数，应该是个正常单价。请去「物料表」修正该物料的价格。' },
  missing_material_autocreated: { category: 'product', label: '系统自动建了临时物料',
    hint: '导入时找不到对应物料，系统先建了个临时物料（编码 AC 开头占位）。请去「物料表」补全它的名称和价格。' },
  pricing_below_cost: { category: 'product', label: '定价低于成本（亏本）',
    hint: '这个 SKU 的售价比成本还低，卖出去就是亏的。请检查「定价」页的售价或成本是否填错。' },
  custom_sku_detected: { category: 'product', label: '识别到定制 SKU',
    hint: '系统判断这是一个定制款 SKU（仅提示）。核对无误后点「已处理」即可。' },
  unknown_product_code: { category: 'product', label: '库存里的产品编码不存在',
    hint: '库存表里的产品编码，在「产品总表」里查不到。请先建档该产品，或修正库存里的编码。' },

  // —— 订单问题 ——
  order_missing_cost: { category: 'order', label: '订单没填成本',
    hint: '这笔订单理论成本和实际成本都是空的，无法算毛利。点「补填」直接录入成本。' },
  order_missing_tracking: { category: 'order', label: '已发货订单缺物流单号',
    hint: '订单已发货但没填物流单号，客户查不到件。点「补填」录入承运商和物流单号。' },
  order_qty_invalid: { category: 'order', label: '订单数量 ≤ 0',
    hint: '订单数量是 0 或负数，明显不对。请去订单页修正数量。' },
  ship_before_order: { category: 'order', label: '发货日期早于下单日期',
    hint: '发货时间比下单时间还早，日期对不上。请核对该订单的下单 / 发货日期。' },
  signoff_questioned: { category: 'order', label: '订单签收存疑',
    hint: '物流确认和人工确认这两个核对环节没有同时完成。点「补填」补全物流信息并核对。' },
  autofill_missing_product_code: { category: 'order', label: '订单缺产品编码，无法生成工厂单',
    hint: '订单没有产品编码，系统没法自动生成工厂下单草稿。点「补填」补上产品编码。' },
  refill_unmatched: { category: 'order', label: '补单找不到对应主订单',
    hint: '补单记录里的订单号，在主订单表里匹配不到。点「补填」确认 / 修正关联订单号。' },

  // —— 对账 / 财务问题 ——
  order_missing_alipay: { category: 'finance', label: '订单缺支付宝收款流水',
    hint: '这笔订单找不到对应的支付宝收款记录，无法核实是否真收到钱。请去「支付宝流水」页关联对应流水。' },
  order_payment_pending_confirmation: { category: 'finance', label: '待客户确认收货',
    hint: 'ERP 尚未取得淘宝确认收货日期；这不等于客户一定尚未确认，也不代表货款已到账。请核对平台状态或补导含确认时间的订单报表。' },
  alipay_missing_txn: { category: 'finance', label: '支付宝流水缺交易号',
    hint: '这条支付宝流水没有交易流水号，无法对账。请去支付宝后台找到该笔，补填交易流水号。' },
  duplicate_alipay_flow: { category: 'finance', label: '支付宝流水跨账户重复',
    hint: '同一个交易流水号在「多个不同账户」里出现，可能重复入账。请合并或删除重复记录。（同一账户内同号的「在线支付＋分账」是正常配对，不算重复。）' },
  alipay_duplicate_flow: { category: 'finance', label: '支付宝流水疑似重复',
    hint: '同一账户里出现「同流水号＋同交易类型」的多条流水，可能是导入重跑或手工补录造成的重复，会把收入或手续费重复计一遍。请核对后删除多余的，仅保留一条。注意：同号但交易类型不同（在线支付＝收款 / 分账＝手续费）是正常配对，不会报这个异常。' },
  factory_recon_incomplete: { category: 'finance', label: '工厂对账单缺字段',
    hint: '工厂对账缺少账单金额 / 已付金额 / 支付宝流水号。点「补填」补全这些字段。' },
  factory_recon_unbalanced: { category: 'finance', label: '工厂对账不平（未付清 / 超付）',
    hint: '工厂账单金额和实际支付对不上：未付清＝账单大于实付（还欠工厂钱），超付＝实付大于账单（多付了）。请核对工厂账单与支付宝付款流水，补付 / 退回差额或登记说明。' },
  factory_payment_flow_missing: { category: 'finance', label: '工厂付款流水待匹配（我们→工厂）',
    hint: '工厂月结已对账（账单金额已录），但系统里没找到我们付给工厂的支付宝流水（方向：我们→工厂）。请核实以什么账户 / 形式付的（单笔近似，或多笔加总近似工厂月结额），若从爱群号付请导入爱群号流水，匹配后即可消账。' },
  unclassified_purchase: { category: 'finance', label: '存疑采购（流水自动归类）',
    hint: '一笔支出流水对不上任何已知用途，系统先把它「猜」成了采购记录。请核对这笔钱的真实用途（采购 / 日常经营 / 外包 / 其它），修正归类或补全配件信息。' },
  outsourcing_missing: { category: 'finance', label: '外包费用缺字段',
    hint: '外包费用缺支付宝流水号或支付日期，无法核账。点「补填」补全。' },
  reconciliation_diff: { category: 'finance', label: '对账差异超阈值',
    hint: '对账时发现金额差异超过了允许范围。请用 AI 平滑或人工复核这笔差异。' },

  // —— 库存问题 ——
  negative_inventory: { category: 'inventory', label: '可用库存为负',
    hint: '可用库存（物理库存 − 锁定）算出来是负数，多半是出入库记反或漏记。请核对出入库单据。' },
  inventory_anomaly: { category: 'inventory', label: '库存数据异常',
    hint: '物理库存为负，或锁定数量超过了物理库存。请去库存页核对数量。' },

  // —— 售后问题 ——
  aftersales_empty: { category: 'aftersales', label: '售后表为空',
    hint: '系统里一条售后记录都没有。请在售后 / 退货页录入，或用 Excel 导入历史售后数据。' },

  // —— 系统 / 导入问题 ——
  import_conflict: { category: 'system', label: '表格导入冲突',
    hint: '重新导入 Excel 时，发现导入数据与系统已有记录的某些字段不一致。请对比新旧两个版本后，选择"采用新值"（使用导入数据）或"保留旧值"（不改动）。' },
  stale_import: { category: 'system', label: '导入数据太旧',
    hint: '已经很久没导入新订单了，大盘数据可能不是最新的。请去「导入」页上传最新的订单 Excel。' },
  forced_status_transition: { category: 'system', label: '订单状态被强制变更',
    hint: '有人绕过正常流程强制改了订单状态。请查审计日志确认这次变更是否合理。' },
  feishu_conflict: { category: 'sync', label: '飞书与系统数据冲突',
    hint: '飞书和系统里同一条数据不一样，需要你决定以哪边为准。点「去飞书裁决」处理。' },
  feishu_extra_field: { category: 'sync', label: '飞书表有多余的列',
    hint: '飞书表里有系统没有的列。点「去飞书裁决」选择删除该列（以系统为准）或保留。' },
  ai_logic_check: { category: 'system', label: 'AI 核查发现疑点',
    hint: 'AI 在导入后核查时发现了一处逻辑疑点。请人工复核确认。' },

  // —— 补全翻译 (2026-06-14): 以下类型原先没有中文名, 界面会直接显示英文 code ——
  alipay_balance_gap: { category: 'finance', label: '支付宝账户余额对不上',
    hint: '账户期末余额与按流水推算出来的余额对不上(有缺口)。请核对该账户的支付宝流水是否漏记/重复, 或期初余额是否填错。' },
  factory_order_uncovered: { category: 'order', label: '订单有成本但没有工厂下单记录',
    hint: '订单已成交且有成本, 但系统里找不到对应的工厂下单记录。请去「工厂下单」补建该订单的下单记录, 或确认是否无需下单。' },
  material_placeholder: { category: 'product', label: '物料名称还是占位(未填真名)',
    hint: '这个料号在物料库里的名称还是占位符, 且已被 BOM 引用。请去「物料表」把它的真实名称和价格补全。' },
  custom_order_missing_cost_basis: { category: 'order', label: '定制订单缺成本依据',
    hint: '定制订单既没有工厂实际成本, 也没有定制加价, 无法核算成本/毛利。请去订单页补填工厂成本或定制加价。' },
  pricing_bom_drift: { category: 'product', label: '定价配件成本与 BOM 不一致',
    hint: '这个 SKU 的「定价里记的配件成本」和「BOM 实际算出来的」对不上(漂移)。请核对 BOM 或重新同步定价配件成本。' },
  alipay_flow_no_missing: { category: 'finance', label: '缺支付宝流水号',
    hint: '这条记录(售后/退款等)应有对应的支付宝流水号但没填, 无法核账。请补填支付宝流水号。' },
  refill_record_missing: { category: 'order', label: '标记为补单但找不到补单记录',
    hint: '订单标了「是否补单=是」, 但补单对账表里没有对应记录。请去「补单对账」补录该订单的补单记录。' },
  missing_taobao_mapping: { category: 'product', label: '产品缺淘宝映射',
    hint: '产品缺少淘宝/对应表的映射字段, 导入订单时无法按对应表自动回填产品编码。请去产品页补全映射。' },
  misclassified_purchase: { category: 'finance', label: '采购疑似归类错误',
    hint: '一条采购记录的名称里含有疑似别的用途的关键词, 可能归类错了。请核对这笔钱的真实用途并修正归类。' },
  bom_product_collision: { category: 'product', label: 'SKU 在 BOM 里挂了多个产品(会串料)',
    hint: '同一个 SKU 编码在 BOM 里对应了多个产品, 按它生成配件清单会串料。请去 BOM 表把多余的产品关联清掉, 只留正确的一个。' },
  promotion_recharge_unmatched: { category: 'finance', label: '推广充值缺支付宝流水号',
    hint: '推广充值记录没填支付宝流水号, 无法核对充值出账。请补填对应的支付宝流水号。' },
  order_no_unresolved: { category: 'finance', label: '支付宝流水的订单号无法匹配',
    hint: '这条支付宝流水带的订单号在系统里匹配不到对应订单。请核对订单号是否填错, 或该订单是否还没导入。' },
  material_name_conflict: { category: 'product', label: '料号名称冲突(物料库与 BOM 不一致)',
    hint: '同一个料号, 在「物料库」和「BOM」里写的名称不一样, 等于同一编码指了两种物料。请统一成正确的名称。' },
  flow_not_found: { category: 'finance', label: '工厂对账的支付宝流水号找不到',
    hint: '工厂对账里填的支付宝流水号, 在支付宝流水表里查不到。请核对流水号是否填错, 或该流水是否还没导入。' },
  cost_ratio_outlier: { category: 'finance', label: '成本率异常(待逐单核)',
    hint: '该单的成本÷实付落在异常区间: 低于60%(毛利偏高,疑成本估低/漏配件)或高于90%(毛利偏低/亏,疑成本估高);差价小额单按85%估算的也在此提示。逐单核实成本,补录工厂实际成本后自动消除。' },
  factory_bill_on_dead_order: { category: 'finance', label: '工厂账单挂在已取消/退款单上',
    hint: '工厂已下单、成本真实发生, 但它挂着的销售单已取消或全额退款 —— 成本会"丢失"。多半是客户取消后又重下了一单, 货其实做给了重下单。点「重新匹配」, 系统会按【同客户】列出其它有效订单候选, 选中后把这笔工厂成本改挂过去并自动消异常。' },
};

const typeMeta = (t: string): TypeMeta =>
  TYPE_META[t] ?? { category: 'system', label: t, hint: '系统检测到一处数据异常，请人工核查后处理。' };
const typeLabel = (t: string) => typeMeta(t).label;
const SEVERITY_RANK: Record<string, number> = { error: 3, warning: 2, info: 1 };
const CATEGORY_ORDER: CategoryKey[] = ['sync', 'product', 'order', 'finance', 'inventory', 'aftersales', 'system'];

// 根据异常类型渲染不同的补填字段
function FixFormFields({ exc }: { exc: DataException }) {
  const t = exc.exception_type;
  if (t === 'order_missing_cost') return (
    <>
      <Form.Item name="theoretical_cost" label="理论成本 (¥)"><InputNumber style={{ width: '100%' }} min={0} step={0.01} /></Form.Item>
      <Form.Item name="actual_cost" label="实际成本 (¥)"><InputNumber style={{ width: '100%' }} min={0} step={0.01} /></Form.Item>
    </>
  );
  if (t === 'order_missing_alipay') return (
    <Form.Item name="remark" label="备注 (临时标注流水号)"><Input /></Form.Item>
  );
  if (t === 'order_missing_tracking') return (
    <>
      <Form.Item name="carrier" label="承运商"><Input placeholder="顺丰 / 京东 / 德邦" /></Form.Item>
      <Form.Item name="tracking_no" label="物流单号" rules={[{ required: true }]}><Input /></Form.Item>
    </>
  );
  if (t === 'alipay_missing_txn') return (
    <Form.Item name="transaction_no" label="交易流水号" rules={[{ required: true }]}><Input /></Form.Item>
  );
  if (t === 'factory_recon_incomplete') return (
    <>
      <Form.Item name="bill_amount" label="工厂账单金额"><InputNumber style={{ width: '100%' }} step={0.01} /></Form.Item>
      <Form.Item name="paid_amount" label="实际支付金额"><InputNumber style={{ width: '100%' }} step={0.01} /></Form.Item>
      <Form.Item name="alipay_flow_no" label="支付宝流水号"><Input /></Form.Item>
    </>
  );
  if (t === 'outsourcing_missing') return (
    <>
      <Form.Item name="alipay_flow_no" label="支付宝流水号"><Input /></Form.Item>
      <Form.Item name="payment_date" label="支付日期"><Input type="date" /></Form.Item>
    </>
  );
  if (t === 'stale_import') return (
    <Alert type="warning" message="导入时间过旧" description="请前往「截图录单」或 Excel 导入页面，导入最新的订单数据后此异常将自动消除。" showIcon />
  );
  if (t === 'refill_unmatched') return (
    <>
      <Alert type="info" message="补单记录字段缺失或无法匹配主订单" style={{ marginBottom: 8 }} showIcon />
      <Form.Item name="order_no" label="关联订单号"><Input placeholder="主订单号" /></Form.Item>
      <Form.Item name="product_code" label="产品编码"><Input placeholder="如 P001" /></Form.Item>
    </>
  );
  if (t === 'aftersales_empty') return (
    <Alert type="info" message="售后表为空" description="请通过 Excel 导入上传售后记录（aftersales 标签页），导入后此异常将自动消除。" showIcon />
  );
  if (t === 'signoff_questioned') return (
    <>
      <Alert type="warning" message="订单签收存疑，请核对物流信息后填写" style={{ marginBottom: 8 }} showIcon />
      <Form.Item name="carrier" label="承运商"><Input placeholder="顺丰 / 京东 / 德邦" /></Form.Item>
      <Form.Item name="tracking_no" label="物流单号" rules={[{ required: true }]}><Input /></Form.Item>
    </>
  );
  if (t === 'autofill_missing_product_code') return (
    <>
      <Alert type="info" message="缺产品编码，无法自动生成工厂下单草稿" style={{ marginBottom: 8 }} showIcon />
      <Form.Item name="product_code" label="产品编码" rules={[{ required: true }]}><Input placeholder="如 P001" /></Form.Item>
      <Form.Item name="product_name" label="产品名称（选填）"><Input /></Form.Item>
    </>
  );
  // 通用: 显示提示
  return (
    <Alert type="info" message="此异常类型无内联补填模板，请手动前往对应页面修改后点「已处理」。" />
  );
}

// 导入冲突详情展示: 对比旧值和新值
function ImportConflictDetail({ exc }: { exc: DataException }) {
  const ctx = exc.context as { diffs?: Array<{ field: string; old: unknown; new: unknown }> } | null;
  const diffs = ctx?.diffs ?? [];
  if (diffs.length === 0) return <Typography.Text type="secondary">无差异详情</Typography.Text>;
  return (
    <Table
      size="small"
      pagination={false}
      dataSource={diffs.map((d, i) => ({ ...d, key: i }))}
      columns={[
        { title: '字段', dataIndex: 'field', width: 160 },
        { title: '现有值（旧）', dataIndex: 'old', render: (v) => <span style={{ color: '#cf1322' }}>{v === null || v === undefined ? '—' : String(v)}</span> },
        { title: '导入值（新）', dataIndex: 'new', render: (v) => <span style={{ color: '#389e0d' }}>{v === null || v === undefined ? '—' : String(v)}</span> },
      ]}
    />
  );
}

// #6 工厂账单挂已取消单 → 重新匹配到同客户其它有效单
function RematchModal({
  exc, onClose, onResolved,
}: { exc: DataException | null; onClose: () => void; onResolved: () => void }) {
  const cancelledNo = (exc?.context as { order_no?: string } | null)?.order_no;
  const [picked, setPicked] = useState<string | undefined>(undefined);
  useEffect(() => { setPicked(undefined); }, [exc?.id]);
  const { data, isLoading } = useQuery({
    queryKey: ['factory-dead-cands', cancelledNo],
    queryFn: () => factoryDeadOrderCandidates(cancelledNo as string),
    enabled: !!exc && !!cancelledNo,
  });
  const mut = useMutation({
    mutationFn: (newNo: string) => factoryDeadOrderRematch(cancelledNo as string, newNo),
    onSuccess: (r) => {
      message.success(`已把 ¥${r.moved_amount} 工厂成本改挂到 ${r.new_order_no}，并清除 ${r.closed_exceptions} 条异常`);
      onResolved();
      onClose();
    },
    onError: (e: any) => message.error(e?.response?.data?.detail ?? '重新匹配失败'),
  });
  return (
    <Modal
      title="工厂账单 → 重新匹配到同客户有效单"
      open={!!exc}
      onCancel={onClose}
      onOk={() => picked && mut.mutate(picked)}
      okText="确定重新匹配"
      okButtonProps={{ disabled: !picked, loading: mut.isPending }}
      destroyOnClose
      width={680}
    >
      {exc && (
        <Space direction="vertical" style={{ width: '100%' }}>
          <Alert
            type="warning"
            showIcon
            message={`原单(已取消/退款): ${cancelledNo ?? '—'}　客户: ${data?.customer_name ?? '—'}　工厂成本合计 ¥${data?.bill_total ?? '?'}`}
            description={data?.bill_detail ? `账单详情: ${data.bill_detail}` : undefined}
          />
          {isLoading ? (
            <div style={{ textAlign: 'center', padding: 24 }}><Spin /></div>
          ) : data && data.candidates.length > 0 ? (
            <>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                选择把这笔工厂成本改挂到该客户的哪个有效订单（按产品相似度排序，成本会随之搬过去）：
              </Typography.Text>
              <Radio.Group
                value={picked}
                onChange={(e) => setPicked(e.target.value)}
                style={{ width: '100%' }}
              >
                <Space direction="vertical" style={{ width: '100%' }}>
                  {data.candidates.map((c) => (
                    <Radio key={c.order_no} value={c.order_no} style={{ width: '100%' }}>
                      <Space wrap size="small">
                        <Tag color="blue">{c.match_pct}%</Tag>
                        <code style={{ fontSize: 12 }}>{c.order_no}</code>
                        <Tag>{c.status}</Tag>
                        <span style={{ fontSize: 12 }}>{c.order_date ?? ''}</span>
                        <span style={{ fontSize: 12, color: '#888' }}>{(c.product_name ?? '').slice(0, 20)}</span>
                        {c.has_actual_cost && <Tag color="orange">已有成本</Tag>}
                      </Space>
                    </Radio>
                  ))}
                </Space>
              </Radio.Group>
            </>
          ) : (
            <Empty description={data?.note ?? '同客户无其它有效单，请人工核实'} />
          )}
        </Space>
      )}
    </Modal>
  );
}

export default function ExceptionsPage() {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const [scope, setScope] = useState('all');
  const [rematchOpen, setRematchOpen] = useState<DataException | null>(null);
  const [status, setStatus] = useState<'open' | 'resolved' | 'ignored'>('open');
  const [diagnoseOpen, setDiagnoseOpen] = useState<{ exc: DataException; result?: AiDiagnoseResult } | null>(null);
  const [fixOpen, setFixOpen] = useState<DataException | null>(null);
  const [conflictOpen, setConflictOpen] = useState<DataException | null>(null);
  const [fixForm] = Form.useForm();

  const { data, isLoading } = useQuery({
    queryKey: ['exceptions', status],
    queryFn: () => listExceptions(status, 5000),
  });

  // 准确聚合 (GROUP BY, 不依赖明细是否被截断)
  const { data: summary } = useQuery({
    queryKey: ['exceptions-summary', status],
    queryFn: () => getExceptionsSummary(status),
  });

  // 顶栏角标只统计 warning/error (排除 info), 这里统计三档供页面对账, 解释"角标数 ≠ 页面数"的困惑
  const severityCount = useMemo(() => {
    const out = { info: 0, warning: 0, error: 0 };
    (data ?? []).forEach((e) => {
      out[e.severity as 'info' | 'warning' | 'error'] =
        (out[e.severity as 'info' | 'warning' | 'error'] ?? 0) + 1;
    });
    return out;
  }, [data]);

  const resolveMut = useMutation({
    mutationFn: ({ id, s, f }: { id: number; s: 'resolved' | 'ignored'; f?: boolean }) =>
      resolveException(id, s, f ?? false),
    onSuccess: (_r, vars) => {
      message.success(vars.s === 'resolved' ? '复核通过, 已销账' : '已强制忽略, 不再提醒');
      qc.invalidateQueries({ queryKey: ['exceptions'] });
      qc.invalidateQueries({ queryKey: ['exceptions-summary'] });
    },
    onError: (e: any) => {
      // 409 = 复核未通过: 问题还在, 不销账 (用户拍板: 还存在就不能跳过去)
      message.warning(e?.response?.data?.detail ?? e?.message ?? '操作失败', 6);
    },
  });

  // 配件采购价差: ①更新物料库标准价(采购价即新标准) ②0.85兜底(特殊情况不改标准价) — 用户 2026-07-08
  const priceVarMut = useMutation({
    mutationFn: ({ id, action }: { id: number; action: 'update_material' | 'fallback_085' }) =>
      resolvePriceVariance(id, action),
    onSuccess: (_r, vars) => {
      message.success(vars.action === 'update_material' ? '已更新物料库标准价, 异常销账' : '已按0.85兜底处理, 异常销账');
      qc.invalidateQueries({ queryKey: ['exceptions'] });
      qc.invalidateQueries({ queryKey: ['exceptions-summary'] });
    },
    onError: (e: any) => message.error(e?.response?.data?.detail ?? '处理失败'),
  });

  const diagnoseMut = useMutation({
    mutationFn: (id: number) => aiDiagnose(id),
    onSuccess: (result) => {
      setDiagnoseOpen((prev) => (prev ? { ...prev, result } : null));
    },
    onError: (e: any) => message.error(e?.response?.data?.detail ?? 'AI 调用失败'),
  });

  // scanMut / dqMut / recheckMut 已删 (用户拍板 2026-06-17): 扫描+复核全部并入实时同步, 不再手动触发。
  // 刷新异常 (用户 2026-06-24): 一键 重新扫描(纳入新异常) + 销账已解决, 手动触发那套自动流程。
  const refreshMut = useMutation({
    mutationFn: refreshExceptions,
    onSuccess: (r) => {
      message.success(`刷新完成：新增 ${r.new_found} 条，清除已解决 ${r.closed} 条，当前未处理 ${r.open_now} 条`);
      qc.invalidateQueries({ queryKey: ['exceptions'] });
      qc.invalidateQueries({ queryKey: ['exceptions-summary'] });
    },
    onError: (e: any) => message.error(e?.response?.data?.detail ?? '刷新失败'),
  });

  const fixMut = useMutation({
    mutationFn: ({ id, fields }: { id: number; fields: Record<string, unknown> }) =>
      fixException(id, fields),
    onSuccess: () => {
      message.success('已补填并解除异常');
      setFixOpen(null);
      fixForm.resetFields();
      qc.invalidateQueries({ queryKey: ['exceptions'] });
      qc.invalidateQueries({ queryKey: ['exceptions-summary'] });
    },
    onError: (e: any) => message.error(e?.response?.data?.detail ?? '补填失败'),
  });

  const conflictMut = useMutation({
    mutationFn: ({ id, choice }: { id: number; choice: 'new' | 'old' }) =>
      resolveImportConflict(id, choice),
    onSuccess: (_, vars) => {
      message.success(vars.choice === 'new' ? '已采用导入新值' : '已保留现有值');
      setConflictOpen(null);
      qc.invalidateQueries({ queryKey: ['exceptions'] });
      qc.invalidateQueries({ queryKey: ['exceptions-summary'] });
    },
    onError: (e: any) => message.error(e?.response?.data?.detail ?? '操作失败'),
  });

  const handleDiagnose = (exc: DataException) => {
    setDiagnoseOpen({ exc });
    diagnoseMut.mutate(exc.id);
  };

  // 按异常类型分组
  const groups = useMemo(() => {
    const m = new Map<string, DataException[]>();
    (data ?? []).forEach((e) => {
      const flow = e.exception_type === 'finance_flow_review';
      if (status === 'open' && scope !== 'all' && (scope === 'flow') !== flow) return;
      const arr = m.get(e.exception_type) ?? [];
      arr.push(e);
      m.set(e.exception_type, arr);
    });
    return Array.from(m.entries())
      .map(([type, items]) => ({
        type,
        items,
        worst: items.reduce((s, e) => Math.max(s, SEVERITY_RANK[e.severity] ?? 0), 0),
      }))
      .sort((a, b) => b.worst - a.worst || b.items.length - a.items.length);
  }, [data, status, scope]);

  // 再按 6 大类归拢: 每个分类下挂它的异常类型组
  const categories = useMemo(() => {
    // 不重要异常 (用户拍板 2026-06-12): 纯 info 级的组从主分类剥出来,
    // 收进页尾一个灰显、默认折叠的"不重要"分类 — 看不看都行, 不打扰主流程。
    // 存疑采购(流水自动归类)恒归此组: 系统自动把支出"猜"成采购、待人工核归类, 不是真财务差错、不影响业务 (用户 2026-06-30)。
    const ALWAYS_MUTED = new Set(['unclassified_purchase']);
    const muted = groups.filter((g) => g.worst <= 1 || ALWAYS_MUTED.has(g.type));
    const main = groups.filter((g) => g.worst > 1 && !ALWAYS_MUTED.has(g.type));
    const byCat = new Map<CategoryKey, typeof groups>();
    main.forEach((g) => {
      const cat = typeMeta(g.type).category;
      const arr = byCat.get(cat) ?? [];
      arr.push(g);
      byCat.set(cat, arr);
    });
    const cats: any[] = CATEGORY_ORDER
      .filter((c) => byCat.has(c))
      .map((c) => {
        const gs = byCat.get(c)!;
        return {
          key: c,
          meta: CATEGORY_META[c],
          groups: gs,
          total: gs.reduce((s, g) => s + g.items.length, 0),
          worst: gs.reduce((s, g) => Math.max(s, g.worst), 0),
        };
      });
    if (muted.length) {
      cats.push({
        key: 'muted',
        meta: {
          label: '待录入/未完成',
          color: 'green',
          desc: '信息待补齐或流程未走完，不影响当前业务，有空再处理即可。',
        },
        groups: muted,
        total: muted.reduce((s, g) => s + g.items.length, 0),
        worst: 1,
      });
    }
    return cats;
  }, [groups]);

  const [activeKeys, setActiveKeys] = useState<string[]>([]);
  const allExpanded = groups.length > 0 && activeKeys.length === groups.length;
  const toggleAll = () => setActiveKeys(allExpanded ? [] : groups.map((g) => g.type));

  const columns = [
    {
      title: '严重度',
      dataIndex: 'severity',
      width: 80,
      render: (v: string) => <Tag color={severityColor[v] ?? 'default'}>{severityLabel[v] ?? v}</Tag>,
    },
    { title: '来源表', dataIndex: 'source_table', width: 120,
      render: (v: string) => SOURCE_TABLE_LABELS[v] ?? v },
    {
      title: '主键',
      dataIndex: 'source_pk',
      width: 130,
      render: (v: string | null) => (v ? <code style={{ fontSize: 11 }}>{v}</code> : '-'),
    },
    {
      title: '异常类型', dataIndex: 'exception_type', width: 220,
      render: (t: string) => (
        <Space direction="vertical" size={0}>
          <span>{typeLabel(t)}</span>
        </Space>
      ),
    },
    { title: '描述', dataIndex: 'description', ellipsis: false,
      render: (text: string, row: DataException) => {
        if (row.exception_type !== 'finance_flow_review') return text;
        const ctx = row.context as { review_route?: { state: string; checked_at?: string; item?: string } } | null;
        const route = ctx?.review_route;
        const label = route?.state === 'answered' ? '飞书已有答复，待财务复核'
          : route?.state === 'listed' ? '已列飞书，以原表为准'
          : route?.state === 'changed' ? '流水有变，重新核对' : '财务复核';
        return <><Tag color="blue" title={route?.checked_at ? '核对时间 ' + route.checked_at : undefined}>{label}</Tag>{text}</>;
      },
    },
    {
      title: '操作',
      width: 230,
      render: (_: unknown, row: DataException) => {
        if (row.status !== 'open') {
          return <Tag color={row.status === 'resolved' ? 'green' : 'default'}>{statusLabel[row.status] ?? row.status}</Tag>;
        }
        // 表格导入冲突: 显示专用裁决按钮
        if (row.exception_type === 'import_conflict') {
          return (
            <Space size="small" wrap>
              <Button
                size="small"
                type="primary"
                onClick={() => setConflictOpen(row)}
              >
                查看差异并裁决
              </Button>
              <Popconfirm
                title="强制忽略此异常?"
                description="忽略 = 永久不再提醒, 问题本身不会被修复。"
                okText="确认忽略" okButtonProps={{ danger: true }}
                onConfirm={() => resolveMut.mutate({ id: row.id, s: 'ignored', f: true })}
              >
                <Button size="small">强制忽略</Button>
              </Popconfirm>
            </Space>
          );
        }
        // 工厂账单挂已取消单: 专用「重新匹配」到同客户有效单 (用户 #6)
        if (row.exception_type === 'factory_bill_on_dead_order') {
          return (
            <Space size="small" wrap>
              <Button size="small" type="primary" onClick={() => setRematchOpen(row)}>
                重新匹配
              </Button>
              <Button size="small" icon={<RobotOutlined />} onClick={() => handleDiagnose(row)}>
                AI 分析
              </Button>
              <Popconfirm
                title="强制忽略此异常?"
                description="忽略 = 永久不再提醒, 问题本身不会被修复。"
                okText="确认忽略" okButtonProps={{ danger: true }}
                onConfirm={() => resolveMut.mutate({ id: row.id, s: 'ignored', f: true })}
              >
                <Button size="small">强制忽略</Button>
              </Popconfirm>
            </Space>
          );
        }
        // 配件采购价差: ①更新物料库标准价(采购价即新标准) ②0.85兜底(特殊情况不改标准价) — 用户 2026-07-08
        if (row.exception_type === 'purchase_price_variance') {
          return (
            <Space size="small" wrap>
              <Popconfirm
                title="把该配件的采购价写成物料库标准价?"
                description="用于采购价才是正确标准、物料库价过期的情况。改后此类异常下次复核自动销账。"
                okText="更新物料库"
                onConfirm={() => priceVarMut.mutate({ id: row.id, action: 'update_material' })}
              >
                <Button size="small" type="primary">更新物料库</Button>
              </Popconfirm>
              <Popconfirm
                title="按 0.85 兜底处理?"
                description="用于特殊情况: 不改物料库标准价, 成本按 0.85 兜底计算, 直接销账。"
                okText="0.85兜底"
                onConfirm={() => priceVarMut.mutate({ id: row.id, action: 'fallback_085' })}
              >
                <Button size="small">0.85兜底</Button>
              </Popconfirm>
              <Button size="small" icon={<RobotOutlined />} onClick={() => handleDiagnose(row)}>
                AI 分析
              </Button>
            </Space>
          );
        }
        // 飞书冲突 / 多余列: 解除必须走飞书设置页裁决, 不能内联补填, 否则两端不一致
        if (row.exception_type === 'feishu_conflict' || row.exception_type === 'feishu_extra_field') {
          return (
            <Space size="small" wrap>
              <Button size="small" type="primary" onClick={() => navigate('/feishu')}>
                去飞书裁决
              </Button>
              <Button size="small" icon={<RobotOutlined />} onClick={() => handleDiagnose(row)}>
                AI 分析
              </Button>
              <Popconfirm
                title="强制忽略此异常?"
                description="忽略 = 永久不再提醒, 问题本身不会被修复。"
                okText="确认忽略" okButtonProps={{ danger: true }}
                onConfirm={() => resolveMut.mutate({ id: row.id, s: 'ignored', f: true })}
              >
                <Button size="small">强制忽略</Button>
              </Popconfirm>
            </Space>
          );
        }
        return (
          <Space size="small" wrap>
            <Button
              size="small"
              icon={<EditOutlined />}
              onClick={() => { setFixOpen(row); fixForm.resetFields(); }}
            >
              补填
            </Button>
            <Button
              size="small"
              icon={<RobotOutlined />}
              onClick={() => handleDiagnose(row)}
            >
              AI 分析
            </Button>
            <Button
              size="small"
              type="primary"
              title="先自动复核问题是否已修复, 修好了才销账"
              onClick={() => resolveMut.mutate({ id: row.id, s: 'resolved' })}
            >
              已处理
            </Button>
            <Popconfirm
              title="强制忽略此异常?"
              description="忽略 = 永久不再提醒, 问题本身不会被修复。"
              okText="确认忽略" okButtonProps={{ danger: true }}
              onConfirm={() => resolveMut.mutate({ id: row.id, s: 'ignored', f: true })}
            >
              <Button size="small">强制忽略</Button>
            </Popconfirm>
          </Space>
        );
      },
    },
  ];

  // 分组面板内不再重复显示「异常类型」列 (面板标题已是分类)
  const panelColumns = columns.filter((c: any) => c.dataIndex !== 'exception_type');

  return (
    <Space direction="vertical" style={{ width: '100%' }} size="middle">
      <Space style={{ justifyContent: 'space-between', width: '100%' }}>
        <Typography.Title level={4} style={{ margin: 0 }}>
          异常处理 (Phase 3.5)
        </Typography.Title>
        <Space>
          <Button
            onClick={async () => {
              // 带鉴权的 blob 下载 (直链丢 Authorization 头会 401)
              const { api } = await import('../api/client');
              const resp = await api.get('/api/exceptions/export', { responseType: 'blob' });
              const url = window.URL.createObjectURL(resp.data as Blob);
              const a = document.createElement('a');
              a.href = url;
              a.download = '异常批注表.xlsx';
              document.body.appendChild(a);
              a.click();
              a.remove();
              window.URL.revokeObjectURL(url);
            }}
            title="按来源表导出: 每张源表一个 sheet, 出问题的行末列写异常批注"
          >
            导出批注表
          </Button>
          {/* 刷新异常 (用户 2026-06-24): 实时同步外, 给一个手动入口 —— 扫新异常进来 + 销账已解决的。 */}
          <Button
            type="primary"
            icon={<ReloadOutlined />}
            loading={refreshMut.isPending}
            onClick={() => refreshMut.mutate()}
          >
            刷新异常
          </Button>
          <Button
            icon={allExpanded ? <UpOutlined /> : <DownOutlined />}
            onClick={toggleAll}
            disabled={groups.length === 0}
          >
            {allExpanded ? '全部折叠' : '全部展开'}
          </Button>
          <Segmented
            value={status}
            onChange={(v) => { setScope('all'); setStatus(v as typeof status); }}
            options={[
              { label: '未处理', value: 'open' },
              { label: '已处理', value: 'resolved' },
              { label: '已忽略', value: 'ignored' },
            ]}
          />
        </Space>
      </Space>

      {status === 'open' && !isLoading && (summary?.total ?? data?.length ?? 0) > 0 && (() => {
        const sev = summary?.by_severity ?? {};
        const total = summary?.total ?? data?.length ?? 0;
        const err = sev.error ?? severityCount.error;
        const warn = sev.warning ?? severityCount.warning;
        const info = sev.info ?? severityCount.info;
        const loaded = data?.length ?? 0;
        const truncated = total > loaded;
        const flows = summary?.by_type?.finance_flow_review ??
          data?.filter(e => e.exception_type === 'finance_flow_review').length ?? 0;
        return (
          <Alert
            type={truncated ? 'warning' : 'info'}
            showIcon
            message={
              <span>
                共 <b>{total}</b> 条未处理异常：
                错误 <b>{err}</b> · 警告 <b>{warn}</b> · 提示 <b>{info}</b>
                {truncated && <>（本页已加载前 <b>{loaded}</b> 条明细）</>}
              </span>
            }
            description={
              <Space direction="vertical">
                <span>顶栏共 {err + warn} 条，未计提示。流水由财务逐笔复核，同事只填飞书清单中的空白项。</span>
                <Segmented value={scope} onChange={v => setScope(String(v))} options={[
                  { label: '全部', value: 'all' },
                  { label: `流水复核 ${flows}`, value: 'flow' },
                  { label: `其余含提示 ${total - flows}`, value: 'rest' },
                ]} />
              </Space>
            }
            style={{ marginBottom: 4 }}
          />
        );
      })()}

      {isLoading ? (
        <div style={{ textAlign: 'center', padding: 48 }}>
          <Spin tip="加载中..."><div style={{ minHeight: 40 }} /></Spin>
        </div>
      ) : groups.length === 0 ? (
        <Empty description={`没有${status === 'open' ? '未处理' : status === 'resolved' ? '已处理' : '已忽略'}的异常`} />
      ) : (
        <Space direction="vertical" style={{ width: '100%' }} size="large">
          {categories.map((cat) => (
            <div key={cat.key}>
              <Space style={{ marginBottom: 8 }} align="center">
                <Tag color={cat.meta.color} style={{ fontSize: 14, padding: '2px 10px', margin: 0 }}>
                  {cat.meta.label}
                </Tag>
                <Tag color={cat.key === 'muted' ? 'green' : cat.worst >= 3 ? 'red' : cat.worst === 2 ? 'orange' : 'blue'}>
                  共 {cat.total} 条
                </Tag>
                <Typography.Text
                  type={cat.key === 'muted' ? undefined : 'secondary'}
                  style={{ fontSize: 12, ...(cat.key === 'muted' ? { color: '#389e0d' } : {}) }}
                >
                  {cat.meta.desc}
                </Typography.Text>
              </Space>
              <Collapse
                activeKey={activeKeys}
                onChange={(k) => setActiveKeys(k as string[])}
                items={(cat.groups as typeof groups).map((g) => {
                  const meta = typeMeta(g.type);
                  const table = g.items[0]?.source_table;
                  return {
                    key: g.type,
                    label: (
                      <Space wrap>
                        <Badge status={g.worst >= 3 ? 'error' : g.worst === 2 ? 'warning' : 'processing'} />
                        <b>{meta.label}</b>
                        <Tag color={g.worst >= 3 ? 'red' : g.worst === 2 ? 'orange' : 'blue'}>{g.items.length}</Tag>
                        {table && <Tag>表: {SOURCE_TABLE_LABELS[table] ?? table}</Tag>}
                      </Space>
                    ),
                    children: (
                      <>
                        <Alert
                          type="info"
                          showIcon
                          style={{ marginBottom: 12 }}
                          message="这是什么问题"
                          description={meta.hint}
                        />
                        <Table<DataException>
                          rowKey="id"
                          dataSource={g.items}
                          columns={panelColumns as any}
                          pagination={g.items.length > 20 ? { pageSize: 100 } : false}
                          size="small"
                        />
                      </>
                    ),
                  };
                })}
              />
            </div>
          ))}
        </Space>
      )}

      <Modal
        title={
          <Space>
            <RobotOutlined />
            <span>AI 诊断 — 异常 #{diagnoseOpen?.exc.id}</span>
          </Space>
        }
        open={!!diagnoseOpen}
        onCancel={() => setDiagnoseOpen(null)}
        footer={[
          <Button key="ok" type="primary" onClick={() => setDiagnoseOpen(null)}>
            关闭
          </Button>,
        ]}
        width={700}
      >
        {diagnoseOpen && (
          <Space direction="vertical" style={{ width: '100%' }}>
            <Alert
              type="info"
              message={diagnoseOpen.exc.description}
              description={
                <Space size="small" wrap>
                  <Tag color={severityColor[diagnoseOpen.exc.severity]}>{diagnoseOpen.exc.severity}</Tag>
                  <Tag>{SOURCE_TABLE_LABELS[diagnoseOpen.exc.source_table] ?? diagnoseOpen.exc.source_table}</Tag>
                  <code>{diagnoseOpen.exc.source_pk}</code>
                </Space>
              }
            />
            {diagnoseMut.isPending ? (
              <div style={{ textAlign: 'center', padding: 24 }}>
                <Spin tip="AI 分析中...">
                  <div style={{ minHeight: 40 }} />
                </Spin>
              </div>
            ) : diagnoseOpen.result ? (
              diagnoseOpen.result.error ? (
                <Alert type="warning" showIcon message="AI 暂不可用" description={diagnoseOpen.result.error} />
              ) : (
                <>
                  <div
                    style={{
                      whiteSpace: 'pre-wrap',
                      background: '#f7f7f7',
                      padding: 12,
                      borderRadius: 6,
                    }}
                  >
                    {diagnoseOpen.result.text}
                  </div>
                  <div style={{ fontSize: 12, color: '#999' }}>
                    模型: {diagnoseOpen.result.model} · in={diagnoseOpen.result.input_tokens}
                    {' '}out={diagnoseOpen.result.output_tokens}
                    {' '}cache_read={diagnoseOpen.result.cache_read_tokens}
                  </div>
                </>
              )
            ) : null}
          </Space>
        )}
      </Modal>
      {/* 导入冲突裁决弹窗 */}
      <Modal
        title="表格导入冲突裁决"
        open={!!conflictOpen}
        onCancel={() => setConflictOpen(null)}
        footer={null}
        width={700}
        destroyOnClose
      >
        {conflictOpen && (
          <Space direction="vertical" style={{ width: '100%' }}>
            <Alert
              type="warning"
              showIcon
              message={`来源: ${SOURCE_TABLE_LABELS[conflictOpen.source_table] ?? conflictOpen.source_table} / ${conflictOpen.source_pk}`}
              description="以下字段在导入数据与现有记录之间存在差异，请选择保留哪个版本。"
            />
            <ImportConflictDetail exc={conflictOpen} />
            <Space style={{ marginTop: 16 }}>
              <Button
                type="primary"
                loading={conflictMut.isPending}
                onClick={() => conflictMut.mutate({ id: conflictOpen.id, choice: 'new' })}
              >
                采用新值（使用导入数据）
              </Button>
              <Button
                loading={conflictMut.isPending}
                onClick={() => conflictMut.mutate({ id: conflictOpen.id, choice: 'old' })}
              >
                保留旧值（不改动）
              </Button>
            </Space>
          </Space>
        )}
      </Modal>

      {/* #6 工厂账单重新匹配到同客户有效单 */}
      <RematchModal
        exc={rematchOpen}
        onClose={() => setRematchOpen(null)}
        onResolved={() => {
          qc.invalidateQueries({ queryKey: ['exceptions'] });
          qc.invalidateQueries({ queryKey: ['exceptions-summary'] });
        }}
      />

      {/* 内联补填弹窗 */}
      <Modal
        title={<span><EditOutlined style={{ marginRight: 6 }} />补填数据 — 异常 #{fixOpen?.id}</span>}
        open={!!fixOpen}
        onCancel={() => { setFixOpen(null); fixForm.resetFields(); }}
        onOk={() => fixForm.submit()}
        confirmLoading={fixMut.isPending}
        destroyOnClose
        width={520}
      >
        {fixOpen && (
          <Space direction="vertical" style={{ width: '100%' }}>
            <Descriptions size="small" column={1} bordered>
              <Descriptions.Item label="来源">{SOURCE_TABLE_LABELS[fixOpen.source_table] ?? fixOpen.source_table} / {fixOpen.source_pk}</Descriptions.Item>
              <Descriptions.Item label="问题">{fixOpen.description}</Descriptions.Item>
              <Descriptions.Item label="建议">{fixOpen.suggestion_action}</Descriptions.Item>
            </Descriptions>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              在下方填写要修正的字段值（字段名必须与系统字段一致）
            </Typography.Text>
            <Form
              form={fixForm}
              layout="vertical"
              onFinish={(vals) => {
                const ctx = fixOpen.context as Record<string, unknown> | null;
                // 动态生成补填表单基于 exception_type
                fixMut.mutate({ id: fixOpen.id, fields: vals });
              }}
            >
              <FixFormFields exc={fixOpen} />
            </Form>
          </Space>
        )}
      </Modal>
    </Space>
  );
}
