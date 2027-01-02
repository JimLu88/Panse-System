"""One visible cost ledger, clearing queue and formula register.

Source adapters identify evidence; this module exposes the accounting contract.
Feishu sums original operands. Python separately sums verified engine spans.
Unallocated cash is never an invented extra expense or an invented settlement.
"""
from collections import defaultdict
from copy import deepcopy
import re
from app.services.unified_finance_feishu import field

VERSION = 'finance-tables-20261212-v5'
CATEGORY_ALIASES = {
    'wood': '木作', 'parts': '配件', 'packing': '打包', 'logistics': '物流',
    'install': '安装', 'installation': '安装', 'platform': '平台费用',
    'tax': '税费', 'aftersales': '售后', 'rent': '房租', 'salary': '人工费用',
    'unallocated_product_cost': '订单成本待拆分', 'transferred_product_cost': '成本归主单',
}
POLICY_ROWS = [
    {'id':'full_purchase_refund','name':'待核支出全额退款',
     'formula':'同笔净费用 = 原付款 - SUM(原交易已到账退款) = 0',
     'treatment':'仅原流水号、商户单号、账户、对方、时间、全额金额均对应的待核支出自动冲回；部分退款及已有订单费用不套用。原流水保留，跨月冲回原支出，不另记收入。'},
    {'id':'cost','name':'同单同项费用','formula':'应扣费用 = 原预估 - 已替换预估 + 实际费用',
     'treatment':'实账已结清覆盖范围才全部替换；未结清部分保留原预估，额外费用凭据独立登记。'},
    {'id':'clearing','name':'付款核销','formula':'待核销金额 = 原付款金额 - 已确认分配金额 - 账单核销 - 同笔原路退款',
     'treatment':'同笔付款只核销一次。原件与流水一一对应时，全退核零，部分退款只核未退金额，原订单预估保留。'},
    {'id':'profit','name':'月度及跨月利润','formula':'利润 = 原收入 - 退款 - SUM(订单费用) - SUM(期间费用)',
     'treatment':'各月固定成本均计入；跨月取逐月合计，由飞书区间表与逐月回传相互核对。'},
    {'id':'cash','name':'剩余流水','formula':'预计剩余现金 = 截止日可用现金 + 待收款 - 待付款 - 待退款',
     'treatment':'客户待收扣除已识别的消费券净代垫，平台返款另行清算。旧余额、保证金、理财及单边内转分列，本金不计利润。'},
    {'id':'budget','name':'预付红包预算','formula':'预算资产 = 充值 - 已使用 - 已退回',
     'treatment':'预算本金不冒称实际费用；未核用途的保守预留单列，使用或退回覆盖同一预算。'},
    {'id':'platform_fee_mirror','name':'平台费与自动售后去重',
     'formula':'已计平台费用的同一流水：自动售后副本应扣 = 原金额 - 已覆盖金额 = 0',
     'treatment':'原导入身份、订单、金额、时间及结算依据全部一致才去重；保留原始记录和去重依据，其他售后费用照常计入。'},
    {'id':'order_5mode_rules','name':'订单计价五模式与参数表',
     'formula':'生效模式按参数表(foundation_19)计算：常规五分项 / 小件固定套餐 / 净实收比例(80%|85%) / 纯实账直取 / 免商品本体或退货仅留实损',
     'treatment':'全部比例与固定套餐单价放在飞书参数表公开计算；实账替换同分项预估，人工指定模式在价格变动时自动要求重审。'},
    {'id':'dual_profit_reconciliation','name':'常规核算利润与最保守利润双列核对',
     'formula':'最保守利润 = 净收入 - 订单成本 - 期间费用(含未备注待核支出)；常规核算利润 = 最保守利润 + 未备注待核支出',
     'treatment':'已备注履约/充值款归待核销明细不重扣；真正未备注支出单列展示，员工补清一笔即同步收敛两列差额。'},
    {'id':'monthly_bill_proportional_allocation','name':'月结配件账单按下单月原预估比例拆分',
     'formula':'本单分摊实账 = 核算年份账单额 × (本单该子项原预估 / 覆盖下单月同子项总原预估)，最大余数法保分守恒',
     'treatment':'严格按下单月份(order_date)圈定订单；跨年账单自动剔除上年月份(如12-2月剔除上年12月、2025年账单0元计入2026年)，仅替换对应子项预估，保留同单其余配件预估。'},
    {'id':'beech_wood_freight_split','name':'榉木材料运费参数化比例分摊(默认三七开)',
     'formula':'我方承担 = ROUND(原运费 × 参数表[榉木运费我方比例百分数] / 100)；工厂抵扣 = 原运费 - 我方承担',
     'treatment':'比例公开存放在飞书参数表(foundation_19，默认30%我方/70%工厂货款抵扣)，我方部分计入当月成本，工厂承担部分留待核销货款，不重复计费。'},
    {'id':'return_disposal_ledger_v2','name':'独立退货实物处置台账(calculation_12)与参数化计损',
     'formula':'应计商品本体净损 = IF(现货重发, 0, IF(特价变现或报废抵厂, MAX(0, 原本体成本 - 回收抵扣额), ROUND(原本体成本 × 参数表[退货待处置计损百分数] / 100)))',
     'treatment':'已出厂账或备注开始制作的全额退款家具单集中进入《退货实物处置台账》，默认按参数表待处置比例(100%)保守计损；同事在【你的备注】选填现货重发/特价变现/报废抵厂即自动由表格公式冲抵，避免一件退货扣两次成本。'},
    {'id':'bed_slat_cutoff_dedup','name':'实木床包干木作含床铺板参数化截止日去重',
     'formula':'床铺板去重扣减 = IF(下单日整数 <= 参数表[床含铺板截止日整数] AND 实账木作 >= 参数表[床含铺板实账门槛分], 产品表床铺板单价, 0)',
     'treatment':'双11结束前(默认<=20261112)博冠2400元床账单已含床铺板(1770+630=2400 / 1750+650=2400)，表格公式自动从外采配件预估中扣回重复的床铺板；截止日之后的新单自动不扣减。'},
    {'id':'margin_refund_and_suborder_rules','name':'保证金退款归位与多子单部分退货/凑价份数去重',
     'formula':'有效退款 = 淘宝原表退款 + IF(参数表[保证金退款归位开关]=1, 保证金归位退款, 0)；去重扣减 = 已退子单预估 + 凑价放大虚增',
     'treatment':'核实企业支付宝流水的T200P保证金退款归位为订单有效退款，不再重复记售后直赔；多子单买A+B退A按参数容差精确剔除已退子单预估，定制凑总价份数(单价<参数阈值)按真实1台计履约预估。'},
]

def category(value):
    return CATEGORY_ALIASES.get(value, value or '未分类')

def _sum(values):
    values = list(values)
    return sum(values) if all(type(v) is int for v in values) else None

def attach(result, snapshot):
    """Derived audit tables, not new costs; original normalized facts unchanged."""
    norm = snapshot.get('normalized', {})
    norm = norm if isinstance(norm,dict) else {}
    events = {e['id']: e for e in result.get('formula_inputs',{}).get('cash_events', [])}
    pending = []
    candidates = norm.get('period_expense_candidates', [])
    if not isinstance(candidates, list):
        raise ValueError('pending_clearing_rows_invalid')
    seen = set()
    for candidate in candidates:
        if not isinstance(candidate, dict) or not isinstance(candidate.get('id'), str) or not candidate['id']:
            raise ValueError('pending_clearing_identity_invalid')
        if candidate['id'] in seen:
            raise ValueError('pending_clearing_identity_duplicate:' + candidate['id'])
        seen.add(candidate['id'])
        if type(candidate.get('deduplication_confirmed', False)) is not bool:
            raise ValueError('pending_clearing_confirmation_invalid:' + candidate['id'])
        if candidate.get('deduplication_confirmed'):
            continue
        event = events.get(candidate.get('cash_event_id'), {})
        amount = candidate.get('amount_cents')
        if amount is not None and (type(amount) is not int or amount < 0):
            raise ValueError('pending_clearing_amount_invalid:' + candidate['id'])
        if not isinstance(candidate.get('month'), str) or not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', candidate['month']):
            raise ValueError('pending_clearing_month_invalid:' + candidate['id'])
        pending.append({**deepcopy(candidate), 'category':category(candidate.get('category')),
            'name':event.get('name') or candidate['id'], 'date':event.get('date'),
            'transaction_no':event.get('transaction_no'), 'paid_evidence':bool(event),
            'pending_cents':amount, 'profit_added_cents':0, 'needs_review':True,
            'treatment':'原预估继续扣；本付款/账单不再加成本，核实后只替换同单同项',
            'rule_version':VERSION})
    for event in events.values():
        if not event.get('partial_principal'):
            continue
        remaining = -event['amount_cents'] - sum(r['amount_cents'] for r in event['principal_receipts'])
        identity = 'historical-clearing:' + event['id']
        if not 0 < remaining < -event['amount_cents'] or identity in seen:
            raise ValueError('历史本金部分核销余款不符')
        pending.append(dict(id=identity, month=event['date'][:7], category='历史本金',
            cash_event_id=event['id'], date=event['date'], name='历史本金部分收回',
            transaction_no=event['transaction_no'], paid_evidence=True, pending_cents=remaining,
            amount_cents=-event['amount_cents'], profit_added_cents=0, needs_review=True,
            treatment='只核对未收回部分，历史本金不计销售或费用', rule_version=VERSION))
    groups = defaultdict(list)
    pending_groups = defaultdict(list)
    for span in result['formula_rows']:
        groups[(span['month'], category(span['category']))].append(span)
    for row in pending:
        pending_groups[(row['month'], row['category'])].append(row)
    rows = []
    for month, name in sorted(set(groups) | set(pending_groups)):
        spans = groups[(month,name)]
        estimate = _sum(s['estimate_cents'] for s in spans)
        actual = _sum(s['actual_cents'] for s in spans)
        cost = _sum(s['cost_cents'] for s in spans)
        # A final actual can be known while its original estimate was unknown.
        replaced = None if estimate is None or actual is None or cost is None else estimate+actual-cost
        waiting = _sum(r['pending_cents'] for r in pending_groups[(month,name)])
        rows.append({'id':month+':'+name, 'month':month, 'category':name, 'name':name,
            'estimate_cents':estimate, 'actual_cents':actual, 'replaced_estimate_cents':replaced,
            'cost_cents':cost, 'pending_cents':waiting,
            'exposure_cents':None if cost is None or waiting is None else cost+waiting,
            'needs_review':waiting is None or bool(waiting) or cost is None,
            'formula':'应扣 = 原预估 - 已替换预估 + 实际；待核销金额单列，不重复扣利润',
            'treatment':'待核销栏按付款/账单月份展示，不等于费用所属月份；风险上限包含所有待核款项，不是实账利润。'})
    result['datasets']['pending_clearings'] = sorted(pending,key=lambda r:r['id'])
    result['datasets']['category_months'] = rows
    result['datasets']['calculation_policies'] = deepcopy(POLICY_ROWS)
    from app.services.unified_finance_cost_tables import attach as attach_cost_tables
    attach_cost_tables(result, snapshot)
    from app.services.unified_finance_return_disposal import attach as attach_return_disposals
    attach_return_disposals(result, snapshot)
    # Pending cannot silently be called a finished reconciliation even if all
    # arithmetic/formula checks match. It must remain in the lifecycle queue.

KNOWN_FLAGS = {'calculation_10': {
    '原预估分':'预估已知','实际费用分':'实际已知','替换预估分':'替换已知',
    '应扣费用分':'费用已知','待核销分':'待核已知','风险上限分':'风险已知',
}}
DISPLAY_COLUMNS = {'原预估':'原预估分','实际费用':'实际费用分','替换预估':'替换预估分',
    '应扣费用':'应扣费用分','待核销':'待核销分','风险上限':'风险上限分'}
FIELD_SCALES = {'calculation_19':{k:100 for k in ('起点余额','终点余额','余额变动','期间流水净额','余额核对差额')},
    'calculation_18':{'库存核算金额':100},'calculation_16':{'收支金额':100},
    'calculation_17':{name:100 for name in ('流入','流出','流水净增','内部划转净额','扣除划转后','账面利润','现金与利润差额')},
    'calculation_10':{name:100 for name in DISPLAY_COLUMNS},'foundation_25':{'待核金额':100}}
# Only these current-generation yuan formulas belong in human summary views.
SUMMARY_DISPLAY = {
    '净销售额': '收入分', '成本合计': '成本分', '净利润': '利润分',
    '已确认成本': '实账分', '预留成本': '保守预留分', '其中房租': '房租分',
    '订单成本': '订单成本分', '期间费用': '期间费用分', '固定费用合计': '固定费用分',
}


for _summary in ('calculation_03','calculation_04'):
    FIELD_SCALES[_summary] = {k:100 for k in SUMMARY_DISPLAY}
FIELD_SCALES['calculation_14'] = {n:100 for n in ('待清算','商家实扣','未归单返款')}
FIELD_SCALES['calculation_15'] = {n:100 for n in ('收入','成本','利润','房租','固定费用')}
FIELD_SCALES['calculation_11'] = {name:100 for name in ('原票金额','整票金额','本期分摊总额','本单分摊','替换预估')}
from app.services.unified_finance_cost_tables import FIELD_SCALES as COST_FIELD_SCALES
FIELD_SCALES.update(COST_FIELD_SCALES)
KNOWN_FLAGS['calculation_10'].update({name:KNOWN_FLAGS['calculation_10'][source] for name,source in DISPLAY_COLUMNS.items()})
KNOWN_FLAGS['foundation_25']={'待核金额':'金额已知','复核余款分':'金额已知'}
KNOWN_FLAGS['calculation_02']={'规则核算商品分':'商品金额齐全'}

def install_inputs(calc):
    for key in ('foundation_25','calculation_10'):
        calc.prepare_fields(key)
    for key in ('foundation_25','foundation_12'):
        calc.ensure_input_field(key,field('原流水关联'))
    calc.ensure_input_field('foundation_25',field('退款流水关联'))
    calc.ensure_input_field('foundation_25',field('同笔入账关联'))
    for key in ('calculation_01','calculation_16','foundation_25'):
        calc.ensure_input_field(key,field('年租核销组'))
    calc.ensure_input_field('foundation_12',field('账单核销分',2,formatter='0'))
    for name in ('分类组',):
        calc.ensure_input_field('calculation_01',field(name))

def install_formulas(calc):
    key='calculation_01'; r=lambda n:calc.ref(key,n)
    calc.formula(key,'已替换预估分',f'IF({r("预估已知")}=1,{r("预估分")}+{r("实际分")}-{r("核算分")},0)')
    key='calculation_10'
    matches=[('批次','批次'),('月份','月份'),('分类组','分类组')]
    for name,source in (('原预估分','预估分'),('实际费用分','实际分'),
                        ('替换预估分','已替换预估分'),('应扣费用分','核算分')):
        calc.formula(key,name,calc.filtered('calculation_01',source,key,matches))
    dest='foundation_25'
    join=[('批次','批次'),('原流水关联','原流水关联')]
    cash=calc.filtered('calculation_16','流出分',dest,[('批次','批次'),('流水编号','原流水关联')])
    returned=calc.filtered('calculation_16','流入分',dest,[('批次','批次'),('流水编号','退款流水关联')])
    paired=calc.filtered('calculation_16','流入分',dest,[('批次','批次'),('流水编号','同笔入账关联')])
    used=calc.filtered('foundation_12','付款分',dest,join)
    settled=calc.filtered('foundation_12','账单核销分',dest,join)
    group=calc.ref(dest,'年租核销组')
    by_rent=[('批次','批次'),('年租核销组','年租核销组')]
    rent_total=calc.filtered('calculation_01','核算分',dest,by_rent)
    rent_months=calc.filtered('calculation_01','金额已知',dest,by_rent)
    rent_paid=calc.filtered('calculation_16','流出分',dest,by_rent)
    own=calc.filtered('calculation_16','流出分',dest,by_rent+[('流水编号','原流水关联')])
    rent=calc.formula(dest,'年租抵扣分',
        f'IF({group}="",0,IF(AND({rent_months}=12,{rent_paid}<={rent_total},{own}>0),{own},-1))')
    # An unsupported negative remainder must fail comparison, never clamp it to zero.
    calc.formula(dest,'复核余款分',f'IF({calc.ref(dest,"原流水关联")}="",'
                 f'{calc.ref(dest,"待核金额分")},{cash}-{used}-{settled}-{rent}'
                 f'-IF({calc.ref(dest,"退款流水关联")}="",0,{returned})'
                 f'-IF({calc.ref(dest,"同笔入账关联")}="",0,IF(AND({cash}>0,{paired}>0),{paired},-1)))')
    pending=calc.formula(key,'待核销分',calc.filtered('foundation_25','复核余款分',key,matches))
    calc.formula(key,'风险上限分',f'{calc.ref(key,"应扣费用分")}+{pending}')
    for name, source in DISPLAY_COLUMNS.items():
        flag=KNOWN_FLAGS[key][name]
        calc.formula(key,name,f'IF({calc.ref(key,flag)}=1,{calc.ref(key,source)}/100,"待核金额")')
    calc.formula('foundation_25','待核金额',f'IF({calc.ref("foundation_25","金额已知")}=1,{calc.ref("foundation_25","复核余款分")}/100,"待核金额")')

def _display_category(value):
    return {'product_formula_adjustment':'整单补差','non_product_charge':'非商品款项'}.get(value,value)


def _clearing_rows(result):
    # Fully cleared payments get a zero check only on the formula sheet.
    inputs=result.get('formula_inputs',{})
    events={r['id']:r for r in inputs.get('cash_events',[])}
    waiting={r['id']:dict(r) for r in result['datasets'].get('pending_clearings',[])}
    if len(waiting) != len(result['datasets'].get('pending_clearings',[])):
        raise ValueError('重复待核款项')
    claims = set()
    for debit in events.values():
        installment = debit.get("factory_installment")
        if installment:
            identity = "factory-installment:" + debit["id"]
            if (identity in waiting or debit.get("source_category") != "factory_payment"
                    or debit["amount_cents"] >= 0 or debit.get("kind") != "unclassified"):
                raise ValueError("工厂分次实付原付款不符")
            waiting[identity] = dict(id=identity, month=debit["date"][:7], category="木作",
                cash_event_id=debit["id"], paid_evidence=True, pending_cents=0,
                transaction_no=debit["transaction_no"], name=installment["expense_month"] + "工厂分次实付",
                treatment="本笔已抵原账，逐单分配另核，付款月不新增费用")
        freight = debit.get("freight_split")
        if freight:
            identity = "freight-split:" + debit["id"]
            if (identity in waiting or debit.get("source_category") != "logistics"
                    or debit["amount_cents"] >= 0 or debit.get("kind") != "unclassified"):
                raise ValueError("跨月运费原付款不符")
            waiting[identity] = dict(id=identity, month=debit["date"][:7], category="物流",
                cash_event_id=debit["id"], paid_evidence=True, pending_cents=0,
                transaction_no=debit["transaction_no"], name="跨月运费账单",
                treatment="已核付款账期，逐单分配待核，付款月不增加费用")
        offset = debit.get("material_offset")
        if offset:
            identity = 'material-offset:' + debit['id']
            if (identity in waiting or debit['amount_cents'] >= 0 or debit.get('kind') != 'unclassified'
                    or not offset['credit_ids'] or len(set(offset['credit_ids'])) != len(offset['credit_ids'])):
                raise ValueError("材料抵扣原付款不符")
            waiting[identity] = dict(id=identity, month=debit['date'][:7], category="木作",
                cash_event_id=debit["id"], paid_evidence=True, pending_cents=0,
                transaction_no=debit["transaction_no"], name=f"榉木采购#{offset['purchase_id']}抵{offset['month']}货款",
                treatment="工厂账单抵扣与付款对照，逐单分摊另核，不新增费用")
        rent = debit.get("annual_rent_id")
        if rent:
            identity = "annual-rent:" + debit["id"]
            if (identity in waiting or debit["amount_cents"] >= 0 or debit.get("source_category") != "rent"
                    or debit.get("kind") != "unclassified" or not rent.startswith("fixed:"+debit["date"][:4]+":")):
                raise ValueError("年租付款核销凭据不符")
            waiting[identity] = dict(id=identity, month=debit["date"][:7], category="房租",
                cash_event_id=debit["id"], annual_rent_id=rent, paid_evidence=True, pending_cents=0,
                transaction_no=debit["transaction_no"], name="年租内付款",
                treatment="全年房租已逐月计入，付款只核销，不新增成本")
        pair = debit.get("balance_pair")
        if pair:
            rid = pair["receipt_id"]
            credit = events.get(rid,{})
            if (credit.get("balance_pair_debit") != debit["id"] or debit["amount_cents"] >= 0
                    or credit.get("amount_cents") != -debit["amount_cents"]
                    or credit.get("date") != debit.get("date") or credit.get("account_id") != debit.get("account_id")):
                raise ValueError("同笔收支缺入账或金额不符")
            identity = "balance-pair:"+debit["id"]
            if identity in waiting:
                raise ValueError("同笔收支重复")
            waiting[identity] = dict(id=identity, month=debit["date"][:7], category="同笔收支",
                cash_event_id=debit["id"], paired_id=rid, paid_evidence=True, pending_cents=0,
                transaction_no=debit["transaction_no"], name="同笔收支", treatment="只核对同笔净额，不抵订单费用")
        parent = debit.get('principal_payment_id')
        if not parent:
            continue
        principal = events.get(parent, {})
        lines = principal.get('principal_receipts')
        if not lines or parent in claims:
            raise ValueError('历史本金缺原收款或重复核销')
        claims.add(parent)
        for item, label in ((principal,'历史本金'), (debit,'历史佣金')):
            identity = 'historical-clearing:' + item['id']
            if item is principal and principal.get('partial_principal'):
                row = waiting.get(identity, {})
                remainder = -item['amount_cents'] - sum(v['amount_cents'] for v in lines)
                if (not 0 < remainder < -item['amount_cents'] or row.get('pending_cents') != remainder
                        or row.get('cash_event_id') != parent or not row.get('paid_evidence')):
                    raise ValueError('历史核销余款与原收款不符')
                continue
            if identity in waiting:
                raise ValueError('历史核销重复')
            waiting[identity] = dict(id=identity, month=item['date'][:7], category=label,
                cash_event_id=item['id'], paid_evidence=True, pending_cents=0,
                transaction_no=item['transaction_no'], name=label, treatment='核对原账余款为零，无需填写')
    if claims != {k for k,r in events.items() if r.get('principal_receipts')}:
        raise ValueError('历史本金缺独立费用流水')
    for payment in inputs.get('payments',[]):
        proof=payment.get('statement_refund') or {}
        identity=proof.get('clearing_id')
        if not identity:
            continue
        debit=events[proof['original_id']]
        credit=events[proof['refund_id']]
        if (payment['cash_event_id']!=debit['id'] or payment['refund_cash_event_ids']!=[credit['id']]
                or waiting.get(identity,{}).get('refund_event_id')):
            raise ValueError('原路退款重复或流水不一致')
        if identity not in waiting:
            if -debit['amount_cents']!=credit['amount_cents']:
                raise ValueError('部分退款缺少待核余款')
            waiting[identity]=dict(id=identity,month=debit['date'][:7],category=proof['category'],
                cash_event_id=debit['id'],paid_evidence=True,pending_cents=0,
                transaction_no=debit.get('transaction_no'),name=debit.get('name') or identity,
                treatment='原付款已全退，核对余款为零，无需填写')
        row=waiting[identity]
        if row.get('cash_event_id')!=debit['id'] or not row.get('paid_evidence'):
            raise ValueError('退款对应的待核付款不一致')
        row['refund_event_id']=credit['id']
        if row['pending_cents']:
            row['treatment']='已扣除原路退款，只核对未退部分，原订单预估保留'
    return list(waiting.values())


def build_rows(calc,result,snapshot=None):
    def base(row):
        return calc.base_row(row)
    spans=[{'记录编号':f'{calc.batch}:{s["id"]}','分类组':_display_category(category(s['category']))} for s in result['formula_rows']]
    rent_ids={r["annual_rent_id"] for r in result.get("formula_inputs",{}).get("cash_events",[]) if r.get("annual_rent_id")}
    for span,row in zip(result['formula_rows'],spans):
        row['年租核销组']=span['fixed_source_id'] if span.get('fixed_source_id') in rent_ids else ''
    pending=[]; clearing=[]
    inputs=result.get('formula_inputs',{})
    events={r['id']:r for r in inputs.get('cash_events',[])}
    payments={r['id']:r.get('cash_event_id') for r in inputs.get('payments',[])}
    waiting=_clearing_rows(result)
    refs={r['cash_event_id'] for r in waiting if r.get('paid_evidence')}
    if len(refs)!=sum(bool(r.get('paid_evidence')) for r in waiting):
        raise ValueError('同笔实际付款存在多份待核余款')
    for line in inputs.get('allocations',[]):
        eid=payments.get(line.get('payment_id'))
        if eid in refs:
            clearing.append({'记录编号':calc.batch+':'+line['id'],'原流水关联':eid})
    seen=set()
    for eid,event in events.items():
        for receipt in event.get('principal_receipts', []):
            ident, value = receipt['source_id'], receipt['amount_cents']
            if ident in seen or not ident.startswith('order_settlements:') or type(value) is not int or value <= 0:
                raise ValueError('历史本金收款重复或无效')
            seen.add(ident)
            clearing.append({**base({'id':'principal-proof:'+ident,'month':event['date'][:7]}),
                '内容/订单':'本金收回 '+ident, '原流水关联':eid, '账单核销分':value, '付款分':0})
    factory_refs = {eid for eid,event in events.items() if event.get("factory_installment")}
    freight_refs = {eid for eid,event in events.items() if event.get("freight_split")}
    unmatched_offsets = {eid for eid,event in events.items() if event.get('material_offset')}
    for line in (snapshot or {}).get('normalized',{}).get('period_expense_candidates',[]):
        eid=line.get('cash_event_id')
        if eid not in refs or line.get('treatment')!='existing_accrual_settlement_not_new_expense':
            continue
        installment = events[eid].get("factory_installment")
        if installment:
            if (eid not in factory_refs or line["evidence"] != [installment]
                    or installment["amount_cents"] != line["amount_cents"]
                    or line["amount_cents"] != -events[eid]["amount_cents"]
                    or installment["basis"] != "verified_factory_installment"):
                raise ValueError("工厂分次实付行不符")
            factory_refs.remove(eid)
        freight = events[eid].get("freight_split")
        if freight:
            if (eid not in freight_refs or freight != line["evidence"] or len(freight) < 2
                    or len({r["expense_month"] for r in freight}) != len(freight)
                    or sum(r["amount_cents"] for r in freight) != line["amount_cents"]
                    or line["amount_cents"] != -events[eid]["amount_cents"]
                    or any(r.get("basis") != "carrier_statement_total" for r in freight)):
                raise ValueError("跨月运费核销行不符")
            freight_refs.remove(eid)
        offset = events[eid].get('material_offset')
        if offset and (eid not in unmatched_offsets or offset['credit_ids'] != [p['source_id'] for p in line['evidence']]
                or offset.get('credit_cents') != [p['amount_cents'] for p in line['evidence']]
                or line.get('amount_cents') != -events[eid]['amount_cents']
                or sum(offset['credit_cents']) != line['amount_cents']
                or any(p.get('basis') != 'factory_material_offset' or p.get('purchase_id') != offset['purchase_id']
                       or p.get('expense_month') != offset['month'] for p in line['evidence'])):
            raise ValueError('工厂抵扣行与采购不符')
        if offset:
            unmatched_offsets.remove(eid)
        for proof in line['evidence']:
            ident=proof['source_id']
            if not ident or ident in seen or type(proof['amount_cents']) is not int or proof['amount_cents']<=0:
                raise ValueError('账单核销原件不唯一或金额无效')
            seen.add(ident)
            clearing.append({**base({'id':'clearing-proof:'+ident,'month':line['month']}),
                '内容/订单':(proof['expense_month']+' 运费 '+ident if freight else ident),'原流水关联':eid,'账单核销分':proof['amount_cents'],'付款分':0})
    if factory_refs:
        raise ValueError("缺工厂分次实付原单")
    if freight_refs:
        raise ValueError("缺少跨月运费原单")
    if unmatched_offsets:
        raise ValueError('缺少工厂材料抵扣明细')
    for row in waiting:
        eid=row.get('cash_event_id') if row.get('paid_evidence') else None
        original=-events[eid]['amount_cents'] if eid else row.get('amount_cents')
        pending.append({**base(row),'内容/订单':row['name'],'分类组':_display_category(row['category']),
            '年租核销组':row.get('annual_rent_id',''),
            '退款流水关联':row.get('refund_event_id',''),'同笔入账关联':row.get('paired_id',''),
            '原流水关联':eid or '', '待核金额分':original if type(original) is int else 0,
            '金额已知':int(type(row['pending_cents']) is int),'原流水号':row.get('transaction_no') or '',
            '处理结果':row['treatment'],'付款月份':row['month']})
    summary=[]
    fields={'预估已知':'estimate_cents','实际已知':'actual_cents','替换已知':'replaced_estimate_cents',
            '费用已知':'cost_cents','待核已知':'pending_cents','风险已知':'exposure_cents'}
    for row in result['datasets'].get('category_months',[]):
        summary.append({**base(row),'分类组':_display_category(row['category']),'计算方式':row['formula'],
            **{name:int(type(row.get(source)) is int) for name,source in fields.items()}})
    return {'calculation_01':spans,'foundation_25':pending,'calculation_10':summary,'foundation_12':clearing}

def expected_values(calc,result):
    rent_amounts={row['id']:-row['amount_cents'] for row in result.get('formula_inputs',{}).get('cash_events',[])
                  if row.get('annual_rent_id')}
    mapping={'原预估分':'estimate_cents','实际费用分':'actual_cents','替换预估分':'replaced_estimate_cents',
        '应扣费用分':'cost_cents','待核销分':'pending_cents','风险上限分':'exposure_cents'}
    mapping.update({name:mapping[source] for name,source in DISPLAY_COLUMNS.items()})
    return {'calculation_10':{f'{calc.batch}:{r["id"]}':{name:r[source] for name,source in mapping.items()}
            for r in result['datasets'].get('category_months',[])},
            'foundation_25':{f'{calc.batch}:{r["id"]}':{'待核金额':r['pending_cents'],'复核余款分':r['pending_cents'],
                '年租抵扣分':rent_amounts.get(r.get('cash_event_id'),0)}
            for r in _clearing_rows(result)}}

def formula_register(calc):
    """Generated from installed expressions, never a parallel hand-written list."""
    from app.services.unified_finance_catalog import get_catalog
    labels={s['table_key']:s['name'] for s in get_catalog()['support_tables']}
    field_labels={f['field_id']:re.sub(r'__g[0-9a-f]+$','',name)
        for fields in calc.physical_fields.values() for name,f in fields.items()}
    table_labels={v['table_id']:labels.get(key.split('__')[0],key) for key,v in calc.client.state['tables'].items()}
    rows=[]
    for identity, expression in sorted(calc.formulas.items()):
        table,name=identity.split(':',1)
        readable=re.sub(r'\$field\[([^]]+)\]',lambda m:'['+field_labels.get(m[1],m[1])+']',expression)
        readable=re.sub(r'bitable::\$table\[([^]]+)\]',lambda m:'['+table_labels.get(m[1],m[1])+']',readable)
        row={'id':identity,'name':re.sub(r'__g[0-9a-f]+$','',name),'category':labels.get(table.split('__')[0],table),
             'formula':readable,'installed_expression':expression,
             'treatment':'本批实际安装并逐字段回读的飞书公式','version':VERSION}
        rows.append(row)
    return rows
