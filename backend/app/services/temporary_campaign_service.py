"""Temporary campaign overlays. Original SKU prices and financial facts are read-only."""
from __future__ import annotations
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import hashlib
import json
import uuid
from sqlalchemy import select
from app.models.temporary_campaign import TemporaryCampaignVersion as Version, TemporaryCampaignExecution as Execution
from app.models.pricing import PricingSku
from app.models.pricing_ext import PricingSkuPromo
from app.models.campaign import CampaignSkuSlot
from app.models.order import Order
from app.services import dated_coupon_cost, taobao_listing_guard_service as listing

CENT = Decimal('.01')
ROUNDINGS = {'floor_cent': ROUND_FLOOR, 'half_up_cent': ROUND_HALF_UP, 'ceil_cent': ROUND_CEILING, 'ceil_yuan': ROUND_CEILING}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def read_official_workbook(raw, filename):
    """Read official XLSX values only. Keep the uploaded bytes out of DB/logs."""
    from io import BytesIO
    from zipfile import ZipFile
    from openpyxl import load_workbook
    with ZipFile(BytesIO(raw)) as archive:
        if sum(i.file_size for i in archive.infolist()) > 60_000_000:
            raise ValueError('表格过大，请按活动拆分')
    wb = load_workbook(BytesIO(raw), read_only=True, data_only=True)
    result = []
    try:
        for ws in wb:
            ws.reset_dimensions()  # Official exports often advertise A1:T3 only.
            headers, item, name, status = None, None, None, None
            for number, values in enumerate(ws.values, 1):
                if number > 15000:
                    raise ValueError('表格超过15000行')
                if headers is None:
                    if '商品ID' in values and 'SKUID' in values and '活动价' in values:
                        headers = {str(v): i for i,v in enumerate(values) if v is not None}
                    continue
                def value(label):
                    index = headers.get(label)
                    return values[index] if index is not None and index < len(values) else None
                raw_item, sid = value('商品ID'), value('SKUID')
                if raw_item is not None:
                    item = str(raw_item).strip()
                    name = value('商品名称')
                    status = value('商品状态')
                if not item or not item.isdigit() or sid is None or not str(sid).strip().isdigit():
                    continue
                signup = value('活动价')
                row = {'item_id': item, 'sku_id': str(sid).strip(), 'product_name': name or '',
                       'spec': value('SKU名称') or '', 'signup_price': str(signup) if signup is not None else None,
                       'price_source': filename, 'source_sha256': hashlib.sha256(raw).hexdigest(),
                       'official_status': status or '', 'source_row': number}
                for label, key in [('最低标价','max_signup_price'), ('最低普惠券后价要求','max_final_price'),
                                   ('官方立减金额','official_discount')]:
                    v = value(label)
                    if v is not None and str(v).strip() not in ('','-','--'):
                        try:
                            row[key] = str(decimal(v))
                        except ArithmeticError:
                            raise ValueError(f'第{number}行{label}不是金额')
                result.append(row)
    finally:
        wb.close()
    if not result:
        raise ValueError('未读到官方商品ID、SKU ID和活动价，请选择本场已报名全量结果')
    grouped = {}
    for row in result:
        grouped.setdefault((row['item_id'],row['sku_id']), []).append(row)
    merged = []
    for rows in grouped.values():
        active = [r for r in rows if r['official_status'] in ('活动中','已发布设定','已生效','进行中')]
        candidates = active or rows
        row = dict(candidates[0], source_rows=[r['source_row'] for r in candidates])
        if len({r['signup_price'] for r in candidates}) > 1:
            row.update(signup_price=None, evidence_issue='同一SKU官方报名价存在冲突')
        for key in ('max_signup_price','max_final_price'):
            values = [decimal(r[key]) for r in candidates if r.get(key) is not None]
            if values:
                row[key] = str(min(values))
        merged.append(row)
    return merged


def decimal(value):
    v = Decimal(str(value))
    if not v.is_finite():
        raise ValueError('金额必须是有限数字')
    return v


def timestamp(value):
    v = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if v.tzinfo is None:
        raise ValueError('时间必须带时区')
    return v.astimezone(timezone.utc)


def latest(db, series):
    return db.execute(select(Version).where(Version.series == series).order_by(
        Version.revision.desc()).limit(1)).scalar_one_or_none()


def append(db, kind, series, payload, actor, previous_id=None):
    previous = latest(db, series)
    if previous and previous.kind != kind:
        raise ValueError('此编号已用于其他记录类型，请使用独立活动编号')
    if (previous.id if previous else None) != previous_id:
        raise ValueError('记录已更新，请刷新后再保存')
    record = Version(id=uuid.uuid4().hex, kind=kind, series=series,
        revision=(previous.revision+1 if previous else 1), payload=payload,
        fingerprint=digest(payload), created_by=actor)
    db.add(record)
    db.flush()
    return record


def serialize(record, detail=True):
    payload = dict(record.payload)
    if not detail:
        payload.pop('rows', None)
        payload.pop('erp_snapshot', None)
        payload.pop('platform_evidence', None)
    return {'id': record.id, 'kind': record.kind, 'series': record.series,
            'revision': record.revision, 'fingerprint': record.fingerprint,
            'created_at': record.created_at.isoformat() if record.created_at else None,
            'created_by': record.created_by, **payload}


def calculate_row(source, evidence, config):
    row = dict(source, status='blocked', issues=[], formula=f"原ERP目标价÷{config['divisor']}，向上取整到分",
               actual_signup_price=None, official_discount=None, new_single_discount=None,
               target_price=None, increase=None, execution_status='未执行')
    issues = row['issues']
    if evidence and evidence.get('evidence_issue'):
        issues.append(evidence['evidence_issue'])
    if source.get('listing_issue'):
        issues.append(source['listing_issue'])
    if not source.get('sku_code'):
        issues.append('缺精确商家编码')
    # Target can be recalculated independently of unknown platform signup price.
    if not source.get('custom') and source.get('original_target') is not None and decimal(source['original_target']) > 0:
        target = (decimal(source['original_target'])/decimal(config['divisor'])).quantize(CENT, rounding=ROUND_CEILING)
        row.update(target_price=str(target), increase=str(target-decimal(source['original_target'])))
    if not evidence or evidence.get('signup_price') is None:
        issues.append('缺本场实际报名价')
        return row
    signup = decimal(evidence['signup_price'])
    if signup <= 0 or signup != signup.quantize(CENT):
        raise ValueError('报名价必须是大于零的分位金额')
    unit = Decimal('1') if config['official_rounding'] == 'ceil_yuan' and signup >= 100 else CENT
    rounding = ROUND_HALF_UP if config['official_rounding'] == 'ceil_yuan' and signup < 100 else ROUNDINGS[config['official_rounding']]
    official = (signup * decimal(config['official_rate'])).quantize(unit, rounding=rounding)
    if evidence.get('official_discount') is not None:
        recorded = decimal(evidence['official_discount'])
        if recorded != official:
            issues.append('官方立减金额与本场取整规则不符')
    row.update(actual_signup_price=str(signup), official_discount=str(official),
               platform_evidence=dict(evidence))
    if source.get('custom'):
        row['formula'] = '定制独立底线；保持已报名价'
        floor = source.get('custom_floor')
        if floor is None:
            issues.append('缺定制首次原价及底线')
        elif evidence.get('current_single_discount') is None:
            issues.append('定制现有单品立减未核实')
        elif decimal(evidence['current_single_discount']) != 0:
            issues.append('定制已有优惠，需单独核对')
        elif signup-official < decimal(floor):
            issues.append('定制低于独立底线')
        else:
            row.update(target_price=str(signup-official), increase='0.00', new_single_discount='0.00')
    else:
        old = source.get('original_target')
        if old is None or decimal(old) <= 0:
            issues.append('缺原ERP目标价')
        else:
            target = (decimal(old)/decimal(config['divisor'])).quantize(CENT, rounding=ROUND_CEILING)
            discount = signup-official-target
            row.update(target_price=str(target), increase=str(target-decimal(old)), new_single_discount=str(discount))
            if discount < 0:
                issues.append('优惠空间不足')
            if evidence.get('max_final_price') is not None and target > decimal(evidence['max_final_price']):
                issues.append('超过平台到手价上限')
    if evidence.get('max_signup_price') is not None and signup > decimal(evidence['max_signup_price']):
        issues.append('超过平台报名价上限')
    row['status'] = 'blocked' if issues else 'calculated'
    return row


def prepare(db, config, platform_evidence, actor, previous_id=None):
    start, end = timestamp(config['start_at']), timestamp(config['end_at'])
    if end <= start:
        raise ValueError('结束时间必须晚于开始时间')
    if config['tier'] not in ('mid', 'big') or config['activation'] not in ('after_success', 'scheduled'):
        raise ValueError('活动类型或生效方式不正确')
    if config['official_rounding'] not in ROUNDINGS or not 0 <= decimal(config['official_rate']) < 1:
        raise ValueError('官方立减规则不正确')
    if not 0 < decimal(config['divisor']) <= 1:
        raise ValueError('调价除数必须大于零且不超过1')
    if not config.get('window_source'):
        raise ValueError('请记录活动日期依据')
    # Exact current ERP identities only; missing mappings remain visible.
    skus = {r.sku_code: r for r in db.execute(select(PricingSku)).scalars()}
    promos = {r.sku_code: r for r in db.execute(select(PricingSkuPromo)).scalars()}
    _, statuses, pairs, excluded, records = listing.snapshot(db)
    slots = {(r.taobao_item_id, r.taobao_sku_id): r for r in db.execute(select(CampaignSkuSlot)).scalars()}
    evidence = {}
    for r in platform_evidence:
        key = (str(r['item_id']), str(r['sku_id']))
        if key in evidence:
            raise ValueError('平台原件中商品和SKU重复')
        evidence[key] = r
    scope = set(evidence) if evidence else set(pairs)
    sources, rows = [], []
    for item, sid in sorted(scope):
        candidates = pairs.get((item, sid), set())
        ev = evidence.get((item, sid), {})
        code = next(iter(candidates)) if len(candidates) == 1 else None
        unresolved_identity = code is None
        # A supplied historic code is enough for a reference calculation, never
        # enough to approve this physical SKU. Keep the identity block explicit.
        if code is None and ev.get('sku_code') in skus:
            code = ev['sku_code']
        p, promo = skus.get(code), promos.get(code)
        # A supplied merchant code must agree with the current exact pair.
        reason = '商品与SKU对应不清' if p is None or unresolved_identity else ''
        if code and ev.get('sku_code') and ev['sku_code'] != code:
            reason = '平台编码与ERP不符'
        if p:
            reason = reason or {'product_offsale_or_status_unknown':'商品下架或状态未核实', 'sku_offsale':'规格已下架'}.get(
                listing.sku_block_reason(p, statuses.get(p.product_code), records), '')
        if sid in excluded:
            reason = '规格已下架'
        slot = slots.get((item, sid))
        floor = slot.custom_min_final_price if slot and slot.floor_evidence else None
        source = {'item_id': item, 'sku_id': sid, 'sku_code': code,
            'product_name': p.product_name if p else ev.get('product_name', ''),
            'spec': p.sku if p else ev.get('spec', ''),
            'original_target': str(getattr(promo, config['tier']+'_buyer_price')) if promo and getattr(promo, config['tier']+'_buyer_price') is not None else None,
            'daily_price': str(p.daily_price) if p and p.daily_price is not None else None,
            'custom': bool(p.is_custom_placeholder) if p else bool(ev.get('custom')),
            'custom_floor': str(floor) if floor is not None else None,
            'slot_id': slot.id if slot else None,
            'first_original_price': str(slot.baseline_daily_price) if slot and slot.baseline_daily_price is not None else None,
            'listing_issue': reason,
            'erp_updated_at': p.updated_at.isoformat() if p and p.updated_at else None,
            'sku_before': dict(item_id=item, sku_id=sid, sku_code=code),
            'sku_after': dict(item_id=item, sku_id=sid, sku_code=code)}
        sources.append(source)
        rows.append(calculate_row(source, ev, config))
    payload = {'config': config, 'erp_price_version': digest(sources),
        'erp_snapshot': sources, 'platform_evidence': platform_evidence,
        'rows': rows, 'summary': dict(Counter(r['status'] for r in rows)),
        'calculated_at': datetime.now(timezone.utc).isoformat(),
        'previous_id': previous_id, 'platform_operations': 0}
    return append(db, 'pricing', config['series'], payload, actor, previous_id)


def save_policy(db, windows, actor, previous_id=None):
    dated_coupon_cost.validate_windows(windows)
    return append(db, 'coupon_policy', 'merchant-coupon-policy',
        {'windows': windows, 'normal_rule': '窗口外沿用原财务费率', 'previous_id': previous_id}, actor, previous_id)


def confirm_fee_coverage(db, order_no, evidence_ref, actor, previous_id=None):
    order = db.execute(select(Order).where(Order.order_no == order_no)).scalar_one_or_none()
    if not order:
        raise ValueError('订单不存在')
    evidence = dated_coupon_cost.load_evidence(db).get(order_no)
    if not evidence or not evidence_ref.strip():
        raise ValueError('请先导入本单结算账单，并填写核齐依据')
    if evidence['unknown_expense'] > 0:
        raise ValueError('本单仍有未分类扣款，不能确认核齐')
    return append(db, 'fee_coverage', 'fee-coverage-'+order_no,
        {'order_no': order_no, 'complete': True, 'evidence_ref': evidence_ref,
         'fingerprint': evidence['fingerprint'], 'source': evidence['source'],
         'confirmed_at': datetime.now(timezone.utc).isoformat()}, actor, previous_id)


def discount_at(db, version_id, item_id, sku_id, when):
    """ERP generation/readback entry: confirmed overlay in window; normal thereafter.

    Pending target calculation stays in the version. This endpoint never claims
    an unexecuted price is live and never submits or restores a platform offer.
    """
    record = db.get(Version, version_id)
    if not record or record.kind != 'pricing':
        raise ValueError('调价版本不存在')
    row = next((r for r in record.payload['rows'] if (r['item_id'], r['sku_id']) == (item_id, sku_id)), None)
    if not row or row['status'] != 'calculated':
        raise ValueError('本规格尚未核准价格')
    config = record.payload['config']
    events = db.execute(select(Execution).where(Execution.version_id == version_id,
        Execution.item_id == item_id, Execution.sku_id == sku_id,
        Execution.status == 'success').order_by(Execution.effective_at.desc())).scalars().all()
    event = next((e for e in events if timestamp(when) >= (e.effective_at.replace(tzinfo=timezone.utc)
        if e.effective_at.tzinfo is None else e.effective_at)), None)
    active = event is not None and timestamp(when) < timestamp(config['end_at'])
    normal = decimal(row['original_target']) if row.get('original_target') and not row['custom'] else decimal(row['target_price'])
    # Historical in-window lookups use the frozen version. Future normal generation
    # reads current ERP target so a later normal price update is not overwritten.
    if timestamp(when) >= timestamp(config['end_at']) and not row['custom']:
        promo = db.execute(select(PricingSkuPromo).where(PricingSkuPromo.sku_code == row['sku_code'])).scalar_one_or_none()
        value = getattr(promo, config['tier']+'_buyer_price', None) if promo else None
        if value is None:
            raise ValueError('到期后正常ERP价格缺失，请补齐后生成')
        normal = decimal(value)
    target = effective_target(record, event, when, normal)
    signup, official = decimal(row['actual_signup_price']), decimal(row['official_discount'])
    if timestamp(when) >= timestamp(config['end_at']) and not row['custom']:
        sku = db.execute(select(PricingSku).where(PricingSku.sku_code == row['sku_code'])).scalar_one_or_none()
        if not sku or sku.daily_price is None:
            raise ValueError('到期后正常报名价缺失，请补齐后生成')
        signup = decimal(sku.daily_price)
        unit = Decimal('1') if config['official_rounding'] == 'ceil_yuan' and signup >= 100 else CENT
        rounding = ROUND_HALF_UP if config['official_rounding'] == 'ceil_yuan' and signup < 100 else ROUNDINGS[config['official_rounding']]
        official = (signup*decimal(config['official_rate'])).quantize(unit, rounding=rounding)
    discount = signup-official-target
    if discount < 0:
        raise ValueError('当前正常目标超过优惠空间，请单独处理')
    return {'version_id': version_id, 'item_id': item_id, 'sku_id': sku_id,
        'at': when, 'target_price': str(target), 'signup_price': str(signup),
        'official_discount': str(official), 'single_discount': str(discount),
        'basis': 'temporary_executed' if active else 'normal', 'platform_operations': 0}


def record_execution(db, version_id, data, actor):
    record = db.get(Version, version_id)
    if not record or record.kind != 'pricing':
        raise ValueError('调价版本不存在')
    previous = db.execute(select(Execution).where(Execution.request_id == data['request_id'])).scalar_one_or_none()
    if previous:
        if previous.version_id != version_id or digest(previous.payload) != digest(data):
            raise ValueError('同一回执编号内容不同')
        return previous
    row = next((r for r in record.payload['rows'] if r['item_id'] == data['item_id'] and r['sku_id'] == data['sku_id']), None)
    if not row:
        raise ValueError('SKU不在本调价版本内')
    effective = None
    if data['status'] == 'success':
        if row['status'] != 'calculated' or not data.get('evidence_ref'):
            raise ValueError('未通过计算或缺官方成功回执')
        if decimal(data['signup_price']) != decimal(row['actual_signup_price']) or decimal(data['single_discount']) != decimal(row['new_single_discount']):
            raise ValueError('实际价格与本版本不一致，请保留失败记录并重新计算')
        modified = timestamp(data['modified_at'])
        config = record.payload['config']
        effective = max(modified, timestamp(config['start_at']))
        if effective >= timestamp(config['end_at']):
            raise ValueError('活动已结束，不能登记为生效')
        if modified > datetime.now(timezone.utc):
            raise ValueError('不能登记尚未发生的成功操作')
    event = Execution(id=uuid.uuid4().hex, version_id=version_id,
        item_id=data['item_id'], sku_id=data['sku_id'], request_id=data['request_id'],
        status=data['status'], effective_at=effective, payload=data, created_by=actor)
    db.add(event)
    db.flush()
    return event


def effective_target(record, execution, order_time, normal_target):
    """Historical receipts stay usable after expiry; future orders use normal pricing."""
    when = timestamp(order_time)
    if not execution or execution.status != 'success' or not execution.effective_at:
        return normal_target
    start = execution.effective_at
    if start.tzinfo is None:  # SQLite test storage; production is timestamptz.
        start = start.replace(tzinfo=timezone.utc)
    if start <= when < timestamp(record.payload['config']['end_at']):
        row = next(r for r in record.payload['rows'] if (r['item_id'], r['sku_id']) == (execution.item_id, execution.sku_id))
        return decimal(row['target_price'])
    return normal_target


def recalculate_fees(db, actor, previous_id=None):
    from app.services import order_financials as finance
    coef = finance.load_coefficients(db)
    context = coef.get('dated_coupon_context')
    if not context:
        raise ValueError('请先保存消费券日期规则')
    legacy_coef = {k: v for k, v in coef.items() if k != 'dated_coupon_context'}
    rows = []
    for order in db.execute(select(Order).order_by(Order.id)).scalars():
        old = finance._base_platform_deduction(order, legacy_coef)  # compare coupon policies alone
        result = dated_coupon_cost.breakdown(order, coef, context)
        if not dated_coupon_cost.window_for(order, context):
            result = {'total': old, 'actual': None, 'reserve': None, 'unreceived': None,
                      'basis': 'normal_unchanged', 'policy_id': context['version_id'], 'issues': ['沿用原财务规则']}
        rows.append({'order_id': order.id, 'order_no': order.order_no,
            'order_date': str(order.order_date) if order.order_date else None,
            'old_platform_cost': str(old), 'new_platform_cost': str(result['total']),
            'profit_change': str(old-result['total']),
            'detail': json.loads(canonical(result))})
    payload = {'policy_id': context['version_id'], 'rows': rows,
        'summary': {'orders': len(rows), 'changed': sum(r['old_platform_cost'] != r['new_platform_cost'] for r in rows),
                    'profit_change': str(sum((decimal(r['profit_change']) for r in rows), Decimal(0)))},
        'old_order_fields_preserved': True, 'previous_id': previous_id}
    return append(db, 'fee_calculation', 'temporary-coupon-calculation', payload, actor, previous_id)
