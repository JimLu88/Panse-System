"""Dated merchant coupon obligations; settlement cash gaps are never fees.

Statement actuals and the unbilled reserve are separate. Confirmed complete
evidence replaces the reserve; partial evidence keeps the higher cost.
No revenue, payment, raw bill or Order fields are written here.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from sqlalchemy import select
from app.models.settlement import OrderSettlement
from app.models.temporary_campaign import TemporaryCampaignVersion

ZERO = Decimal('0')
CENT = Decimal('.01')


def money(value):
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def latest_policy(db):
    return db.execute(select(TemporaryCampaignVersion).where(
        TemporaryCampaignVersion.kind == 'coupon_policy').order_by(
        TemporaryCampaignVersion.revision.desc()).limit(1)).scalar_one_or_none()


def validate_windows(windows):
    intervals = []
    for window in windows:
        start, end = date.fromisoformat(window['start_date']), date.fromisoformat(window['end_date'])
        rate = Decimal(str(window['estimate_rate']))
        if start > end or not ZERO <= rate < 1:
            raise ValueError('日期或消费券预估比例不正确')
        if window.get('mode') not in ('full', 'normal'):
            raise ValueError('请选择全额承担或正常分摊')
        if any(start <= b and end >= a for a, b in intervals):
            raise ValueError('消费券规则日期不能重叠')
        intervals.append((start, end))


def load_evidence(db):
    """Use one settlement source per order, never add its mirrored Alipay flows."""
    grouped = defaultdict(list)
    for row in db.execute(select(OrderSettlement)).scalars():
        if row.order_no:
            grouped[row.order_no].append(row)
    result = {}
    for order_no, rows in grouped.items():
        # agent is the bank/aggregate export used by the current importer too.
        sources = {r.source for r in rows}
        source = next((s for s in ('alipay', 'agent', 'wechat') if s in sources), sorted(sources)[0])
        all_rows = rows
        rows = [r for r in rows if r.source == source]
        evidence = {'basic': ZERO, 'coupon': ZERO, 'merchant_coupon': ZERO,
                    'receipts': ZERO, 'has_basic': False, 'has_coupon': False,
                    'has_merchant_coupon': False, 'unknown_expense': ZERO,
                    'source': source, 'pay_nos': [],
                    'fingerprint': hashlib.sha256(json.dumps(sorted(
                        [(r.source, r.pay_no, str(r.income), str(r.expense), r.description or '', r.remark or '')
                         for r in all_rows]), ensure_ascii=False).encode()).hexdigest()}
        seen = set()
        for row in rows:
            if row.pay_no in seen:
                continue
            seen.add(row.pay_no)
            text = (row.description or '') + ' ' + (row.remark or '')
            net = money(row.expense) - money(row.income)
            if '消费券' in text or '平台出资合作费用' in text:
                component = 'merchant_coupon' if '商家出资' in text else 'coupon'
                evidence[component] += net
                evidence['has_' + component] = True
                evidence['pay_nos'].append(row.pay_no)
            elif any(s in text for s in ('软件服务费', '支付手续费', '技术服务费')):
                evidence['basic'] += net
                evidence['has_basic'] = True
                evidence['pay_nos'].append(row.pay_no)
            elif '货款收款' in text or row.entry_type == '交易收款':
                evidence['receipts'] += money(row.income) - money(row.expense)
            elif '退款' in text or '退款' in (row.entry_type or ''):
                evidence['receipts'] += money(row.income) - money(row.expense)
            elif money(row.expense) > 0 and not any(s in text for s in ('退款', '过户', '划转')):
                evidence['unknown_expense'] += money(row.expense)
        result[order_no] = evidence
    return result


def load_context(db):
    policy = latest_policy(db)
    if policy is None:
        return None
    validate_windows(policy.payload['windows'])
    coverage = {}
    for r in db.execute(select(TemporaryCampaignVersion).where(
            TemporaryCampaignVersion.kind == 'fee_coverage').order_by(TemporaryCampaignVersion.revision)).scalars():
        coverage[r.payload['order_no']] = r.payload
    return {'version_id': policy.id, 'windows': policy.payload['windows'],
            'evidence': load_evidence(db), 'coverage': coverage}


def window_for(order, context):
    if getattr(order, 'platform', '淘宝') not in ('淘宝', '天猫', 'taobao', 'tmall'):
        return None
    day = getattr(order, 'order_date', None)
    return next((w for w in context['windows'] if day and
                 date.fromisoformat(w['start_date']) <= day <= date.fromisoformat(w['end_date'])), None)


def breakdown(order, coef, context):
    state = getattr(order, 'platform_field_state', None) or {}
    if state.get('platform_fee_basis') == 'confirmed_amount' and order.platform_fee is not None:
        total = money(order.platform_fee)
        return {'total': total, 'actual': total, 'reserve': ZERO, 'basis': 'confirmed_amount',
                'policy_id': context['version_id'], 'unreceived': ZERO, 'issues': []}
    paid = max(ZERO, money(order.paid_amount))
    net_paid = max(ZERO, paid - money(getattr(order, 'refund_amount', None)))
    day = getattr(order, 'order_date', None)
    window = window_for(order, context)
    normal_rate = ZERO
    if day and day >= coef['activity_since'] and (not coef.get('activity_until') or day <= coef['activity_until']):
        normal_rate = coef['activity_rate']
    full = bool(window and window['mode'] == 'full')
    coupon_rate = Decimal(str(window['estimate_rate'])) if window else normal_rate
    estimated_basic = money(net_paid * coef['handling_rate'])
    estimated_coupon = money(net_paid * coupon_rate)
    evidence = context.get('evidence', {}).get(order.order_no, {})
    coverage = context.get('coverage', {}).get(order.order_no, {})
    complete = (coverage.get('complete') is True and bool(coverage.get('evidence_ref'))
                and coverage.get('fingerprint') == evidence.get('fingerprint')
                and evidence.get('unknown_expense', ZERO) == ZERO)
    actual_basic = money(evidence.get('basic'))
    # Normal periods retain the agreed merchant share. A gross clawback is not
    # proof that the merchant permanently bears the platform's funded share.
    actual_coupon = (money(evidence.get('coupon')) + money(evidence.get('merchant_coupon'))) if full else money(evidence.get('merchant_coupon'))
    has_coupon = (evidence.get('has_coupon', False) or evidence.get('has_merchant_coupon', False)) if full else evidence.get('has_merchant_coupon', False)
    has_basic = evidence.get('has_basic', False)
    basic = actual_basic if complete and has_basic else max(actual_basic, estimated_basic)
    coupon = actual_coupon if complete and has_coupon else max(actual_coupon, estimated_coupon)
    if complete and not has_basic:
        basic = ZERO
    if complete and not has_coupon:
        coupon = ZERO if full else estimated_coupon
    actual = (actual_basic if has_basic else ZERO) + (actual_coupon if has_coupon else ZERO)
    total = max(basic + coupon, actual + money(evidence.get('unknown_expense')))
    issues = []
    if not complete and total > actual:
        issues.append('账单未核齐，差额继续预留成本')
    if evidence.get('unknown_expense', ZERO) > ZERO:
        issues.append('另有扣款待分类')
    if coverage and not complete:
        issues.append('核齐后账单有变化，需重新确认')
    return {'total': money(total), 'actual': money(actual), 'reserve': money(total-actual),
            'basic': money(basic), 'coupon': money(coupon),
            'basis': 'full_coupon' if full else 'normal_share', 'policy_id': context['version_id'],
            'unreceived': max(ZERO, net_paid-money(evidence.get('receipts'))),
            'unknown_expense': money(evidence.get('unknown_expense')),
            'pay_nos': evidence.get('pay_nos', []), 'issues': issues}
