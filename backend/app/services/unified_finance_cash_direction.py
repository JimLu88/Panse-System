"""Original phone-bill evidence corrects cash direction, never posts a second fee."""
import re
from collections import Counter
from datetime import datetime, timezone, timedelta

from app.services.unified_finance_pricing import money_cents


def repayment_corrections(tables, evidence):
    if evidence is None:
        return {}, []
    if evidence.get('schema') != 'panse.phone-repayment-evidence.v1':
        raise ValueError('invalid_phone_repayment_evidence')
    documents = evidence.get('documents', {})
    rows = evidence.get('rows', [])
    flows = {str(r['id']): r for r in tables.get('alipay_flows', [])}
    counts = Counter((r.get('account'), r.get('transaction_no')) for r in flows.values())
    corrections, gaps, seen = {}, [], set()
    for entry in rows:
        key = str(entry['flow_id'])
        if key in seen:
            raise ValueError('duplicate_phone_repayment_evidence')
        seen.add(key)
        original = entry['original']
        digest = entry.get('document_sha256', '')
        if not re.fullmatch('[a-f0-9]{64}', digest) or digest not in documents:
            raise ValueError('missing_phone_repayment_original_document')
        if (original.get('交易分类') != '信用借还' or original.get('商品说明') != '信用卡还款'
                or original.get('收/支') != '不计收支' or original.get('收/付款方式') != '账户余额'
                or original.get('交易状态') != '还款成功'):
            raise ValueError('unsupported_phone_repayment_direction')
        amount = money_cents(original.get('金额'))
        if amount is None or amount <= 0:
            raise ValueError('invalid_phone_repayment_amount')
        row = flows.get(key)
        try:
            saved = money_cents(row.get('amount')) if row else None
            recorded = datetime.fromisoformat(str(row.get('transaction_time'))) if row else None
            if recorded and recorded.tzinfo:
                recorded = recorded.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
            same_time = recorded == datetime.fromisoformat(original['交易时间'])
        except (ValueError, TypeError):
            saved, same_time = None, False
        if (not row or row.get('account') != entry.get('account')
                or row.get('transaction_no') != original.get('交易订单号')
                or counts[(row.get('account'), row.get('transaction_no'))] != 1
                or saved not in (amount, -amount) or not same_time
                or row.get('balance') is not None
                or row.get('reconciliation_type') not in ('pending_review', 'other', 'personal', 'credit_repayment', None, '')
                or row.get('platform_order_no') or row.get('related_order_no')):
            gaps.append(key)
            continue
        corrections[key] = {'amount_cents': -amount, 'source_category': 'credit_repayment',
            'original_amount_cents': saved, 'document_sha256': digest,
            'transaction_no': original['交易订单号'],
            'reason': '手机原账单：账户余额还信用卡，资金流出；偿还本金不重复计经营费用'}
    return corrections, gaps
