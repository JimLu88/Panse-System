"""One registry for Feishu cost decisions. Never edit imported data or book a payment."""
from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
from decimal import Decimal
import json

KEY = 'fin_reviewed_order_costs'
RULE_TABLE = '00｜财务参数 · 订单成本'
ITEM_TABLE = '00｜逐单核定 · 成本覆盖'
RULE_FIELDS = ('规则', '设置', '处理说明')
ITEM_FIELDS = ('订单号', '月份', '规则', '费用项', '原金额', '核定金额', '核定依据', '核对码')
PRICE_FIELDS = {
    "样块单块木作分": ("fin_sample_wood_unit", "pos_cents", "6"),
    "样块每单打包分": ("fin_sample_packing", "pos_cents", "2"),
    "样块每单运费分": ("fin_sample_freight", "pos_cents", "5"),
    "样块除数分": ("fin_sample_paid_divisor", "pos_cents", "21"),
    "样块实付上限分": ("fin_sample_max_paid", "pos_cents", "200"),
    "插座销售计数单位分": ("fin_socket_increment", "pos_cents", "100"),
    "插座无数量上限分": ("fin_socket_implicit_max", "pos_cents", "500"),
    "插座每件实收上限分": ("fin_socket_unit_max", "pos_cents", "150"),
    "退货入库复核门槛分": ("fin_return_review_threshold", "pos_cents", "500"),
    "插座单价分": ("fin_socket_unit", "pos_cents", "55"),
    "插座每单运费分": ("fin_socket_freight", "pos_cents", "8"),
    "片段与定制比例百分数": ("fin_custom_pct", "pct_int", 85),
    "纯材料比例百分数": ("fin_material_pct", "pct_int", 80),
    "小额片段阈值分": ("fin_fragment_limit", "pos_cents", "500"),
    "片段成本占比百分数": ("fin_fragment_pct", "pct_int", 50),
    "定制兜底起算分": ("fin_custom_min", "pos_cents", "1500"),
    "榉木运费我方比例百分数": ("fin_beech_freight_our_pct", "pct_int", 30),
    "保证金退款归位开关": ("fin_margin_refund_reclassify_on", "flag_int", 1),
    "多子单退货剔除开关": ("fin_suborder_refund_exclude_on", "flag_int", 1),
    "多子单退货容差分": ("fin_suborder_refund_tol_yuan", "pos_cents", "1"),
    "定制凑价单价阈值分": ("fin_custom_unit_qty_max_yuan", "pos_cents", "1000"),
    "床含铺板截止日整数": ("fin_bed_slat_included_until", "day_int", 20261112),
    "床含铺板实账门槛分": ("fin_bed_slat_actual_min_yuan", "pos_cents", "2350"),
    "退货待处置计损百分数": ("fin_return_pending_loss_pct", "pct_int", 100),
}

PRICE_KEYS = frozenset(spec[0] for spec in PRICE_FIELDS.values())

RULES = {
    '补差单': '主单已包含的费用，补差单不再预估。收入、税、平台费保留。',
    '打包与送装': '只替换对应分项。合并送装按核定拆分，不能再扣独立安装。',
    '配件核定值': '按整单核定总额保留未结部分，已结清的分项不再叠加。',
    '木作核价': '逐单核价优先于通用产品估价，不覆盖已结清的工厂单。',
    '样品改按实账': '仅移除已核定不适用的常规产品预估，保留已发生费用。',
    '维修漏列': '成功维修工单与售后记录一一对应，已有费用或归属冲突时暂缓。',
}
LABELS = {'wood':'木作','packing':'打包','parts':'配件','logistics':'物流',
          'install':'安装','unallocated_product_cost':'整单暂估',
          'product_formula_adjustment':'整单补差','aftersales':'维修'}
CATEGORIES = {v:k for k,v in LABELS.items()}
SCOPES = {
    '补差单': set(LABELS)-{'aftersales'},
    '打包与送装': {'packing','logistics','install'},
    '配件核定值': {'parts','unallocated_product_cost'},
    '木作核价': {'wood'},
    '样品改按实账': {'logistics','product_formula_adjustment'},
    '维修漏列': {'aftersales'},
}


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(obj):
    return sha256(encode(obj).encode()).hexdigest()


def cents(text):
    from decimal import InvalidOperation
    try:
        val = Decimal(str(text))
    except InvalidOperation as exc:
        raise ValueError('费用金额缺失或格式无效') from exc
    if not val.is_finite() or not 0 <= val <= 999999999 or val*100 != int(val*100):
        raise ValueError('核定金额应为非负数，最多两位小数')
    return int(val*100)


# Single definition of display names, units, ERP fallback and Feishu binding.
FEE_FIELDS = {
    '平台手续费率（%）': ('fin_platform_handling_rate', '0.006', '按百分数填写，0.6 表示 0.6%'),
    '税率（%）': ('fin_tax_rate', '0.02', '按百分数填写，2 表示 2%'),
    '常规消费券预估率（%）': ('fin_platform_activity_rate', '0.02', '仅用于下方日期内的预估，已确认临时活动优先'),
    '常规消费券起始日': ('fin_platform_activity_since', '2026-05-01', '含当天，格式 YYYY-MM-DD'),
    '常规消费券截止日': ('fin_platform_activity_until', '2027-12-31', '含当天，格式 YYYY-MM-DD'),
    '定制成本兜底': ('fin_custom_cost_v2', '0', '1 启用，0 暂停'),
}
FEE_DEFAULTS = {k:default for k,default,_ in FEE_FIELDS.values()}
RATE_KEYS = {'platform':'fin_platform_handling_rate','tax':'fin_tax_rate'}
CUSTOM_KEY = 'fin_custom_cost_v2'
SLAT_PRODUCTS = ('PPS2633010','PPS2633011','PPS2633012','2633010','2633011','2633012')
SUPPLEMENT_ZERO = ('商品成本归主订单','本单配件及商品成本为零')
COVERAGE_FIELDS = ('月结覆盖预估','月结实账')


def setting(settings,key):
    return FEE_DEFAULTS[key] if settings.get(key) in ('',None) else settings[key]


def historical_socket_quote(note):
    # An explicitly recorded historical quote. Never apply these amounts to a new order.
    return all(token in note for token in ("仅追加1个插座","插座成本55元","快递8元"))


def custom_floor_enabled(settings):
    return str(setting(settings,CUSTOM_KEY)).strip().lower() in ('1','true','on','yes')


def fee_rows(settings):
    result=[]
    for label,(k,_,help_text) in FEE_FIELDS.items():
        raw=str(setting(settings,k))
        if label.endswith('（%）'):
            raw=format((Decimal(raw)*100).normalize(),'f')
        result.append(dict(zip(RULE_FIELDS,(label,raw,help_text))))
    return result


def parse_fees(rows):
    from datetime import date
    values={}
    for r in rows:
        key,_,text=FEE_FIELDS[r['规则']]
        value=str(r['设置']).strip()
        if key in values or r.get('处理说明')!=text:
            raise ValueError('重复参数或费率说明变化')
        if key==CUSTOM_KEY:
            if value not in ('0','1'):
                raise ValueError('定制成本开关无效')
        elif r['规则'].endswith('（%）'):
            pct=Decimal(value)
            if not pct.is_finite() or not 0<=pct<=100 or pct!=pct.quantize(Decimal('0.0001')):
                raise ValueError('百分数不在有效范围')
            value=format((pct/100).normalize(),'f')
        elif date.fromisoformat(value).isoformat()!=value:
            raise ValueError('活动日期格式错误')
        values[key]=value
    if (set(values)!=set(FEE_DEFAULTS) or values['fin_platform_activity_since']>values['fin_platform_activity_until']
            or Decimal(values['fin_platform_activity_rate'])+Decimal(values['fin_platform_handling_rate'])>1):
        raise ValueError('缺少费率参数、起止日倒置或合计超过100%')
    return values


def coverage_digest(items):
    return digest(sorted((r['核对码'],*(cents(r.get(k)) for k in COVERAGE_FIELDS)) for r in items))


def verify_projection(items,signature):
    if not signature or signature!=coverage_digest(items):
        raise ValueError('月结覆盖金额与原核定批不一致')
    for r in items:
        used,paid=(cents(r[k]) for k in COVERAGE_FIELDS)
        total=cents(r['核定金额'])-used+paid
        if (total<0 or cents(r['本批计入成本'])!=total or
                Decimal(str(r['本批利润变化']))*100!=cents(r['原金额'])-total):
            raise ValueError('核定表公式与该批核定凭据不符')


def rule_rows(params):
    rows = [dict(zip(RULE_FIELDS,(name,'启用',text))) for name,text in RULES.items()]
    for name,(_,kind,_) in PRICE_FIELDS.items():
        unit = {'pos_cents':'金额单位为元','flag_int':'1 启用，0 暂停','day_int':'日期格式为年月日，共八位','pct_int':'整数百分比，85 表示 85%'}[kind]
        value = f"{params[name]/100:.2f}" if kind=='pos_cents' else str(params[name])
        label = name.removesuffix('分')+'（元）' if kind=='pos_cents' else name
        rows.append(dict(zip(RULE_FIELDS,(label,value,unit))))
    return rows


def parse(rules, items, manifest):
    switches = {}
    pricing = {}
    from app.services.unified_finance_order_rules import load_rule_parameters
    for row in rules:
        name, value, help_text = (str(row.get(k) or '').strip() for k in RULE_FIELDS)
        if name in PRICE_FIELDS and PRICE_FIELDS[name][1]=='pos_cents':
            raise ValueError('飞书金额列必须标明元')
        if name.endswith('（元）'):
            name = name.removesuffix('（元）')+'分'
            if name not in PRICE_FIELDS or PRICE_FIELDS[name][1]!='pos_cents':
                raise ValueError('飞书参数单位不匹配')
        if name in RULES and name not in switches and value in ('启用','暂停') and help_text == RULES[name]:
            switches[name] = value == '启用'
        elif name in PRICE_FIELDS and value and PRICE_FIELDS[name][0] not in pricing:
            pricing[PRICE_FIELDS[name][0]] = value
        else:
            raise ValueError('成本参数重复、冲突或无效：'+name)
    if set(switches)!=set(RULES) or len(pricing)!=len(PRICE_FIELDS):
        raise ValueError('飞书成本参数不完整')
    params = load_rule_parameters(pricing)
    labels = {r['规则']:r['处理说明'] for r in rule_rows(params)}
    if any(labels.get(r['规则'])!=r['处理说明'] for r in rules):
        raise ValueError('财务参数单位或说明已更改')
    records = canonical_records(items)
    if not records or digest(records)!=manifest:
        raise ValueError('逐单核定凭据有增删或变更，请复核后再生成新版本')
    return {**pricing,KEY:encode(dict(switches=switches,records=records))}


def canonical_records(items):
    records = []
    seen = set()
    for row in items:
        oid, month, rule, label, before, target, basis, proof = (row.get(k) for k in ITEM_FIELDS)
        category = CATEGORIES.get(label)
        if (not isinstance(oid,str) or not oid.strip() or category not in SCOPES.get(rule,())
                or not isinstance(basis,str) or not basis.strip() or not isinstance(proof,str)
                or len(proof)!=64 or (oid,category) in seen):
            raise ValueError('逐单核定缺少依据、范围不符或重复')
        seen.add((oid,category))
        records.append(dict(order_id=oid,month=month,rule=rule,category=category,
                            before=cents(before),target=cents(target),basis=basis,proof=proof))
    return sorted(records,key=lambda r:(r['order_id'],r['category']))


def read_parameters(client, config):
    from app.services.unified_finance_income_policy import read_policy, DATE_KEY
    if 'parameter_master' in config:
        from app.services.unified_finance_parameters import read_master
        values = read_master(client, client.state['bases']['calculation'], config['parameter_master'])
        if config.get('verified_channel_order_dates'):
            values[DATE_KEY] = encode(config['verified_channel_order_dates'])
        return values
    if not config.get('income_table_id'):
        if 'cost_controls' in config:
            raise ValueError("缺少财务参数表配置")
        return None
    base=client.state['bases']['calculation']
    values=read_policy(client,dict(base,income_table_id=config['income_table_id']))
    if 'cost_controls' in config:
        values.update(read_controls(client,base,config['cost_controls']))
    if config.get('verified_channel_order_dates'):
        values[DATE_KEY]=json.dumps(config['verified_channel_order_dates'],sort_keys=True,ensure_ascii=False)
    return values


def read_controls(client,base,config):
    from app.services.unified_finance_feishu import scalar
    def rows(key):
        path = '/bitable/v1/apps/'+base['app_token']+'/tables/'+config[key]+'/records'
        return [{k:scalar(v) for k,v in row['fields'].items()} for row in client.page_all(path)]
    rules,items=rows('rules'),rows('items')
    fees=[r for r in rules if r.get('规则') in FEE_FIELDS]
    if 'coverage_manifest' in config:
        verify_projection(items,config['coverage_manifest'])
        switches={r['规则']:r['设置'] for r in rules if r['规则'] in RULES}
        for r in items:
            expected=Decimal(str(r['本批利润变化'])) if switches.get(r['规则'])=='启用' else Decimal(0)
            if r.get('当前开关试算利润变化') is None or Decimal(str(r['当前开关试算利润变化']))!=expected:
                raise ValueError('逐项试算与规则开关不一致，请等飞书重算完成后重读')
        return {**parse_fees(fees),**parse([r for r in rules if r not in fees],items,config['manifest'])}
    if any(k in r for k in COVERAGE_FIELDS for r in items):
        raise ValueError('缺少月结金额核对版本')
    return parse(rules,items,config['manifest'])


def freeze(normalizer):
    value = normalizer.settings.get(KEY)
    if value is not None:
        policy = json.loads(value)
        normalizer.n['cost_policy'] = policy
        windows=(normalizer.coupon_policy or {}).get('payload',{}).get('windows',[])
        normalizer.n['parameter_snapshot'][0].update(fee_rows=fee_rows(normalizer.settings),
            coupon_windows=[{k:w[k] for k in ('start_date','end_date','estimate_rate','mode')} for w in windows])
        normalizer.n['parameter_snapshot'][0]['cost_switches'] = policy['switches']
        if getattr(normalizer,'master',None):
            normalizer.n['parameter_snapshot'][0]['master'] = {
                k:normalizer.master[k] for k in ('url','version','rent','rent_start')}
        ids = {x['order_id'] for x in policy['records'] if policy['switches'][x['rule']]}
        for row in normalizer.n['order_rule_rows']:
            if row['order_id'] in ids:
                row['allow_manual_mode'] = 0


class Evidence:
    """Detect a changed order, coverage, match, or payment at the point of use."""
    def __init__(self,snapshot):
        n = snapshot['normalized']
        self.orders = {r['id']:r for r in n['orders']}
        self.components = defaultdict(list)
        self.sales = defaultdict(list)
        self.service = defaultdict(list)
        self.refunds = defaultdict(list)
        self.paid = defaultdict(list)
        self.review = snapshot.get('installation_match_evidence') or {}
        self.raw = {r['order_no']:r for r in snapshot['tables']['orders']}
        for x in n['components']:
            self.components[x.get('order_id'),x['category']].append(x)
        for x in n.get('refunds',[]):
            self.refunds[x['order_id']].append(x)
        for x in n.get('allocations',[]):
            self.paid[x['component_id']].append(x)
        for x in snapshot['tables'].get('after_sales',[]):
            self.sales[str(x.get('platform_order_no') or '').removeprefix('T200P')].append(x)
        for x in snapshot['tables'].get('wanshifu_orders',[]):
            self.service[x.get('matched_order_no')].append(x)

    def anchor(self,oid,category,*,before_install=False):
        raw = self.raw[oid]
        if before_install:
            raw = {**raw, 'actual_install':None}
        fields = ('remark','order_date','status','sku_code','qty','paid_amount','refund_amount',
                  'actual_parts','actual_cost','actual_logistics','actual_install','actual_packing',
                  'est_parts','est_logistics','est_install','est_packing','wood_cost_est')
        parts = self.components[oid,category]
        stable = lambda seq: sorted(seq,key=lambda v:str(v['id']))
        # Additional corroboration of a previously missing date does not change
        # the original refund amount, original order month or cost approval.
        refunds = [{**{k:v for k,v in row.items() if k != 'date_source_id'}, 'event_date':None}
                   if row.get('date_source_id') and not raw.get('refund_date') else row
                   for row in self.refunds[oid]]
        data = [self.orders[oid],{k:raw.get(k) for k in fields}, stable(refunds),
                stable(parts),stable([a for z in parts for a in self.paid[z['id']]])]
        if category in ('aftersales','install'):
            data.extend([stable(self.service[oid]),stable(self.sales[oid]),
                         [self.review.get(str(v['id'])) for v in stable(self.service[oid])]])
        return digest(data)

    def matches(self, decision):
        """A new installation charge alone cannot change a separate parts approval."""
        oid, cat = decision['order_id'], decision['category']
        if self.anchor(oid, cat) == decision['proof']:
            return True
        if cat != 'parts' or decision['rule'] != '配件核定值' or decision['target'] <= 0:
            return False
        raw = self.raw[oid]
        if raw.get('actual_parts') is not None or raw.get('actual_install') is None:
            return False
        try:
            exact = cents(raw.get('est_parts')) == decision['target'] and cents(raw['actual_install']) > 0
        except ValueError:
            return False
        # Match the entire prior proof including orders, remarks, refunds,
        # all component facts, monthly coverage and allocated payments.
        return exact and self.anchor(oid, cat, before_install=True) == decision['proof']

    def repair(self,oid,amount):
        if not amount or self.components[oid,'aftersales']:
            return None
        matches = []
        for x in self.service[oid]:
            ticket = x.get('wsf_order_no')
            if (not ticket or x.get('status')!='交易成功' or not str(x.get('service_type')).endswith('维修')
                    or not self.review.get(str(x['id']),{}).get('review',{}).get('allow_cost_write')
                    or x.get('net_amount') is None or cents(x['net_amount'])!=amount):
                continue
            for sale in self.sales[oid]:
                if ticket in str(sale.get('remark') or '') and cents(sale.get('wanshifu_deduction') or 0)==amount:
                    matches.append((x['id'],sale['id']))
        if len(matches)!=1:
            return None
        service, sale = matches[0]
        for part in self.components[oid,'install']:
            for event in part.get('actuals',[]):
                refs=(event.get('evidence') or {}).get('source_ids',[])
                if (f'wanshifu_orders:{service}' in refs or f'after_sales:{sale}' in refs
                        or event['amount_cents']==amount):
                    return None
        return {'source':'verified_repair','source_ids':[f'wanshifu_orders:{service}',f'after_sales:{sale}']}


def rebook_install_anchor(snapshot, cancelled, active, basis):
    """Bind both reviewed rows to one shipment and the one completed first installation."""
    from app.services.unified_finance_settlement_evidence import installation_match_reviews
    tables = snapshot['tables']
    orders = tables['orders']
    old, = [r for r in orders if r['order_no'] == cancelled]
    new, = [r for r in orders if r['order_no'] == active]
    tracking = old.get('tracking_no')
    if (not basis.strip() or old['status'] != 'cancelled' or new['status'] != 'signed'
            or len((tracking or '').strip()) < 6 or tracking != new.get('tracking_no')
            or sum(r.get('tracking_no') == tracking for r in orders) != 2
            or not (old.get('sku_code') or '').strip() or old['sku_code'] != new.get('sku_code')
            or any(r.get('is_refill') or r['qty'] != 1 for r in (old, new))
            or cents(old['refund_amount']) <= 0 or cents(new['paid_amount']) <= 0 or cents(new.get('refund_amount') or 0)
            or not old['order_date'] <= new['order_date'] <= snapshot['as_of']):
        raise ValueError('原单与重拍单不再唯一或状态改变')
    def tickets(row):
        return set((row.get('install_ticket_no') or '').split())
    prior, current = tickets(old), tickets(new)
    if not current or not current <= prior or any(
            tickets(r) & prior for r in orders if r['order_no'] not in (cancelled, active)):
        raise ValueError('服务单号缺失或另有引用')
    bills = sorted((w for w in tables['wanshifu_orders'] if w.get('wsf_order_no') in prior
                    or w.get('matched_order_no') in (cancelled, active)), key=lambda w: w['id'])
    if (len(bills) != len(prior) or {w['wsf_order_no'] for w in bills} != prior
            or any(w['status'] != '交易成功' for w in bills)):
        raise ValueError('服务单数量、归属或状态改变')
    job, = [w for w in bills if w['service_type'].endswith('安装')]
    amount = cents(job['net_amount'])
    review = installation_match_reviews(
        {'orders':[old, new], 'wanshifu_orders':[job]}, snapshot.get('installation_match_evidence')
    )[str(job['id'])]
    if (not amount or job['matched_order_no'] != cancelled or job['match_method'] != 'remark'
            or cancelled not in str(job.get('remark') or '') or review.get('state') != 'explicit_reference'
            or not review.get('allow_cost_write') or not job['finished_time']
            or not new['order_date'] <= job['finished_time'][:10] <= snapshot['as_of']
            or any(cents(r['actual_install']) != amount or cents(r['install_fee']) != amount for r in (old,new))):
        raise ValueError('找不到金额一致的唯一首装')
    # A repair ticket can also appear on the retained order. Never use its price as installation.
    for w in bills:
        if w is not job and (not w['service_type'].endswith('维修') or w['matched_order_no'] != active
                             or w['wsf_order_no'] not in current or active not in str(w.get('remark') or '')):
            raise ValueError('存在其他服务费用')
    if job['wsf_order_no'] not in current and current != prior - {job['wsf_order_no']}:
        raise ValueError('重拍单服务凭据不完整')
    fields = 'id order_no order_date status sku_code qty tracking_no paid_amount refund_amount actual_install install_fee est_install install_ticket_no'
    return digest(['rebook-install-v1', basis, [[r.get(k) for k in fields.split()] for r in (old,new)], bills])


def _rebook_install(snapshot, evidence, group, staged):
    """Both targets come from Feishu. A missing or stale half rejects the entire pair."""
    n = snapshot['normalized']
    try:
        old, = [d for d in group if d['category']=='install' and d['order_id'] not in evidence.orders]
        new, = [d for d in group if d['category']=='install' and d['order_id'] in evidence.orders]
        oid, live = old['order_id'], new['order_id']
        cid = f'inactive-cost:{oid}:install'
        item, = [r for r in n['components'] if r['id']==cid]
        gap, = [r for r in n['gaps'] if r.get('component_id')==cid]
        kept, = evidence.components[live,'install']
        if (len([d for d in group if d['category']=='install'])!=2 or old['basis'] != new['basis'] or old['proof'] != new['proof']
                or old['proof'] != rebook_install_anchor(snapshot, oid, live, old['basis'])
                or item['category']!='取消订单待核费用' or item.get('order_id') is not None
                or old['month'] != item['month'] or new['month'] != evidence.orders[live]['month']
                or item['source_basis']['source_id'] != f"orders:{evidence.raw[oid]['id']}:actual_install"
                or item['actuals'] or evidence.paid[cid] or kept['actuals'] or evidence.paid[kept['id']]
                or kept['quantity'] != 1 or gap['code']!='inactive_order_incurred_cost' or old['target']!=0
                or not (old['before']==item['estimate_cents']==item['conservative_cents']==gap['reserve_cents']
                        ==new['target']==cents(evidence.raw[oid]['actual_install']))):
            return '重拍首装金额、预留或付款已变化'
        reason = replace(n,evidence,new,staged)
        if reason:
            return reason
    except (KeyError, ValueError, TypeError, AttributeError):
        return '重拍首装凭据变化或两行核定不完整'
    def release():
        mark_review(item,dict(rule=old['rule'],basis=old['basis'],before_cents=old['before'],
                             original_estimate_cents=item['estimate_cents'],
                             original_conservative_cents=item['conservative_cents'],target_cents=old['target']))
        item.update(estimate_cents=old['target'],conservative_cents=None)
        n['gaps'].remove(gap)
    staged.append(release)
    return None


def apply(snapshot):
    n = snapshot.get('normalized',{})
    policy = n.get('cost_policy') if isinstance(n,dict) else None
    if not policy:
        return []
    evidence = Evidence(snapshot)
    changes = []
    groups = defaultdict(list)
    # A joint proof on two installation rows links the two order groups atomically.
    joint = {d['proof']:d['order_id'] for d in policy['records']
             if d['rule']=='打包与送装' and d['category']=='install'
             and evidence.raw.get(d['order_id'],{}).get('status')=='cancelled'}
    parents = {d['order_id']:joint[d['proof']] for d in policy['records']
               if d['rule']=='打包与送装' and d['category']=='install' and d['proof'] in joint}
    for d in policy['records']:
        owner = parents.get(d['order_id'],d['order_id']) if d['rule']=='打包与送装' else d['order_id']
        groups[owner,d['rule']].append(d)
    for group in groups.values():
        staged = []
        error = None
        paired = any(d['rule']=='打包与送装' and d['category']=='install' and d['proof'] in joint for d in group)
        future = paired and any(d['month'] > snapshot['as_of'][:7] for d in group)
        if paired and policy['switches']['打包与送装'] and not future:
            error = _rebook_install(snapshot,evidence,group,staged)
        for decision in group:
            row, reason = assess(snapshot,evidence,decision,staged,paired=paired)
            if future and policy['switches']['打包与送装']:
                staged.clear()
                row['status']='未到月份'
            changes.append(row)
            error = error or reason
        if error:
            for row in changes[-len(group):]:
                row['status']='待复核'
                n['gaps'].append(dict(id='stale_'+row['id'],code='reviewed_cost_conflict',blocking=True,
                    month=row['month'],message=f"{row['order_id']} {row['rule']}：{error}",
                    action='核对来源和结算范围，保留原实账，暂停该组核定。'))
        else:
            for action in staged:
                action()
    return changes


def cancelled_parts_anchor(snapshot, oid, basis):
    """An approved no-purchase decision binds the cancelled order and its actual source rows."""
    tables = snapshot['tables']
    order, = [r for r in tables['orders'] if r.get('order_no') == oid]
    if not oid or not order.get('id') or order.get('status') != 'cancelled' or not basis.strip():
        raise ValueError('缺少撤单或核定依据')
    if (order.get('tracking_no') or order.get('factory_no') or order.get('is_refill')
            or cents(order['paid_amount']) or cents(order['refund_amount'])
            or any(cents(order.get(k) or 0) for k in (
                'actual_logistics', 'actual_freight', 'actual_packing', 'actual_install',
                'actual_cost', 'shop_received_amount', 'compensation_fee'))):
        raise ValueError('撤单有收支或履约记录')
    amount = cents(order['actual_parts'])
    if amount <= 0 or cents(order['est_parts']) != amount:
        raise ValueError('撤单配件并非原预估同额')
    for table, fields in (
        ('part_purchases', ('related_order_no',)), ('order_settlements', ('order_no',)),
        ('after_sales', ('platform_order_no',)), ('alipay_flows', ('platform_order_no','related_order_no')),
        ('factory_recon_items', ('order_no','extra_order_no1','extra_order_no2')),
        ('packing_bills', ('order_no','matched_order_no')), ('logistics_bills', ('order_no',)),
        ('wanshifu_orders', ('matched_order_no',)),
    ):
        if any(oid in str(r.get(k) or '') for r in tables[table] for k in fields):
            raise ValueError('出现收支或服务凭据')
    lines = [r for r in tables['order_details'] if r.get('order_no') == oid]
    goods = [r for r in lines if r.get('sub_order_no') or not r.get('bom_material_code')]
    if (not goods or any(r.get('line_status') != 'cancelled' for r in goods)
            or any(r.get('line_status') not in (None, '', 'cancelled') for r in lines)):
        raise ValueError('原子单未全部撤销')
    parts = [r for r in tables['order_accessory_items']
             if r.get('order_id') == order['id'] or r.get('order_no') == oid]
    if not any(r.get('is_factory_provided') is False for r in parts):
        raise ValueError('缺少采购清单')
    for part in parts:
        if (part.get('order_id') != order['id'] or part.get('order_no') != oid
                or part.get('source') != 'bom' or part.get('is_factory_provided') is None
                or part.get('status') != ('工厂提供' if part['is_factory_provided'] else '未采购')
                or any(part.get(k) for k in ('purchase_no','part_purchase_id','tracking_no','self_delivered'))):
            raise ValueError('配件已有采购或交付')
    item_ids = {p['id'] for p in parts}
    if any(r.get('order_id') == order['id'] or r.get('accessory_item_id') in item_ids
           for r in tables['purchase_cost_links']):
        raise ValueError('存在采购关联')
    factory, = [r for r in tables['factory_orders'] if r.get('platform_order_no') == oid
                or r.get('source_order_id') == order['id']]
    if factory.get('platform_order_no') != oid or factory.get('payment_status') != 'unpaid' or any(factory.get(k) for k in (
            'actual_delivery','tracking_no','factory_bill_amount','payment_date',
            'settlement_payment_id','alipay_flow_no')):
        raise ValueError('存在工厂交付或结算')
    def stable(rows, fields):
        return [[r[k] for k in fields.split()] for r in sorted(rows,key=lambda r:r['id'])]
    return digest(['cancelled-parts-v1', basis, oid, amount,
                   stable([order], 'id order_date qty sku_code'),
                   stable(lines, 'id sub_order_no line_status qty bom_material_code'),
                   stable(parts, 'id material_code qty_required status'), factory['id']])


def _review_cancelled_parts(snapshot, evidence, d, staged):
    n = snapshot['normalized']
    oid = d['order_id']
    cid = f'inactive-cost:{oid}:parts'
    try:
        if (d['rule'] != '配件核定值' or d['category'] != 'parts' or d['target'] != 0
                or cancelled_parts_anchor(snapshot, oid, d['basis']) != d['proof']):
            return '撤单配件核定与原件不符'
        item, = [r for r in n['components'] if r['id'] == cid]
        gap, = [r for r in n['gaps'] if r.get('component_id') == cid]
        if (item['category'] != '取消订单待核费用' or item.get('order_id') is not None
                or item['month'] != d['month'] or item['actuals'] or evidence.paid[cid]
                or gap['code'] != 'inactive_order_incurred_cost'
                or item['source_basis']['source_id'] != f"orders:{evidence.raw[oid]['id']}:actual_parts"
                or not (cents(evidence.raw[oid]['actual_parts']) == item['estimate_cents']
                        == item['conservative_cents'] == gap['reserve_cents'] == d['before'])):
            return '已有付款或撤单预留发生变化'
    except (KeyError, ValueError, TypeError):
        return '撤单来源缺失或新增履约凭据'
    def apply_review():
        mark_review(item, dict(rule=d['rule'], basis=d['basis'], before_cents=d['before'],
                               original_estimate_cents=item['estimate_cents'],
                               original_conservative_cents=item['conservative_cents'], target_cents=d['target']))
        item.update(estimate_cents=d['target'], conservative_cents=None)
        n['gaps'].remove(gap)
    staged.append(apply_review)
    return None


def assess(snapshot,evidence,decision,staged,*,paired=False):
    n = snapshot['normalized']
    oid, cat, rule = (decision[k] for k in ('order_id','category','rule'))
    order = evidence.orders.get(oid)
    key = f'review:{oid}:{cat}'
    row = dict(id=key,order_id=oid,month=decision['month'],rule=rule,category=LABELS[cat],product_cost=cat!='aftersales',
               before_cents=decision['before'],target_cents=decision['target'],
               basis=decision['basis'],status='暂停')
    if not n['cost_policy']['switches'][rule]:
        return row, None
    if decision['month'] > snapshot['as_of'][:7]:
        row['status']='未到月份'
        return row, None
    if paired and cat == 'install':
        if not order:
            row['product_cost'] = False
            row['component_id'] = f'inactive-cost:{oid}:install'
        row['status']='已采用'
        return row, None
    if not order and evidence.raw.get(oid, {}).get('status') == 'cancelled' and cat == 'parts':
        row['product_cost'] = False
        row['component_id'] = f'inactive-cost:{oid}:parts'
        reason = _review_cancelled_parts(snapshot, evidence, decision, staged)
    elif not order or oid not in evidence.raw or order['month']!=row['month'] or not evidence.matches(decision):
        reason='订单、退款或覆盖凭据变化'
    else:
        reason = replace(n,evidence,decision,staged)
    row['status']='已采用'
    return row, reason


def replace(n,evidence,d,staged):
    oid,cat,target=d['order_id'],d['category'],d['target']
    parts=evidence.components[oid,cat]
    basis={'rule':d['rule'],'basis':d['basis'],'before_cents':d['before'],'target_cents':target}
    if cat=='aftersales':
        proof=evidence.repair(oid,target)
        if not proof or d['before']!=0:
            return '维修与售后凭证不再唯一或已有扣费'
        ident='repair:'+str(oid)
        staged.append(lambda: n['components'].append(dict(id=ident,order_id=oid,month=d['month'],category=cat,
            quantity=1,estimate_cents=target,conservative_cents=None,source_basis={'review':basis},
            actuals=[dict(id=ident+':actual',start=0,quantity=1,amount_cents=target,final=True,evidence=proof)])))
        return None
    if len(parts)!=1:
        return '费用项不存在或未拆清'
    item=parts[0]
    actuals=item.get('actuals',[])
    paid=sum(x['amount_cents'] for x in evidence.paid[item['id']])
    actual=sum(a['amount_cents'] for a in actuals)
    final=any(a['final'] for a in actuals)
    qty=item['quantity']
    basis.update(original_estimate_cents=item.get('estimate_cents'),original_conservative_cents=item.get('conservative_cents'))
    if qty!=1:
        if (cat!='parts' or not actuals or not qty==item.get('estimate_cents')==item.get('conservative_cents')):
            return '非月结整单拆分'
        used=0
        for a in sorted(actuals,key=lambda v:v['start']):
            link=a.get('evidence',{}).get('link_key','')
            if (not a['final'] or a['start']!=used or a['quantity']<=0 or not link.startswith('monthly:')
                    or a['id']!='purchase-cost:'+link or not link.endswith(':'+oid)
                    or a['evidence'].get('source')!='verified_monthly_supplier_bill'):
                return '月结覆盖依据冲突'
            used+=a['quantity']
        if used>=qty or target<used or qty-used+actual!=d['before'] or target-used+actual<paid:
            return '月结已覆盖或核定金额不足'
        basis.update(covered_estimate_cents=used,settled_cents=actual)
        staged.append(lambda: item.update(quantity=target,estimate_cents=target,conservative_cents=target))
        staged.append(lambda: mark_review(item,basis))
        return None
    before=actual if final else max(actual,item.get('estimate_cents') or 0,item.get('conservative_cents') or 0)
    if before!=d['before'] or target<max(actual,paid):
        return '与已有实账或付款冲突'
    if final:
        if cat!='packing' or target<=actual:
            return '已有结清凭据'
        basis["included_cents"]=actual
        # Only the uncovered package is reserved. Keep the paid package intact.
        staged.append(lambda: n['components'].append(dict(id='review:remainder:'+item['id'],order_id=oid,
            month=d['month'],category=cat,quantity=1,estimate_cents=target-actual,
            conservative_cents=None,source_basis={'review':basis,'covered_component':item['id']},actuals=[])))
        return None
    for gap in n.get('gaps', []):
        if gap.get('component_id')!=item['id'] or (gap.get('reserve_cents') or 0)<=target:
            continue
        if (cat!='product_formula_adjustment' or gap.get('code')!='historical_product_formula_difference'
                or gap.get('blocking',True) or gap['reserve_cents']!=before):
            return '原异常预留未核清'
        staged.append(lambda gap=gap: gap.update(reserve_cents=target,
            message='历史产品总额与分项有差异，已按本批逐单核定调整预留',
            action='原差额留档，核定与实计金额见财务参数。'))
    staged.append(lambda: item.update(estimate_cents=target,conservative_cents=None))
    staged.append(lambda: mark_review(item,basis))
    return None


def mark_review(item,basis):
    source=item.setdefault('source_basis',{})
    source['review']=basis
    source['original_formula_id']=source.pop('estimate_formula_id',None)
