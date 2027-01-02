"""One visible routing registry and an independent cash-out coverage check.

Classification is not settlement evidence. This module never posts money;
allocations and exact source references, rather than a claimed flag, prove use.
"""
from collections import defaultdict
from copy import deepcopy
from hashlib import md5
import re
from app.services.unified_finance_pricing import money_cents

VERSION = 'cash-classification-20270102-v4'

# code, readable category, adapter route, accounting treatment
_RULES = (
    ('ai_software', 'AI与软件', 'period', '按实际支出计入期间费用；同一流水只计一次'),
    ('sample_development', '样品开发', 'period', '按实际支出计入期间费用；同一流水只计一次'),
    ('pending_review', '待核杂费', 'period', '保留支出预留，核实后替换原项'),
    ('other', '待核杂费', 'period', '保留支出预留，核实后替换原项'),
    ('salary', '人工费用', 'overlap', '每月计提；付款核销已有费用，不能再扣一遍'),
    ('rent', '房租', 'overlap', '每月计提；付款核销已有费用，不能再扣一遍'),
    ('tax', '税费', 'overlap', '核对原税费预留和实际税款，只补未覆盖部分'),
    ('logistics', '物流', 'overlap', '按订单费用核销；保留未分配付款，不能丢失余款'),
    ('freight_review', '运费归属待核', 'overlap', '运单费用、退货物流或快递补差按原单核对，退款与运费混合时先拆分，不自动记客户赔付'),
    ('freight_topup', '物流充值待核', 'overlap', '充值只记录付款，按运单消耗、退回和余额核销，不把充值再算一次运费'),
    ('service_pending', '上门服务待核', 'overlap', '万师傅原件核定安装或维修，再按原订单费用核销。未核清保留付款，不再扣费。'),
    ('install', '安装', 'overlap', '按订单费用核销；保留未分配付款，不能丢失余款'),
    ('packing_payment', '打包', 'overlap', '按订单或结算账期核销，同一付款只处理一次'),
    ('packing', '打包', 'overlap', '按订单或结算账期核销，同一付款只处理一次'),
    ('factory_payment', '木作', 'overlap', '核销已有订单木作成本，不在付款月重复扣货款'),
    ('boguan_payment', '配件', 'overlap', '实际账单覆盖同项预估；未分配部分保留待核'),
    ('parts', '配件', 'overlap', '实际账单覆盖同项预估；未分配部分保留待核'),
    ('aftersales', '售后', 'overlap', '关联原订单；已计退款不再重复计为售后费用'),
    ('internal_transfer', '内部划账', 'transfer', '本金不计收入费用；单独核对双方流水'),
    ('transfer', '内部划账', 'transfer', '本金不计收入费用；单独核对双方流水'),
    ('refill_transfer', '内部划账', 'transfer', '沿用原分类，仅处理历史资金记录，不执行交易'),
    ('promotion', '营销推广', 'evidence', '充值不直接作费用，按推广消耗计费并核对充值用途'),
    ('platform_deposit', '平台保证金', 'balance', '保证金本金属于资产往来，不计营业费用'),
    ('deposit', '往来款/押金', 'balance', '本金不计营业费用，扣罚另按凭据列费用'),
    ('personal', '个人往来', 'balance', '沿用已确认个人往来分类，不计营业费用'),
    ('credit_repayment', '信用卡还款', 'balance', '账户余额偿还信用卡本金；保留资金流出，原消费费用不重复扣'),
    ('opening', '期初', 'evidence', '核对期初来源，不重复增加当期收支'),
    ('platform_fee', '平台费用', 'evidence', '核对逐单实际扣费与预留；消费券往来和费用分开'),
    ('customer_payment', '客户付款', 'evidence', '核对原订单收款；支出须核实退款或券款性质'),
    ('refund', '退款', 'evidence', '关联原订单退款和原费用，不再独立扣同一费用'),
    ('refund_in', '收到退款', 'evidence', '冲回原付款或费用；反向支出需核实'),
    ('refund_out', '付出退款', 'evidence', '关联原订单退款；不能仅凭分类当作已核销'),
    ('refill_compensation', '历史补单支出', 'evidence', '核对原历史明细和付款，不重复列支，不执行交易'),
    ('historical_commission', '历史佣金', 'evidence', '原明细逐项计费；精确付款只核销，不重复扣除'),
    ('', '未分类', 'evidence', '必须列入待核明细，不默认为零、不静默跳过'),
)
RULES = {code: {'id': code or 'unclassified', 'code': code, 'name': category,
    'category': category, 'route': route, 'treatment': treatment, 'version': VERSION}
    for code, category, route, treatment in _RULES}


def rule_for(code):
    code = str(code or '')
    return deepcopy(RULES.get(code, {'id': code, 'code': code, 'name': '未登记分类：' + code,
        'category': '未登记分类', 'route': 'evidence', 'treatment': '规则未登记，逐笔待核，禁止自动跳过',
        'version': VERSION, 'unsupported': True}))


_PARTS_KEYWORDS = (
    '防火板', '美耐板', '鎏金板', '洞洞板', '铝槽', '3M胶', '五金灯带', '灯带采购',
    '玻璃合页', '柜玻璃', '合页', '静音棉', '木蜡油', '把手螺丝', '挂杆配件',
    '脚垫', '地脚', '隔板预埋', '插排', '升降桌', '蜜蜡色样块', '蜜蜡样块',
)
_WOOD_KEYWORDS = ('榉木采购', '木皮', '软包', '铺板', '雕刻费', '贴皮封边')
_LOGISTICS_KEYWORDS = ('直达物流', '返货', '快递运费', '顺丰速运', '中通快递')
_MARKETING_KEYWORDS = ('dsr提分', '问大家', '红薯流水')


def voucher_budget_label(remark):
    """Use the statement description for display only, never imply a payout."""
    kinds = {'卖家延迟发货赔付红包': '延期赔付预算待核', '淘宝缺货赔付红包': '缺货赔付预算待核'}
    matches = [label for word, label in kinds.items() if word in remark]
    return matches[0] if len(matches) == 1 else '商家红包预算待核'


def freight_purpose(remark, counterparty=''):
    """Identify transport evidence only. Never settle a receipt by keyword."""
    text = str(remark or '').split('[手机原件', 1)[0]
    if '退货宝' in text or '运费险' in text or '消费者体验提升计划' in text:
        return None
    channel = str(counterparty or '').strip()
    if '充值' in text and (channel.startswith('速联物流') or re.search(
            r'退货平台充值|物流(?:平台)?充值|运费充值|用户充值了.{0,30}退货运费', text, re.S)):
        return 'freight_topup'
    if (re.search(r'退货(?:的)?(?:运费|快递费|物流费)|(?:运费|快递|物流费)补差(?:价)?', text)
            or ('退货' in text and re.search(r'运单费用|寄件费|顺丰|韵达|德邦|圆通|中通|京东物流', text))):
        return 'freight_review'
    return None


def infer_remarked_flow_rule(row: dict) -> dict | None:
    """Classify pending_review/other flows that carry explicit fulfillment/recharge/marketing remarks.

    Bare payment labels ('收钱码收款', '转账', '亲情卡', '代付') without concrete purpose
    return None so they remain in unremarked 待核杂费 until staff clarify them.
    """
    cp = str(row.get('counterparty') or '').strip()
    rmk = str(row.get('remark') or '').strip()
    if not cp and not rmk:
        return None

    transport = freight_purpose(rmk, cp)
    if transport:
        return rule_for(transport)

    # 1. Platform coupon/ad top-up funding (covered by 2% coupon fee / promotion_flows consumption)
    if '阿里妈妈' in cp and ('充值' in rmk or '加油包' in rmk):
        return {'id': 'promotion_topup', 'code': 'promotion', 'name': '营销推广',
                'category': '营销推广', 'route': 'overlap',
                'treatment': '推广/消费券充值本金归待核销明细，按实际消耗与扣费计入损益，不重复扣减',
                'version': VERSION}

    # 1b. Historical refill commission batch payment already itemized in refill_records
    if '晶晶' in cp and re.search(r'\b\d{1,2}\.\d{1,2}-Y\b', rmk):
        return {'id': 'historical_commission_batch', 'code': 'historical_commission', 'name': '历史佣金',
                'category': '历史佣金', 'route': 'overlap',
                'treatment': '历史佣金已按补单明细逐笔计费，批量转账归待核销明细不重复扣减',
                'version': VERSION}

    # 2. Explicit marketing seeding / review Q&A
    if any(k in rmk.lower() if k.isascii() else k in rmk for k in _MARKETING_KEYWORDS):
        return {'id': 'marketing_remark', 'code': 'marketing_remark', 'name': '营销推广',
                'category': '营销推广', 'route': 'period', 'treatment': '备注明确营销种草支出，计入当月营销推广',
                'version': VERSION}

    # 3. Packing master settlements & packing materials (covered by order est_packing)
    if any(k in rmk for k in ('打包', '包材', '包才')):
        return rule_for('packing')

    # 4. Woodworking / raw lumber / upholstery factory payments (covered by order wood cost)
    if cp in {'金贵(陈金贵)', '杭州合友家私有限公司', '豪盛家具'} or any(k in rmk for k in _WOOD_KEYWORDS):
        return rule_for('factory_payment')

    # 5. Installation service orders (covered by order est_install / wanshifu)
    if '万师傅' in rmk or '安装' in rmk or re.search(r'\bP202\d{20,}\b', rmk):
        return rule_for('install')

    # 6. Logistics / carrier settlements (covered by order est_logistics)
    if cp.startswith(('小平(', '谢旭波', '李兆金', '速联物流')) or any(k in rmk for k in _LOGISTICS_KEYWORDS):
        return rule_for('logistics')

    # 7. Explicit aftersales repair / replacement / compensation (no order estimate covers repair)
    if any(k in rmk for k in ('维修', '换新', '补漆笔')) or re.search(r'\d{15,25}.*退', rmk):
        return {'id': 'aftersales_remark', 'code': 'aftersales_remark', 'name': '售后',
                'category': '售后', 'route': 'period', 'treatment': '备注明确售后维修/换新/退赔，计入当月售后费用',
                'version': VERSION}

    # 8. Parts & accessories procurement (covered by order est_parts)
    if any(k in rmk for k in _PARTS_KEYWORDS) or ('岩板' in rmk and not any(w in rmk for w in ('维修', '换新', '退'))):
        return rule_for('parts')

    return None


def slab_payment_key(flow, event):
    from app.services.unified_finance_cost_policy import digest
    return digest([flow.get(k) for k in ("id", "account", "transaction_no", "transaction_type",
                   "counterparty", "remark", "reconciliation_type")] + [event["date"], event["amount_cents"]])


def delivery_payment_key(flow, event, link):
    from app.services.unified_finance_cost_policy import digest
    return digest(["delivery_proposal_v1", slab_payment_key(flow, event), flow.get("transaction_time"),
                   [link.get(k) for k in ("id", "version", "alipay_flow_id", "order_id",
                                         "category", "accounting_target", "match_method", "decision_note")]])


def delivery_review_ids(tables, cash, master):
    """Route only a reviewed proposed service. Never decide the order or the expense."""
    keys = set((master or {}).get("delivery_payment_keys", ()))
    if not keys:
        return set()
    links, tx = defaultdict(list), defaultdict(list)
    for link in tables.get("after_sales_payment_links", []):
        links[link.get("alipay_flow_id")].append(link)
    for flow in tables.get("alipay_flows", []):
        tx[str(flow.get("transaction_no") or "").split("_")[0]].append(flow)
    occupied = {r.get("alipay_flow_no") for table in (
        "part_purchases", "daily_operations", "orders", "after_sales", "factory_settlement_payments",
        "factory_reconciliations", "delivery_notes", "outsourcing_expenses", "promotion_flows", "refill_records")
        for r in tables.get(table, [])}
    booked = {r.get("flow_id") for r in tables.get("supplier_bill_payments", [])}
    booked.update(r.get("alipay_flow_id") for r in tables.get("packing_payment_allocations", []))
    reviewed = set()
    for number, rows in tx.items():
        if not number or len(rows) != 1 or number in occupied:
            continue
        flow = rows[0]
        fid = flow.get("id")
        if (fid in booked or number != flow.get("transaction_no") or len(links[fid]) != 1
                or flow.get("reconciliation_type") != "boguan_payment" or flow.get("reconciliation_status") != "open"
                or flow.get("platform_order_no") or flow.get("related_order_no")):
            continue
        link = links[fid][0]
        event = cash.get(f"alipay:{fid}")
        if (not event or event.get("kind") != "unclassified" or event.get("transfer_id")
                or event.get("account_id") != "account:" + str(flow.get("account"))
                or event.get("transaction_no") != number or event.get("source_id") != f"alipay_flows:{fid}"
                or event.get("source_category") != "boguan_payment" or event["amount_cents"] >= 0
                or link.get("status") != "proposed" or any(link.get(k) is not None for k in
                    ("decided_at", "decided_by", "after_sales_id", "wanshifu_order_id"))
                or (link.get("category"), link.get("accounting_target")) not in
                    {("onsite_service", "order_install"), ("return_service", "aftersales")}
                or delivery_payment_key(flow, event, link) not in keys):
            continue
        try:
            if money_cents(link.get("allocated_amount")) == -event["amount_cents"]:
                reviewed.add(event["id"])
        except (ArithmeticError, ValueError, TypeError):
            continue
    return reviewed


def slab_payment_routes(tables, cash, master):
    """A supplier is a routing hint, never evidence that an order cost has been paid."""
    from app.services.unified_finance_pricing import iso_day
    configured = set((master or {}).get("slab_payees", ()))
    receipts = set((master or {}).get("slab_payment_keys", ()))
    by_tx, papers = defaultdict(list), defaultdict(list)
    for flow in tables.get("alipay_flows", []):
        if flow.get("transaction_no"):
            by_tx[flow["transaction_no"]].append(flow)
    for line in tables.get("part_purchases", []):
        if line.get("alipay_flow_no"):
            papers[line["alipay_flow_no"]].append(line)
    verified = set()
    for tx, lines in papers.items():
        if len(by_tx.get(tx, ())) != 1 or not any(
                x.get("purchase_type") == "岩板纸单逐单已付" and x.get("related_order_no") for x in lines):
            continue
        flow, = by_tx[tx]
        party = flow.get("counterparty")
        event = cash.get("alipay:" + str(flow.get("id")))
        if (not party or not flow.get("account") or not event or event["amount_cents"] >= 0
                or event.get("kind") != "unclassified" or flow.get("reconciliation_type") not in ("parts", "boguan_payment")
                or len({x.get("id") for x in lines}) != len(lines)):
            continue
        try:
            if any(x.get("supplier") != party or x.get("payment_status") != "paid"
                   or x.get("purchase_type") not in ("岩板纸单逐单已付", "岩板纸单待分配")
                   or not x.get("id") or iso_day(x.get("payment_date")) != event["date"]
                   or (money_cents(x.get("amount")) or 0) <= 0 for x in lines):
                continue
            if sum(money_cents(x["amount"]) for x in lines) == -event["amount_cents"]:
                verified.add((flow["account"], party))
        except (ArithmeticError, ValueError, TypeError):
            continue
    routes = {}
    for tx, group in by_tx.items():
        for flow in group:
            if flow.get("reconciliation_type") not in ("pending_review", "other"):
                continue
            party = flow.get("counterparty")
            proved = (flow.get("account"), party) in verified
            event = cash.get("alipay:" + str(flow.get("id")))
            if not event or event["amount_cents"] >= 0 or event.get("kind") != "unclassified":
                continue
            referenced = slab_payment_key(flow, event) in receipts
            conflict = len(group) > 1 and party in configured and any(
                line.get('supplier') == party and line.get('payment_status') == 'paid'
                for line in papers.get(tx, ()))
            if not proved and not referenced and not conflict:
                continue
            # Without both checks, do not turn the old unallocated payment into
            # a new miscellaneous expense or guess an order from the payee.
            rule = rule_for("parts")
            if not (proved and referenced and party in configured and len(group) == 1):
                rule["category"] = "供应商付款待核"
            routes[event["id"]] = rule
    return routes


def infer_daily_operation_overlap(row: dict) -> str | None:
    """Detect fulfillment items recorded in daily_operations under generic '服务费'/'其它'."""
    text = ' '.join(str(row.get(k) or '') for k in ('category', 'expense_type', 'item', 'item_name', 'remark'))
    if '万师傅' in text or '安装' in text or re.search(r'\bP202\d{20,}\b', text):
        return '安装'
    if any(k in text for k in ('顺丰速运', '中通快递', '快递运费', '散单运费', '物流')):
        return '物流'
    return None


def rule_rows(cash_events):
    rules = {k: deepcopy(v) for k, v in RULES.items()}
    for event in cash_events:
        code = str(event.get('source_category') or '')
        rule = rules.setdefault(code, rule_for(code))
        rule['record_count'] = rule.get('record_count', 0) + 1
    return list(rules.values())


def settlement_cash_links(snapshot, result):
    """Recognize the existing importer's exact mirrored ledger identity.

    No date/amount nearest matching: both the original business-key hash and
    every signed amount/order/time must agree with a consumed settlement row.
    """
    used = {}
    verified_receipts = {r['id']: r for r in result.get('datasets', {}).get('receivables', [])
        if type(r.get('received_cents')) is int}
    for receipt in snapshot.get('normalized', {}).get('receivables', []):
        if receipt['id'] in verified_receipts:
            for ref in receipt.get('evidence', {}).get('source_ids', []):
                used[ref] = receipt['order_id']
    links = exact_settlement_mirrors(snapshot.get('tables', {}), used)
    # Some original customer refunds are consumed directly because the legacy
    # statement importer never created a mirrored OrderSettlement row. Their
    # exact source reference is already part of the computed net receipt; do
    # not ask staff to classify or deduct that same refund again.
    tables = snapshot.get('tables', {})
    normalized = snapshot.get('normalized', {})
    flows, events, owners = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in tables.get('alipay_flows', []):
        flows['alipay_flows:' + str(row.get('id'))].append(row)
    for event in normalized.get('cash_events', []):
        events[event.get('source_id')].append(event)
    for receipt in normalized.get('receivables', []):
        actual = verified_receipts.get(receipt['id'])
        if (not actual or actual['received_cents'] != receipt.get('received_cents')
                or actual.get('order_id') != receipt['order_id']
                or actual.get('evidence') != receipt.get('evidence')):
            continue
        for ref in set(receipt.get('evidence', {}).get('source_ids', [])):
            owners[ref].append(receipt['order_id'])
    for ref, order_ids in owners.items():
        if len(order_ids) != 1 or len(flows[ref]) != 1 or len(events[ref]) != 1:
            continue
        row, event = flows[ref][0], events[ref][0]
        try:
            amount = money_cents(row.get('amount'))
        except (ValueError, TypeError):
            continue
        if (row.get('account') != '企业号' or row.get('reconciliation_type') != 'refund'
                or str(row.get('platform_order_no') or '') != order_ids[0]
                or type(amount) is not int or amount >= 0
                or event.get('id') != f"alipay:{row['id']}"
                or event.get('account_id') != 'account:企业号'
                or event.get('source_category') != 'refund'
                or event.get('kind') == 'internal_transfer'
                or event.get('amount_cents') != amount):
            continue
        links[event['id']] = {'source_id': ref, 'amount_cents': -amount,
                             'order_id': order_ids[0]}
    return links


def exact_settlement_mirrors(tables, consumed_sources):
    """Match the original import identity, signed amount, order and timestamp.

    The caller must identify the settlement rows actually consumed by its
    calculation. A coincidentally equal amount is never a mirror identity.
    """
    statements = defaultdict(list)
    for row in tables.get('order_settlements', []):
        statements[row.get('pay_no')].append(row)
    links = {}
    for flow in tables.get('alipay_flows', []):
        if not flow.get('transaction_no'):
            continue
        key = f"{flow.get('account')}:{flow.get('transaction_no')}:{flow.get('transaction_type')}:{flow.get('amount')}:{flow.get('balance')}"
        matched = statements['ali:' + md5(key.encode('utf-8')).hexdigest()]  # existing import identity, not security
        if len(matched) != 1:
            continue
        row = matched[0]; ref = f"order_settlements:{row.get('id')}"
        try:
            amount = money_cents(flow.get('amount'))
            if (amount is None or amount >= 0 or money_cents(row.get('expense')) != -amount
                    or money_cents(row.get('income')) != 0 or consumed_sources.get(ref) != row.get('order_no')
                    or flow.get('related_order_no') != 'T200P' + str(row.get('order_no'))
                    or str(flow.get('transaction_time')) != str(row.get('settle_time'))):
                continue
        except (ValueError, TypeError):
            continue
        links[f"alipay:{flow['id']}"] = {'source_id': ref, 'amount_cents': -amount, 'order_id': row['order_no']}
    return links


def outflow_audit(normalized, result, *, settlement_links=None, unposted=()):
    """Partition every outgoing cent; pending is visible, never reported settled.

    Repeated evidence for one allocation isn't another use. Distinct competing
    allocations are retained and fail coverage, rather than being clipped away.
    """
    components = {r['id']: r for r in result['datasets'].get('components', [])}
    source_components = {r['id']: r for r in normalized.get('components', [])}
    payments = {r['id']: r for r in normalized.get('payments', [])}
    full_returns = {r['id']: r['paid_cents'] for r in result['datasets'].get('payments', [])
                    if type(r.get('paid_cents')) is int and r['paid_cents'] == r.get('refunded_cents')}
    verified_payments = {r['id'] for r in result['datasets'].get('payments', [])
        if type(r.get('refunded_cents')) is int and r['refunded_cents'] > 0}
    refund_uses = {ref:payment.get('cash_event_id') for key,payment in payments.items()
        if key in verified_payments for ref in payment.get('refund_cash_event_ids', [])}
    legacy_refunds = {ref for key,payment in payments.items() if key in verified_payments
        and (payment.get('full_refund',{}).get('legacy_purchase_refund') or payment.get('statement_refund'))
        for ref in payment.get('refund_cash_event_ids', [])}
    allocations, clearings, candidates = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in normalized.get('allocations', []):
        payment = payments.get(row.get('payment_id'), {})
        allocations[payment.get('cash_event_id')].append(row)
    for row in normalized.get('period_expense_candidates', []):
        event_id = row.get('cash_event_id')
        if row.get('deduplication_confirmed') and event_id:
            clearings[event_id].append(row)
        elif event_id:
            candidates[event_id].append(row)
    verified_budgets = {b['id'] for b in result['datasets'].get('budgets', []) if type(b.get('funded_cents')) is int}
    budgets = {key for b in normalized.get('budgets', []) if b['id'] in verified_budgets
        for key in b.get('fund_cash_event_ids', [])}
    unverified_budgets = {g['id'].removeprefix('voucher_use_unverified:')
        for g in normalized.get('gaps', []) if g.get('code') == 'voucher_use_unverified'}
    from app.services.unified_finance_parameters import bill_rules
    words = bill_rules(normalized.get("master_controls"))
    rows, totals = [], {}
    # Same reference on two accounts is a lead only. Never relabel a
    # refund or a supplier payment without confirmation of account ownership.
    opposite=defaultdict(list)
    for movement in normalized.get('cash_events',[]):
        number=movement.get('transaction_no')
        if number and not movement.get('transfer_id'):
            opposite[number,movement.get('date'),movement['amount_cents']].append(movement)
    events = {e["id"]:e for e in normalized.get("cash_events", [])}
    for event in normalized.get('cash_events', []):
        if event["id"] in unposted:
            rows.append({**deepcopy(event), "category":"未发生收支", "direction":"不计收支",
                "amount_cents":0, "outflow_cents":0, "allocated_cents":0, "pending_cents":0,
                "excess_cents":0, "cleared_cents":0, "needs_review":False,
                "rule_version":VERSION, "issues":[], "evidence_ids":[event["id"]],
                "treatment":"账单原件未发生收支，保留原流水，不作已付或待核支出"})
            continue
        paired = event.get("kind")=="internal_transfer" and event.get("transfer_id")
        if event.get("kind")=="internal_transfer" and not paired and event["amount_cents"] >= 0:
            rows.append({**deepcopy(event), "category":"内部往来待配对",
                "direction":"收入" if event["amount_cents"] >= 0 else "支出",
                "rule_version":VERSION,"treatment":"本金保留在流水，不计营业收支；尚无唯一对端",
                "needs_review":True,"evidence_ids":[],"issues":[]})
            continue
        if event["amount_cents"] > 0 and (event.get("direction_basis") or {}).get("opening_cents") is not None and not paired:
            rows.append({**deepcopy(event), "category":"入账性质待核", "direction":"收入",
                "rule_version":VERSION, "treatment":"原账余额增加，未确认是否内部转账或退款，暂不计销售",
                "needs_review":True, "evidence_ids":[event["id"]], "issues":[]})
            continue
        if event.get("balance_pair_debit"):
            rows.append({**deepcopy(event), "category":"同笔收支", "direction":"收入",
                "rule_version":VERSION, "treatment":"同账户入账，核对同笔支出，不计销售",
                "evidence_ids":[event["balance_pair_debit"]]})
            continue
        if event['amount_cents'] >= 0:
            rule = rule_for('refund_in' if event['id'] in legacy_refunds else event.get('source_category'))
            rebate = (not paired and (event.get('account_id') == 'account:企业号' or rule['category'] == '平台费用') and event['amount_cents'] > 0
                      and any(term in str(event.get('name') or '') for term in words['清算·平台返款']))
            rows.append({**deepcopy(event), 'name': event.get('name') or event['id'], 'category': '平台消费券返款' if rebate else '内部划账' if paired else rule['category'],
                'direction': '收入', 'rule_version': VERSION,
                'treatment': ('按平台业务日归集，未逐单核销，不作销售收入' if rebate else '内部划账本金，不计收入' if paired else '已关联原付款退款核销；冲回原支出，不另记营业收入'
                    if event['id'] in refund_uses else '收入流水原件；收入确认见原订单，分类不代表已核销')})
            continue
        identity = event['id']; amount = -event['amount_cents']
        rule = rule_for(event.get('source_category'))
        allocated = cleared = reserved = noncost = settled = budget = 0
        evidence = []; problems = []
        reserve_categories = set()
        seen = set()
        for allocation in allocations[identity]:
            component = components.get(allocation.get('component_id'))
            value = allocation.get('amount_cents')
            if (not component or type(value) is not int or value <= 0 or allocation['id'] in seen
                    or component.get('paid_cents') is None or value > component['paid_cents']):
                problems.append('付款分配无效或重复'); continue
            seen.add(allocation['id'])
            evidence.append(allocation['component_id'])
            # A management reserve is accounted, but its attribution isn't settled.
            source_component = source_components.get(component['id'], {})
            if source_component.get('source_basis', {}).get('management_reserve'):
                reserved += value
                reserve_categories.add(source_component.get('category'))
            else:
                allocated += value
        for clearing in clearings[identity]:
            value = clearing.get('amount_cents')
            if type(value) is int and value > 0:
                cleared += value; evidence.append(clearing['id'])
            else:
                problems.append('核销金额无效')
        if identity in budgets:
            budget = amount; evidence.append('budget:' + identity)
        if identity in (settlement_links or {}):
            link = settlement_links[identity]
            settled = link['amount_cents']; evidence.append(link['source_id'])
        if event.get('other_store_shares'):
            from app.services.unified_finance_historical_expenses import other_store_cents
            try:
                noncost = other_store_cents(event)
                evidence.extend(s['source_id'] for s in event['other_store_shares'])
                problems.append('其他店往来已分出，回款另核')
            except ValueError as exc:
                problems.append(str(exc))
        accounted = allocated + cleared + reserved + settled + budget
        pair = event.get("balance_pair")
        if pair:
            rid = pair["receipt_id"]
            receipt = events.get(rid, {})
            if (accounted or problems or paired or candidates[identity] or rid in refund_uses
                    or rid in unposted or rid in (settlement_links or {})
                    or receipt.get("balance_pair_debit") != identity or receipt.get("amount_cents") != amount
                    or receipt.get("account_id") != event["account_id"] or receipt.get("date") != event["date"]):
                raise ValueError("同笔收支有其他占用或原流水已变")
            noncost = amount
            evidence.append(rid)
        principal = event.get('principal_receipts')
        if principal:
            returned = sum(r['amount_cents'] for r in principal if type(r['amount_cents']) is int)
            partial = event.get('partial_principal') is True
            if (accounted or noncost or problems or candidates[identity] or paired
                    or event.get('source_category') != 'refill_compensation'
                    or len({r['source_id'] for r in principal}) != len(principal)
                    or any(type(r['amount_cents']) is not int or r['amount_cents'] <= 0 for r in principal)
                    or not (0 < returned < amount if partial else returned == amount)):
                problems.append('历史本金与已用款项或原收款不一致')
            else:
                noncost = returned
                evidence.extend(r['source_id'] for r in principal)
        if not accounted and not problems and (event.get('kind') == 'internal_transfer' or rule['route'] == 'balance'):
            noncost = amount
        deposit = event.get('promotion_deposit')
        if deposit:
            if (not accounted and not problems and not candidates[identity] and not noncost
                    and event.get('source_category') == 'promotion' and deposit['amount_cents'] == amount):
                noncost = amount
                evidence.extend([deposit['source_id'], f"imported_files:{deposit['archive_id']}"])
            else:
                problems.append('推广充值与其他用途冲突')
        pending = max(0, amount - accounted - noncost)
        excess = max(0, accounted + noncost - amount)
        if excess:
            problems.append('同笔支出被重复覆盖或超额分配')
        if event.get("manual_salary_reference"):
            problems.append("仅手工确认工资已付，跨月关联的流水身份待核")
        if rule.get('unsupported'):
            problems.append('分类规则未登记')
        if pending:
            problems.append('客户付款标签下的支出，核对原交易或退款' if event.get('source_category')=='customer_payment'
                            else '尚缺费用或核销对应')
        allocation_pending = any(c.get('order_allocation_confirmed') is False for c in clearings[identity])
        needs_review = bool(problems or reserved or candidates[identity] or allocation_pending or identity in unverified_budgets
            or (event.get('kind') == 'internal_transfer' and not event.get('transfer_id')))
        parts = []
        shown = '内部划账' if paired else rule['category']
        if pair:
            shown = "同笔收支"
            if pair.get("unused_auto_copy"):
                parts.append(f"自动售后#{pair['unused_auto_copy']}无销售单，不另扣赔付")
            parts.append("原表第%d、%d行同笔进出，仅核对现金净额，不抵订单费用" % tuple(pair["rows"]))
        if principal and noncost and pending and partial:
            shown = '历史本金部分收回'
            parts.append('已按逐单实收核销，余款待核，不计收入或成本')
        if principal and noncost and not problems:
            shown = '历史本金已收回'
            parts.append('逐单收款与本金付款一致，佣金单独核销')
        if shown == '客户付款' and not needs_review and cleared == amount and len(clearings[identity]) == 1:
            item = clearings[identity][0]
            payment_id = 'payment:' + identity
            if (item.get('id') == 'full-refund:' + identity and item.get('category') == '原支出已全额退回'
                    and full_returns.get(payment_id) == amount
                    and payments.get(payment_id, {}).get('cash_event_id') == identity
                    and payments[payment_id].get('refund_cash_event_ids')
                    and all(ref in events and refund_uses.get(ref) == identity
                            for ref in payments[payment_id]['refund_cash_event_ids'])):
                shown = item['category']
        if any(c.get('id','').startswith('wallet-refund:') for c in clearings[identity]):
            shown = '原路退款' if not pending else '部分退款待核'
            parts.append('退款已对冲原付款，未退部分继续核对' if pending else '原付款已全部退回')
        if deposit and noncost and not problems:
            parts.append('万相台充值已到账，按实际消耗计费')
        # Mirror the existing clearing row only when it represents this entire
        # outflow. Never treat its category as evidence that it was settled.
        if (pending == amount and not paired and not excess and len(candidates[identity]) == 1
                and event.get('kind') == 'unclassified' and not rule.get('unsupported')
                and not event.get('manual_salary_reference') and len(problems) == 1):
            candidate = candidates[identity][0]
            source = candidate.get('source_id')
            if (candidate.get('deduplication_confirmed') is False
                    and candidate.get('treatment') == 'existing_cost_reserve_pending_allocation'
                    and type(candidate.get('amount_cents')) is int and candidate['amount_cents'] == amount
                    and isinstance(source, str) and source and (source == event.get('source_id')
                        or (source == candidate.get('id') and source.startswith('daily_operations:')))
                    and isinstance(candidate.get('category'), str) and candidate['category'].strip()):
                from app.services.unified_finance_calculation_center import category
                target = category(candidate['category'])
                if target != shown:
                    parts.append(f"原标签{shown}，按待核销明细显示{target}，仍待核销")
                    shown = target
                    if event.get('source_category') == 'customer_payment':
                        problems[-1] = '支出用途按待核销明细展示，尚缺费用或核销对应'
        if event.get('manual_salary_reference') and shown == '客户付款':
            shown = '工资流水待核'
        elif pending and shown == '客户付款':
            shown = '支出性质待核'
            parts.append('原标签客户付款，实际为支出，核对原交易')
        if not paired and shown == '待核杂费' and any(term in str(event.get('name')) for term in words['清算·推广充值']) and '充值' in str(event.get('name')):
            shown = '营销推广'
            parts.append('充值本金，核对预算余额及实际消耗，不能重复计费')
        if event.get("kind")=="internal_transfer" and not paired:
            shown = "内部往来待配对"
            parts.append("缺唯一对端，保留本金，不作费用")
        external = bool(event.get('other_store_shares'))
        if external:
            shown = '历史佣金及其他店往来' if allocated else '其他店往来'
        reserve_label = '保留待核预留'
        if (not paired and reserved == amount and not excess and len(reserve_categories)==1
                and (shown == '待核杂费' or event.get('source_category') == 'customer_payment')):
            target = next(iter(reserve_categories))
            if target and target != '待核杂费':
                shown = target
                reserve_label = '已归入' + target + '，凭证待核'
            elif target and event.get('source_category')=='customer_payment':
                shown = target
        for label, value in [('已关联费用', allocated), ('核销已有费用/退款', cleared),
                             (reserve_label, reserved), ('已关联订单结算', settled), ('已关联预算本金', budget),
                             ('同笔对冲' if pair else '其他店往来，回款另核' if external else '非费用本金', noncost), ('尚待核对', pending), ('重复覆盖', excess)]:
            if value: parts.append(f'{label} {value / 100:.2f}元')
        if event.get("manual_salary_reference"):
            parts.append("工资手工平账，关联流水待核；不得重复扣款")
        offset = event.get('material_offset')
        if offset and allocation_pending and cleared == amount and not problems:
            shown = '榉木采购抵工厂货款'
            parts.append(f"采购#{offset['purchase_id']}已抵{offset['month']}货款，逐单分摊待核")
        elif event.get("freight_split") and allocation_pending and cleared == amount and not problems:
            parts.append("跨月运费已抵账单，逐单分配待核")
        elif event.get("factory_installment") and allocation_pending and cleared == amount and not problems:
            parts.append(event["factory_installment"]["expense_month"] + "工厂账单已抵本笔，逐单分配待核")
        elif allocation_pending:
            parts.append('付款性质已确认，逐单核销待完成')
        if identity in unverified_budgets:
            parts.append('预算发放及退回明细待核')
        if pending == amount and not paired and event.get('possible_transfer') and not event.get('source_category'):
            parts.append('疑似转给主力号。收款信息已打码，需核对主力号同一流水号收款，尚未划平')
        if pending and not paired and event.get('transaction_no'):
            matches=[r for r in opposite[event['transaction_no'],event.get('date'),amount]
                     if r.get('account_id')!=event.get('account_id')]
            if matches:
                parts.append('另有同号同日等额转入 '+ '、'.join(str(m['id']) for m in matches)
                             +'，核实是否内部划账或退款，不追加成本')
        if event.get('direction_basis'):
            proof = event['direction_basis']
            label = ('余额提现，银行卡到账另核' if proof.get('basis') == 'balance_withdrawal'
                     else '信用卡还款不重复扣费用')
            parts.append(f"原导入{proof['original_amount_cents']/100:.2f}元，按手机原账单核为{event['amount_cents']/100:.2f}元；{label}")
            evidence.append('phone-statement:' + proof['document_sha256'])
        row = {**deepcopy(event), 'id': identity, 'name': event.get('name') or identity, 'category': shown,
            'direction': '支出',
            'amount_cents': event['amount_cents'], 'outflow_cents': amount,
            'rule_version': VERSION, 'allocated_cents': allocated,
            'cleared_cents': cleared, 'reserved_cents': reserved, 'noncost_cents': noncost,
            'settled_cents': settled,
            'budget_cents': budget,
            'pending_cents': pending, 'excess_cents': excess, 'needs_review': needs_review,
            'treatment': '；'.join(parts), 'evidence_ids': evidence, 'issues': problems,
            'classification_is_settlement': False}
        rows.append(row)
        key = (event['account_id'], event['date'][:7])
        total = totals.setdefault(key, {'id': 'outflow-coverage:' + ':'.join(key), 'account': key[0],
            'month': key[1], 'count': 0, 'amount_cents': 0, 'allocated_cents': 0, 'cleared_cents': 0,
            'reserved_cents': 0, 'settled_cents': 0, 'budget_cents': 0, 'noncost_cents': 0, 'pending_cents': 0, 'excess_cents': 0, 'issue_count': 0})
        total['count'] += 1
        total['amount_cents'] += amount
        for field in ('allocated_cents', 'cleared_cents', 'reserved_cents', 'settled_cents', 'budget_cents', 'noncost_cents', 'pending_cents', 'excess_cents'):
            total[field] += row[field]
        total['issue_count'] += bool(problems)
    checks = []
    for total in totals.values():
        total['passed'] = total['issue_count'] == 0
        total['message'] = ('支出覆盖检查通过' if total['passed'] else '支出存在未对应或重复覆盖')
        total['treatment'] = total['message'] + f"；共{total['count']}笔，待对应{total['pending_cents']/100:.2f}元，重复{total['excess_cents']/100:.2f}元"
        total['coverage_equation_balanced'] = total['amount_cents'] == sum(total[k] for k in
            ('allocated_cents', 'cleared_cents', 'reserved_cents', 'settled_cents', 'budget_cents', 'noncost_cents', 'pending_cents')) - total['excess_cents']
        checks.append(total)
    return rows, checks

def receipt_identity(platform, related):
    """Only complete identities can support payment evidence. Never join on a suffix."""
    direct = str(platform or "").strip()
    raw = re.sub(r"\s+", "", str(related or ""))
    match = re.fullmatch(r"(?:T200P|TT|P|LC|HJCAEB)?([0-9]{12,30})", raw)
    if direct and match and (raw.startswith("T200P") or raw.isdigit()) and direct != match[1]:
        return None
    return direct or (match[1] if match else raw)


def receipt_allowed(amount, category, transaction_type, remark):
    if amount is None or amount <= 0 or category not in (None, "", "customer_payment"):
        return False
    text = f"{transaction_type or ''} {remark or ''}"
    if any(word in text for word in ("退款", "退回", "提现", "账户存取", "余利宝", "内部转账",
                                     "信用卡还款", "返还", "交易关闭", "基础软件服务费", "保证金扣款")):
        return False
    return category == "customer_payment" or "转账" not in text


def customer_settlement(entry_type, income, description=None, remark=None):
    """Positive vouchers, fee reversals and transfers never prove customer payment."""
    other_sale = entry_type == "其它" and str(description or "").strip() == "货款收款"
    if (not other_sale and entry_type not in ("交易付款", "交易收款", "收入")) or not income or income <= 0:
        return False
    return receipt_allowed(income, None, entry_type, f"{description or ''} {remark or ''}") and not any(
        word in f"{description or ''} {remark or ''}" for word in
        ("店铺过户", "服务费", "支付手续费", "消费券代付", "交易分账"))
