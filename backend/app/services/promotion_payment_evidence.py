"""One-to-one check of Wanxiangtai deposits. Never posts a marketing expense."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy import select, func
from app.models.finance import AlipayFlow
from app.models.marketing import PromotionFlow


def balance_return(row):
    return row.flow_type == "退余额" or any(
        s in (row.remark or "") for s in ("退余额", "退回余额"))


def recharge(row):
    return not balance_return(row) and (row.flow_type == "充值" or
        (row.flow_type == "收入" and any(s in (row.remark or "")
                                     for s in ("在线充值", "自动充值", "扫码充值"))))


def _key(flow):
    no = (flow.transaction_no or "").strip()
    t = flow.transaction_time
    note = flow.remark or ""
    if (not no or no != flow.transaction_no or not t or not flow.amount
            or flow.reconciliation_status in {"ignored", "opening_balance"}
            or flow.reconciliation_type not in {None, "promotion"}
            or flow.counterparty != "杭州阿里妈妈软件服务有限公司"
            or "万相台" not in note or "交易关闭" in note):
        return None
    day = t.astimezone(ZoneInfo("Asia/Shanghai")).date() if t.tzinfo else t.date()
    # Some legacy phone imports display the following morning (+8h). The
    # Alipay transaction number carries the original business date. Never
    # expand the window to neighbouring days for other deposits.
    if not no.isdigit() or len(no) < 20:
        return None
    if no[:8] != day.strftime("%Y%m%d"):
        from datetime import timedelta
        if (flow.account != "主力号" or flow.transaction_type != "日用百货"
                or no[:8] != (day - timedelta(days=1)).strftime("%Y%m%d")
                or (t.astimezone(ZoneInfo("Asia/Shanghai")) if t.tzinfo else t).hour >= 8):
            return None
    if flow.amount < 0 and "充值" in note and "退" not in note and "退" not in (flow.transaction_type or ""):
        return no[:8], -flow.amount, "充值"
    if flow.amount > 0 and "退" in (flow.transaction_type or "") and "退" in note:
        return no[:8], flow.amount, "退余额"
    return None


@dataclass
class Check:
    row: PromotionFlow
    candidate: AlipayFlow | None
    reason: str
    filled: bool = False

    @property
    def verified(self):
        return self.candidate is not None and self.row.alipay_flow_no == self.candidate.transaction_no


def review(db, *, fill=False, correct_return_type=False):
    """Check across all dates before filtering reports. Never overwrite an existing link."""
    from app.services.expense_flow_match_service import _referenced_flow_nos
    query = select(PromotionFlow).order_by(PromotionFlow.id)
    if fill:
        db.flush()
        query = query.with_for_update().execution_options(populate_existing=True)
    rows = db.scalars(query).all()
    used = _referenced_flow_nos(db, exclude_promotion=True)
    existing = Counter(r.alipay_flow_no for r in rows if r.alipay_flow_no)
    tx_counts = dict(db.execute(select(AlipayFlow.transaction_no, func.count())
                               .group_by(AlipayFlow.transaction_no)).all())
    flows = defaultdict(list)
    for f in db.scalars(select(AlipayFlow).where(AlipayFlow.remark.like("%万相台%"))):
        key = _key(f)
        if key:
            flows[key].append(f)
    requests = defaultdict(list)
    for r in rows:
        if r.flow_type == "充值" and balance_return(r) and correct_return_type:
            r.flow_type = "退余额"
        if not recharge(r) and r.flow_type != "退余额":
            continue
        key = (r.transaction_date.strftime("%Y%m%d") if r.transaction_date else "",
               r.amount, "充值" if recharge(r) else "退余额")
        requests[key].append(r)
    out = {}
    for key, records in requests.items():
        for r in records:
            matches = flows[key]
            candidate = None
            filled = False
            if r.alipay_flow_no and existing[r.alipay_flow_no] > 1:
                reason = "登记流水号重复，须核原件"
                if len(matches) == len(records) == 1:
                    no = matches[0].transaction_no
                    if tx_counts[no] == 1 and no not in used and not existing[no]:
                        candidate = matches[0]
            elif not matches:
                reason = "缺同日同额的万相台支付宝原流水"
            elif len(matches) != 1 or len(records) != 1:
                reason = "同日同额有多笔，无法唯一对应"
            else:
                no = matches[0].transaction_no
                if (tx_counts[no] != 1 or no in used or
                        existing[no] > int(no == r.alipay_flow_no)):
                    reason = "原流水重复或已被占用"
                else:
                    candidate = matches[0]
                    if fill and not (r.alipay_flow_no or "").strip():
                        r.alipay_flow_no = no
                        filled = True
                    reason = "" if no == r.alipay_flow_no else "充值与付款流水号不一致"
            out[r.id] = Check(r, candidate, reason, filled)
    if fill:
        db.flush()
    return out
