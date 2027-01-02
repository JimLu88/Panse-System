"""Feishu signed cash ledger and period reconciliation. No settlement writes."""
from collections import defaultdict

LEDGER = "calculation_16"
BRIDGE = "calculation_17"
COLUMNS = {"流入":"inflow_cents", "流出":"outflow_cents", "流水净增":"movement_cents",
           "内部划转净额":"transfer_net_cents", "扣除划转后":"external_candidate_cents",
           "账面利润":"profit_cents", "现金与利润差额":"timing_difference_cents"}


def statement_ledger(snapshot,ds):
    """Match statement facts, never infer a closed payment from text or amount alone."""
    from collections import Counter
    from app.services.unified_finance_period_control import digest
    from app.services.unified_finance_pricing import money_cents
    originals=defaultdict(set)
    for doc in (snapshot.get("account_control_evidence") or {}).get("documents",[]):
        if doc.get("basis")!="transaction_statistics" or not doc.get("ok"):
            continue
        if doc.get("evidence_hash")!=digest({k:v for k,v in doc.items() if k!="evidence_hash"}):
            raise ValueError("资金原件校验失败")
        for r in doc["rows"]:
            if r.get("transaction_no"):
                originals[("account:"+doc["account"],r["transaction_no"])].add((
                    r.get("timestamp"),r.get("original_amount_cents"),r.get("status"),
                    r.get("direction"),r.get("fund_status"),r.get("refund_cents")))
    phone=snapshot.get("cash_direction_evidence") or {}
    for r in phone.get("closed_phone_rows",[]):
        if phone["documents"].get(r["document_sha256"],{}).get("verified_original") is not True:
            raise ValueError("缺少手机账单来源")
        if r["交易状态"]!="交易关闭" or r["收/支"]!="不计收支" or r["收/付款方式"]:
            raise ValueError("手机账单有资金变动可能")
        stamp=r["交易时间"].replace(" ","T")+"+08:00"
        if "legacy_match" in r:
            # A retained import batch stored local time as UTC. No general time tolerance.
            from datetime import datetime,timedelta
            proof=r["legacy_match"]
            matches=[i for i in snapshot["tables"]["alipay_flows"] if i.get("id")==proof["id"]]
            if len(matches)!=1:
                raise ValueError("旧导入流水来源缺失")
            raw=matches[0]
            saved=raw["transaction_time"]
            if (digest([raw.get(k) for k in ("id","transaction_no","account","amount","counterparty",
                                              "created_at","transaction_time")])!=proof["source_hash"]
                    or raw.get("account")!=r["account"] or raw.get("transaction_no")!=r["交易订单号"]
                    or datetime.fromisoformat(stamp)+timedelta(hours=8)!=datetime.fromisoformat(saved)
                    or stamp[:10]!=saved[:10]):
                raise ValueError("旧导入流水来源变化")
            stamp=saved
        originals[("account:"+r["account"],r["交易订单号"])].add((
            stamp,money_cents(r["金额"]),r["交易状态"],r["收/支"],"",0))
    counts=Counter((e["account_id"],e.get("transaction_no")) for e in ds["cash_events"])
    times=_timestamps(snapshot,ds)
    result=[]
    for e in ds["cash_events"]:
        key=e["account_id"],e.get("transaction_no")
        candidates=originals.get(key,set())
        status=flow=fund=""
        if key[1] and len(candidates)==counts[key]==1 and times[e["id"]]:
            stamp,amount,st,direction,fund_status,refund=next(iter(candidates))
            if (amount==abs(e["amount_cents"]) and _time(stamp,e["date"])==times[e["id"]]
                    and type(refund) is int and refund==0):
                status,flow,fund=st or "",direction or "",fund_status or ""
        excluded=(status=="交易关闭" and flow=="不计收支" and not fund or
                  status=="已申请代付" and flow=="支出" and fund=="待支出")
        result.append(dict(id=e["id"],account_id=e["account_id"],date=e["date"],month=e["date"][:7],
            kind=e["kind"],statement_status=status,direction=flow,fund=fund,raw_cents=e["amount_cents"],
            amount_cents=0 if excluded else e["amount_cents"],
            treatment="无已发生收支，原记录保留" if excluded else "按原流水核对"))
    return result


def match_unposted(snapshot):
    """Exclude only unique, authenticated non-movements from payment candidates.

    Work on the private calculation copy. A conflicting paid allocation must
    stop the calculation instead of silently hiding a cost or a payment.
    """
    norm = snapshot.get("normalized", {})
    if not isinstance(norm, dict) or "master_controls" not in norm:
        return set()
    ledger = statement_ledger(snapshot, {"cash_events": norm.get("cash_events", [])})
    blocked = {r["id"] for r in ledger if r["raw_cents"] and not r["amount_cents"]}
    if not blocked:
        return blocked
    candidates = norm.get("period_expense_candidates", [])
    used = {r.get("cash_event_id") for r in norm.get("payments", [])}
    used.update(ref for r in norm.get("payments", []) for ref in r.get("refund_cash_event_ids", []))
    used.update(ref for r in norm.get("budgets", []) for ref in r.get("fund_cash_event_ids", []))
    used.update(r.get("cash_event_id") for r in candidates if r.get("deduplication_confirmed"))
    used.update((r.get("source_basis") or {}).get("payment_cash_id") for r in norm.get("components", []))
    if used & blocked:
        raise ValueError("原件无收支却已关联付款，停止核销")
    if "period_expense_candidates" in norm:
        norm["period_expense_candidates"] = [r for r in candidates if r.get("cash_event_id") not in blocked]
    if "gaps" in norm:
        stale = {"expense_allocation_required:" + ref for ref in blocked}
        norm["gaps"] = [r for r in norm["gaps"] if r.get("id") not in stale]
    return blocked


def reconcile(datasets):
    """Independent comparator. Never claim the residual represents income."""
    events = defaultdict(list)
    checks = defaultdict(list)
    order_months = datasets.get("historical_months",datasets["months"])
    seen = set()
    for e in datasets.get("cash_ledger",datasets["cash_events"]):
        if e["id"] in seen or type(e["amount_cents"]) is not int:
            raise ValueError("重复流水或金额无效")
        seen.add(e["id"])
        events[e["date"][:7]].append(e)
    for c in datasets.get("account_controls", []):
        checks[c["month"]].append(c)
    by_month = {r["month"]:r for r in order_months}
    rows = []
    for m in sorted(set(events)|set(by_month)):
        items = events[m]
        controls = checks[m]
        mapped = {c["account"] for c in controls if c.get("verification_status")=="verified"}
        accounts = {e["account_id"].removeprefix("account:") for e in items}
        covered = bool(controls) and all(c.get("verification_status")=="verified" for c in controls) and accounts<=mapped
        available = bool(items) or covered
        incoming = sum(max(0,e["amount_cents"]) for e in items)
        outgoing = sum(max(0,-e["amount_cents"]) for e in items)
        internal = sum(e["amount_cents"] for e in items if e["kind"]=="internal_transfer")
        profit = by_month.get(m,{}).get("profit_cents")
        external = incoming-outgoing-internal
        message = "待核账户原件和划转对端" if not covered else "流水已对原件，仍需核跨期与非经营往来"
        if profit is None:
            message += "，利润待核"
        if not available:
            message = "未取得完整当月流水，不能按零处理"
        rows.append(dict(id=m,month=m,record_count=len(items),treatment=message,
            inflow_cents=incoming if available else None,outflow_cents=outgoing if available else None,
            movement_cents=incoming-outgoing if available else None,
            transfer_net_cents=internal if available else None,
            external_candidate_cents=external if available else None,profit_cents=profit,
            timing_difference_cents=external-profit if available and profit is not None else None))
    return rows


BALANCE = "calculation_19"
BAL_FIELDS = {"起点余额":"opening_cents","终点余额":"closing_cents","余额变动":"change_cents",
              "期间流水净额":"net_cents","余额核对差额":"gap_cents"}


def _time(value,day):
    from datetime import datetime,timezone,timedelta
    try:
        if len(str(value))<19:
            return None
        stamp=datetime.fromisoformat(str(value))
        if stamp.tzinfo is None:
            return None
        text=stamp.astimezone(timezone(timedelta(hours=8))).isoformat(timespec="seconds")[:19]
        return text if text[:10]==day else None
    except (TypeError,ValueError):
        return None


def _timestamps(snapshot, ds):
    raw={"alipay:"+str(i["id"]):i.get("transaction_time") for i in
         snapshot.get("tables",{}).get("alipay_flows",[]) if "id" in i}
    # Dates and balance cutoffs must use the same validated original time.
    from app.services.unified_finance_cash_direction import phone_time_facts
    phone = {f"alipay:{k}": v for k, v in phone_time_facts(
        snapshot.get("tables", {}), snapshot.get("cash_direction_evidence")).items()}
    for e in ds["cash_events"]:
        basis = e.get("date_basis") or {}
        key = e["id"]
        if key in phone or basis.get("scope") == "verified_phone_beijing_time":
            if (phone.get(key) != basis
                    or basis["transaction_time"] != e["date"] or e.get("direction_basis")):
                raise ValueError("phone_time_bridge_conflict")
            raw[key] = basis["original_timestamp"]
        proof = e.get("direction_basis") or {}
        if proof.get("basis") == "balance_withdrawal":
            raw[e["id"]] = proof["transaction_time"]
    return {e["id"]:_time(raw.get(e["id"]),e["date"]) for e in ds["cash_events"]}


def _number(text):
    return int(text.translate(str.maketrans("","","-T:")))


def compare_balances(snapshot,ds):
    """Use same-day automatic observation times only as a diagnostic. Never close a period."""
    from itertools import pairwise
    raw={"account_balances:"+str(i["id"]):i for i in
         snapshot.get("tables",{}).get("account_balances",[]) if "id" in i}
    groups=defaultdict(list)
    times=_timestamps(snapshot,ds)
    for anchor in snapshot["normalized"].get("balance_sources",[]):
        source=raw.get(anchor["id"],{})
        stamp=_time(source.get("updated_at"),anchor.get("as_of"))
        if not stamp or type(anchor.get("balance_cents")) is not int:
            continue
        if not str(source.get("remark") or "").startswith(("支付宝API精确取数","OCR自动读数")):
            continue
        if stamp[:10]>str(snapshot.get("as_of","9999-12-31"))[:10]:
            continue
        groups[anchor["account_id"]].append((stamp,anchor))
    rows=[]
    for account,points in sorted(groups.items()):
        events=[e for e in ds.get("cash_ledger",ds["cash_events"]) if e["account_id"]==account]
        for (start,a),(end,b) in pairwise(sorted(points,key=lambda p:p[0])):
            if end<=start:
                continue
            missing=any((not times[e["id"]] and e["date"] in (start[:10],end[:10])) or
                        times[e["id"]] in (start,end) for e in events)
            movements=[e["amount_cents"] for e in events if start<(times[e["id"]] or e["date"]+"T12:00:00")<=end]
            net=sum(movements) if movements and not missing else None
            change=b["balance_cents"]-a["balance_cents"]
            gap=None if net is None else change-net
            rows.append(dict(id=a["id"]+"~"+b["id"],account=account,month=end[:7],start=start,end=end,
                opening_cents=a["balance_cents"],closing_cents=b["balance_cents"],change_cents=change,
                net_cents=net,gap_cents=gap,treatment="边界时刻不清" if missing else "缺期间流水" if net is None
                else "取数时点相符，仍需原件" if not gap else "差额待查，不计损益"))
    from app.services.promotion_statement import CHECK_ACCOUNT, windows
    tables = snapshot.get("tables", {})
    periods = windows(snapshot.get("promotion_statement_evidence", {}),
                      tables.get("account_balances", []), tables.get("promotion_flows", []))
    for day, posted in periods.items():
        if day > str(snapshot.get("as_of", ""))[:10]:
            continue
        start, end = posted["start"], posted["end"]
        net = sum(e["delta"] for e in posted["lines"])
        change = end["balance"] - start["balance"]
        rows.append(dict(id=f"wxt-book:{start['id']}~{end['id']}",account=CHECK_ACCOUNT,
            month=day[:7], start=start["ts"].replace(" ","T"), end=end["ts"].replace(" ","T"),
            opening_cents=start["balance"], closing_cents=end["balance"], change_cents=change,
            net_cents=net, gap_cents=change-net, treatment="万相台账单已记账余额，不代表实时可用",
            statement_lines=[{k:e[k] for k in ("id","ts","op","delta","archive")} for e in posted["lines"]]))
    return rows


def _wallet_rows(ds):
    from app.services.promotion_statement import CHECK_ACCOUNT
    seen = set()
    for interval in ds.get("balance_checks", []):
        if interval.get("account") != CHECK_ACCOUNT:
            continue
        for line in interval["statement_lines"]:
            if line["id"] in seen:
                raise ValueError("overlapping_promotion_balance_window")
            seen.add(line["id"])
            yield "wxt-book:"+str(line["id"]), line


def inputs(calc,result,snapshot=None):

    ds=result["datasets"]
    times=_timestamps(snapshot or {},ds)
    intervals=[]
    for item in ds.get("balance_checks",[]):
        row=calc.base_row(item)
        row.update({"账户":item["account"],"起点":item["start"],"终点":item["end"],"核对状态":item["treatment"],
                    "起点时码":_number(item["start"]),"终点时码":_number(item["end"]),
                    "期初分":item["opening_cents"],"期末分":item["closing_cents"],"可比":int(item["net_cents"] is not None)})
        intervals.append(row)
    ledger=[]
    rent={r['id']:r['annual_rent_id'] for r in result.get('formula_inputs',{}).get('cash_events',[]) if r.get('annual_rent_id')}
    basis={r["id"]:r.get("direction_basis") or {} for r in ds.get("cash_events",[])}
    for e in ds.get("cash_ledger",ds.get("cash_events",[])):
        proof=basis.get(e["id"],{})
        source = ("余额差" if "opening_cents" in proof else
                  "划转收款" if proof.get("basis") == "statement_transfer_credit" else
                  "余额提现" if proof.get("basis") == "balance_withdrawal" else
                  "还款" if proof.get("source_category") == "credit_repayment" else "原账单")
        row=calc.base_row(dict(id=e["id"],month=e["date"][:7]))
        row.update({"内容/订单":e["id"], "日期":e["date"],"账户":e["account_id"],
                    "年租核销组":rent.get(e["id"],""),
                    "流水编号":e["id"],"收支类型":"内部划转" if e.get("kind")=="internal_transfer" else "其他流水",
                    "原件状态":e.get("statement_status",""),"资金状态":e.get("fund",""),"收支方向":e.get("direction",""),
                    "原件依据":source,"前笔余额分":proof.get("opening_cents",0),"本笔余额分":proof.get("closing_cents",0),
                    "原流水分":proof.get("original_amount_cents",e.get("raw_cents",e["amount_cents"])),"流水时码":_number(times[e["id"]] or e["date"]+"T12:00:00")})
        ledger.append(row)
    from app.services.promotion_statement import CHECK_ACCOUNT
    for ident, line in _wallet_rows(ds):
        # Cross-account cash totals join by YYYY-MM. These are restricted-wallet
        # controls only, never a second cash receipt, payment, or revenue line.
        row=calc.base_row(dict(id=ident,month="专户核对"))
        row.update({"内容/订单":f"万相台{line['op']} 原件#{line['archive']}","日期":line["ts"][:10],
                    "账户":CHECK_ACCOUNT,"流水编号":ident,"收支类型":"仅核推广专户",
                    "原件状态":"已记账","资金状态":"","收支方向":"收入" if line["delta"]>0 else "支出",
                    "原件依据":"万相台记账","前笔余额分":0,"本笔余额分":0,"原流水分":line["delta"],
                    "流水时码":_number(line["ts"].replace(" ","T"))})
        ledger.append(row)
    summary=[]
    for r in ds.get("cash_bridge",[]):
        row=calc.base_row(r)
        row.update({"核对状态":r["treatment"],"利润可核":int(r["profit_cents"] is not None),
                    "有流水依据":int(r["movement_cents"] is not None)})
        summary.append(row)
    inventory=[]
    for dataset,kind,col in (("inventory_positions","余额","value_cents"),("inventory_order_costs","领用","cost_cents")):
        for r in ds.get(dataset,[]):
            row=calc.base_row({"id":kind+":"+r["id"],"order_id":r["id"] if kind=="领用" else ""})
            row.update({"类别":kind,"库存组":r["id"] if kind=="余额" else "","有依据":int(r[col] is not None)})
            inventory.append(row)
    return {BALANCE:intervals,LEDGER:ledger, BRIDGE:summary,"calculation_18":inventory}


def install(calc):
    t="calculation_18"
    if "calculation_09" in getattr(calc.client,"state",{}).get("tables",{}):
        if "核算成本分" not in calc.prepare_fields("calculation_09"):
            from app.services.unified_finance_inventory import install_inventory_formulas
            install_inventory_formulas(calc)
    def inventory_sum(col,op):
        return calc.filtered("calculation_09","核算成本分",t,[("批次","批次"),(col,col)],
            extra=[calc.ref("calculation_09","业务类型",True)+op+'"asset"'])
    calc.formula(t,"库存核算金额", f'IF({calc.ref(t,"有依据")}=1,IF({calc.ref(t,"类别")}="余额",'
                 +inventory_sum("库存组","=")+','+inventory_sum("订单编号","!=")+')/100,"待核金额")')
    k=LEDGER
    basis,prior,current,raw=[calc.ref(k,col) for col in ("原件依据","前笔余额分","本笔余额分","原流水分")]
    signed=calc.formula(k,"有符号分",f'IF({basis}="余额差",{current}-{prior},IF(OR({basis}="还款",{basis}="余额提现"),0-ABS({raw}),IF({basis}="划转收款",ABS({raw}),{raw})))')
    st,flow,fund=[calc.ref(k,col) for col in ("原件状态","收支方向","资金状态")]
    signed=calc.formula(k,"实动分",f'IF(OR(AND({st}="交易关闭",{flow}="不计收支",{fund}=""),AND({st}="已申请代付",{flow}="支出",{fund}="待支出")),0,{signed})')
    calc.formula(k,"收支金额",f'{signed}/100')
    for label,expr in (("流入",f'MAX(0,{signed})'),("流出",f'MAX(0,0-{signed})'),
                       ("内部划转净额",f'IF({calc.ref(k,"收支类型")}="内部划转",{signed},0)')):
        calc.formula(k,label+"分",expr)
    t=BALANCE
    def r(name):
        return calc.ref(t,name)
    stamp=calc.ref(k,"流水时码",True)
    subtotal=calc.filtered(k,"实动分",t,[("批次","批次"),("账户","账户")],
                         extra=[stamp+">"+r("起点时码"),stamp+"<="+r("终点时码")])
    calc.formula(t,"起点余额",r("期初分")+"/100")
    calc.formula(t,"终点余额",r("期末分")+"/100")
    change=calc.formula(t,"变化分",r("期末分")+"-"+r("期初分"))
    calc.formula(t,"余额变动",change+"/100")
    net=calc.formula(t,"合计分",subtotal)
    calc.formula(t,"期间流水净额",f'IF({r("可比")}=1,{net}/100,"待核金额")')
    calc.formula(t,"余额核对差额",f'IF({r("可比")}=1,({change}-{net})/100,"待核金额")')
    key=BRIDGE
    def ref(name):
        return calc.ref(key,name)
    def agg(table,label,method="SUM"):
        return calc.filtered(table,label,key,[("批次","批次"),("月份","月份")],function=method)
    calc.formula(key,"流水笔数",agg(k,"记录编号","COUNTA"))
    for label in ("流入","流出","内部划转净额"):
        calc.formula(key,label+"分",agg(k,label+"分"))
    movement=calc.formula(key,"流水净增分",ref("流入分")+"-"+ref("流出分"))
    external=calc.formula(key,"扣除划转后分",movement+"-"+ref("内部划转净额分"))
    profit=calc.formula(key,"账面利润分",agg("calculation_04","利润分"))
    calc.formula(key,"现金与利润差额分",external+"-"+profit)
    for label in COLUMNS:
        active = f'{ref("有流水依据")}=1'
        if label=="账面利润":
            active=f'{ref("利润可核")}=1'
        elif label=="现金与利润差额":
            active=f'AND({active},{ref("利润可核")}=1)'
        calc.formula(key,label,f'IF({active},{ref(label+"分")}/100,"待核金额")')


def expected(calc,result):
    ds=result["datasets"]
    inventory={f"{calc.batch}:{kind}:{r['id']}":{"库存核算金额":r[col]}
               for dataset,kind,col in (("inventory_positions","余额","value_cents"),("inventory_order_costs","领用","cost_cents"))
               for r in ds.get(dataset,[])}
    actual={e["id"]:e["amount_cents"] for e in ds.get("cash_ledger",[])}
    expected_rows = {BALANCE:{f"{calc.batch}:{r['id']}":{label:r[col] for label,col in BAL_FIELDS.items()}
                     for r in ds.get("balance_checks",[])},
            "calculation_18":inventory,LEDGER:{f"{calc.batch}:{e['id']}":{"收支金额":actual.get(e["id"],e["amount_cents"]),"有符号分":e["amount_cents"],"实动分":actual.get(e["id"],e["amount_cents"])}
                    for e in ds.get("cash_events",[])},
            BRIDGE:{f"{calc.batch}:{r['id']}":{**{label:r[col] for label,col in COLUMNS.items()},
                                               "流水笔数":r["record_count"]} for r in ds.get("cash_bridge",[])}}
    for ident,line in _wallet_rows(ds):
        expected_rows[LEDGER][f"{calc.batch}:{ident}"] = {
            label:line["delta"] for label in ("收支金额","有符号分","实动分")}
    return expected_rows


# Formula column -> archive field. Only explicitly paired, observed values may reach the UI.
RETURNS = {
    "balance_checks":(BALANCE,"",{v:k for k,v in BAL_FIELDS.items()}),
    "inventory_positions":("calculation_18","余额:",{"value_cents":"库存核算金额"}),
    "inventory_order_costs":("calculation_18","领用:",{"cost_cents":"库存核算金额"}),
    "price_calculations":("calculation_07","",{"amount_cents":"核算分"}),
    "accounts":("calculation_05", "", {"balance_cents":"核对余额分","available_cents":"快照可用分"}),
    "cashflow":("calculation_06","",{"available_cents":"可用合计分","receivable_cents":"待收合计分",
        "outstanding_cents":"待付合计分","refund_due_cents":"待退合计分","net_future_cents":"净后续流水分",
        "remaining_cash_cents":"剩余流水分","forecast_cents":"剩余流水分"}),
    "cash_ledger":(LEDGER,"",{"amount_cents":"实动分","raw_cents":"有符号分"}),
    "cash_events":(LEDGER,"",{"amount_cents":"有符号分"}),
    "cash_treatment":(LEDGER,"",{"amount_cents":"实动分"}),
    "cash_bridge":(BRIDGE,"",{**{v:k for k,v in COLUMNS.items()},"record_count":"流水笔数"}),
    "obligations":("calculation_06","obligation:",{"cost_cents":"核算费用分","paid_cents":"核算实付分",
        "outstanding_cents":"核算待付分"}),
    "receivables":("calculation_06","receivable:",{"receivable_cents":"核算待收分","refund_due_cents":"核算待退分"}),
    "budgets":("calculation_08","",{"funded_cents":"核算预算分","used_cents":"核算发放分",
        "refunded_cents":"核算退回分","asset_cents":"预算资产分","reserve_cents":"预算资产分","cost_cents":"预算费用分"}),
    "category_months":("calculation_10","",{"estimate_cents":"原预估分","actual_cents":"实际费用分",
        "replaced_estimate_cents":"替换预估分","cost_cents":"应扣费用分","pending_cents":"待核销分","exposure_cents":"风险上限分"}),
    "cost_coverage":("coverage_","",{"estimate_cents":"原预估","actual_cents":"实际费用",
        "replaced_estimate_cents":"已替换预估","cost_cents":"最终扣费"}),
    "pending_clearings":("foundation_25","",{"pending_cents":"待核金额"}),
    "return_disposals":("calculation_12","return_disposals:",{"net_body_loss_cents":"应计商品本体净损分",
        "total_loss_cents":"本单退货总计损分","saved_cents":"处置节省冲回分"}),
    "purchase_cost_allocations":("calculation_11","",{"amount_cents":"本期分摊总额"}),
}
RETURNS["components"]=("calculation_06","obligation:",{**RETURNS["obligations"][2],
    "actual_cents":"已入实账分","reserve_cents":"未覆盖预留分"})


def readback(observed, ds, prefix):
    packed = {}
    for dataset,(table,stem,mapping) in RETURNS.items():
        if dataset not in ds:
            continue
        values = {}
        for r in ds[dataset]:
            identity = str(r["id"])
            physical = table + r["group"] if table == "coverage_" else table
            record = observed[physical][str(prefix)+":"+stem+identity]
            if identity in values:
                raise ValueError("重复回传编号："+dataset)
            remote = {key:record[field] for key,field in mapping.items()}
            if dataset=="purchase_cost_allocations":
                for key,label in (("allocated_cents","本单分摊"),("replaced_estimate_cents","替换预估"),("bill_total_cents","整票金额")):
                    if key in r:
                        remote[key]=record[label]
            for k,v in remote.items():
                if k not in r or type(v) is not type(r[k]) or (v is not None and type(v) is not int) or v!=r[k]:
                    raise ValueError(f"飞书金额不符：{dataset}/{identity}/{k}")
            values[identity]=remote
        packed[dataset]=values
    return packed


def _pending_wallet_candidate(norm, candidate, flow, event, paid):
    """Only an unallocated outflow with exactly one matching review case."""
    eid = event['id']
    month = event['date'][:7]
    from app.services.unified_finance_classification import freight_purpose, rule_for
    key = flow.get('reconciliation_type')
    if key == 'pending_review':
        key = freight_purpose(flow.get('remark'), flow.get('counterparty')) or 'logistics'
    if key not in ('logistics', 'service_pending', 'freight_topup', 'freight_review'):
        return None
    expected = dict(id='cash-cost:'+str(flow['id']), month=month, category=rule_for(key)['category'],
                    source_id='alipay_flows:'+str(flow['id']), cash_event_id=eid,
                    amount_cents=paid, treatment='existing_cost_reserve_pending_allocation',
                    deduplication_confirmed=False)
    gaps = [g for g in norm.get('gaps',[]) if g.get('id')=='expense_allocation_required:'+eid]
    if (candidate == expected and candidate['deduplication_confirmed'] is False
            and type(candidate['amount_cents']) is int and event.get('source_id') == expected['source_id']
            and len(gaps)==1 and gaps[0].get('code')=='expense_allocation_required'
            and gaps[0].get('month')==month and not gaps[0].get('component_id')
            and gaps[0].get('reserve_cents') is None and gaps[0].get('observed_amount_cents') is None):
        return gaps[0]


def _before_refund(end, stamp, refunded_at):
    from datetime import datetime
    try:
        start, cutoff, back = map(datetime.fromisoformat, (stamp,end,refunded_at))
        return start.tzinfo is not None and start <= cutoff < back
    except (TypeError,ValueError):
        return False


def phone_refund_key(a, b):
    from app.services.unified_finance_cash_direction import transfer_source_digest
    from app.services.unified_finance_period_control import digest
    return digest(["mobile-full-refund-v1", transfer_source_digest(a), transfer_source_digest(b)])


def _verified_mobile_returns(snapshot, norm):
    from app.services.unified_finance_cost_policy import digest
    controls = norm.get("master_controls") or {}
    facts = controls.get("phone_refund_facts")
    if not facts:
        return {}
    if digest(facts) != controls.get("phone_refund_digest"):
        raise ValueError("手机退款核对范围已变化")
    docs = (snapshot.get("cash_direction_evidence") or {}).get("documents", {})
    return {r["payment"]:r for r in facts
            if docs.get(r["documents"][0], {}).get("verified_original") is True}


def link_statement_refunds(snapshot):
    """Reconcile unassigned wallet purchases only on a verified export pair.

    Retain both movements. A partial refund clears only the returned amount.
    Never reclassify an existing expense or customer refund here.
    """
    import re
    from app.services.unified_finance_period_control import digest
    from app.services.unified_finance_settlement_evidence import _automatic_spend_mirrors
    from app.services.unified_finance_pricing import money_cents
    norm = snapshot.get('normalized') or {}
    tables = snapshot.get('tables') or {}
    if 'master_controls' not in norm:
        return
    signatures = defaultdict(set)
    archives = defaultdict(set)
    observations = defaultdict(list)
    for doc in (snapshot.get('account_control_evidence') or {}).get('documents', []):
        if doc.get('basis') != 'transaction_statistics' or doc.get('account') != '主力号':
            continue
        if not doc.get('ok') or not doc.get('archive_id') or not doc.get('sha256'):
            continue
        if digest({k:v for k,v in doc.items() if k != 'evidence_hash'}) != doc['evidence_hash']:
            raise ValueError('退款原件校验失败')
        for row in doc['rows']:
            tx = row.get('transaction_no')
            if tx:
                signatures[tx].add(tuple(row.get(k) for k in ('timestamp','original_amount_cents',
                    'refund_cents','direction','status','fund_status')))
                archives[tx].add(doc['archive_id'])
                observations[tx].append((doc['archive_id'], (doc.get('controls') or {}).get('coverage_end'), row))
    mobile = _verified_mobile_returns(snapshot, norm)
    if not signatures and not mobile:
        return
    events = {e['id']:e for e in norm.get('cash_events', [])}
    times = _timestamps(snapshot, {'cash_events': list(events.values())})
    by_number, by_merchant = defaultdict(list), defaultdict(list)
    _, referenced = _automatic_spend_mirrors(tables)
    candidates = defaultdict(list)
    for item in norm.get('period_expense_candidates', []):
        candidates[item.get('cash_event_id')].append(item)
    used = {r.get('cash_event_id') for r in norm.get('payments', [])}
    used.update(str(line.get('payment_id') or '').removeprefix('payment:') for line in norm.get('allocations', []))
    used.update(i for r in norm.get('payments', []) for i in r.get('refund_cash_event_ids', []))
    used.update((c.get('source_basis') or {}).get('payment_cash_id') for c in norm.get('components', []))
    used.update(i for r in norm.get('budgets', []) for k in ('fund_cash_event_ids','refund_cash_event_ids')
                for i in r.get(k, []))
    for table in ('supplier_bill_payments','packing_payment_allocations','after_sales_payment_links'):
        used.update('alipay:' + str(r.get('flow_id') or r.get('alipay_flow_id')) for r in tables.get(table, []))
    sales = {r.get('order_no') for r in tables.get('orders', [])}
    for row in tables.get('alipay_flows', []):
        tx = str(row.get('transaction_no') or '')
        by_number[tx.split('_')[0]].append(row)
        by_merchant[row.get('related_order_no')].append(row)
    for number, rows in by_number.items():
        if len(rows) != 2 or not re.fullmatch(r'[0-9]{20,40}',number):
            continue
        a,b = sorted(rows, key=lambda row: row['transaction_no'])
        ret = b['transaction_no']
        merchant = a.get('related_order_no')
        debit, credit = ('alipay:' + str(r['id']) for r in (a,b))
        assigned = bool(candidates[debit])
        suffix = r'(?:[0-9]{10,60}|R[0-9]{28}|[0-9]{2}P[0-9]{16}W[0-9]{2}_[0-9]{18})' if assigned else r'[0-9]{10,60}'
        # Never override even a single desktop observation with a mobile receipt.
        phone = None
        if (mobile and assigned and number not in signatures and ret not in signatures
                and a.get("reconciliation_type") in ("logistics", "service_pending") and a.get("remark") == merchant
                and re.fullmatch(r"P[0-9]{28}", str(merchant))
                and re.fullmatch(r"[0-9]{28}_R[0-9]{28}", ret)
                and not any(row.get("pay_no") in (number, ret)
                            for table in ("order_settlements", "prepay_ledgers") for row in tables.get(table, []))
                and not any(row.get("sub_order_no") == merchant for row in tables.get("order_details", []))):
            phone = mobile.get(phone_refund_key(a,b))
        if (a['transaction_no'] != number or not re.fullmatch(number + '_' + suffix,ret)
                or candidates[credit] or str(merchant).startswith('T200P')
                or not merchant or merchant in sales or len(by_merchant[merchant]) != 2
                or merchant != b.get('related_order_no') or not a.get('counterparty')
                or a.get('counterparty') != b.get('counterparty')
                or (not phone and len(signatures[ret]) != 1) or (not assigned and len(signatures[number]) != 1)
                or any(r.get('account') != '主力号' or (r.get('reconciliation_status') != 'open'
                       and not (phone and r is b and r.get('reconciliation_status') == 'matched'))
                       or r.get('platform_order_no') or r.get('wallet_recipient_conflict')
                       or (not assigned and r.get('reconciliation_type'))
                       or r.get('transaction_no') in referenced for r in rows)):
            continue
        docs = archives[number] & archives[ret]
        if assigned:
            memo = a.get('remark')
            if (len(candidates[debit]) != 1 or not memo or b.get('remark') != '退款-' + memo
                    or a.get('reconciliation_type') not in ('logistics','pending_review','service_pending','freight_topup','freight_review')
                    or b.get('reconciliation_type') != 'refund_in'
                    or any(r.get('transaction_type') != '即时到账交易' for r in rows)
                    or any(r.get('kind') != '即时到账交易' for tx in (number,ret) for _,_,r in observations[tx])
                    or len({r['counterparty_account'] for r in rows if r.get('counterparty_account')}) > 1):
                continue
        if ((not docs and not phone) or any(i not in events or i in used or not times.get(i) or events[i].get('transfer_id')
                          or events[i].get('other_store_shares') or events[i].get('manual_salary_reference')
                          or (events[i].get('source_category') or '') != (r.get('reconciliation_type') or '')
                          or events[i].get('direction_basis') or events[i].get('promotion_deposit')
                          or events[i].get('kind') != 'unclassified' or events[i].get('account_id') != 'account:主力号'
                          or events[i].get('transaction_no') != r['transaction_no']
                          or events[i]['amount_cents'] != money_cents(r.get('amount'))
                          for i,r in ((debit,a),(credit,b)))):
            continue
        paid, refunded = -events[debit]['amount_cents'], events[credit]['amount_cents']
        if phone:
            if (paid <= 0 or paid != refunded or times[credit] < times[debit]
                    or events[credit].get("source_id") != "alipay_flows:" + str(b["id"])):
                continue
        else:
            if not _desktop_return_matches(signatures, observations, archives, number, ret, assigned,
                                           docs, paid, refunded, times, events, debit, credit):
                continue
        proof = dict(archive_ids=sorted(docs), original_id=debit, refund_id=credit)
        if phone:
            proof.update(phone_document=phone["documents"][0], phone_lines=phone["lines"])
        if assigned:
            candidate, = candidates[debit]
            gap = _pending_wallet_candidate(norm, candidate, a, events[debit], paid)
            if not gap:
                continue
            proof['clearing_id'] = candidate['id']
            proof['category'] = candidate['category']
            if paid == refunded:
                norm['period_expense_candidates'].remove(candidate)
                norm['gaps'].remove(gap)
            else:
                candidate['amount_cents'] = paid - refunded
        used.update((debit,credit))
        norm.setdefault('payments',[]).append(dict(id='payment:'+debit, cash_event_id=debit,
            refund_cash_event_ids=[credit], statement_refund=proof))
        norm.setdefault('period_expense_candidates',[]).append(dict(id='wallet-refund:'+debit,
            source_id=events[debit]['source_id'], cash_event_id=debit, evidence=proof,
            month=events[debit]['date'][:7], category='原路退款', amount_cents=refunded,
            treatment='已退部分对冲原支付，未退部分单独核对',deduplication_confirmed=True))


def _desktop_return_matches(signatures, observations, archives, number, ret, assigned,
                            docs, paid, refunded, times, events, debit, credit):
    rt, amount, extra, direction, status, posting = next(iter(signatures[ret]))
    current = set(signatures[number])
    if assigned:
        # A previous export ending before the refund can show zero returned.
        # Reject later conflicts, duplicate rows and any change in the debit.
        if any(len(observations[tx]) != len(archives[tx]) for tx in (number,ret)):
            return False
        current = {sig for sig in current if sig[2] != 0}
        if len(current) != 1:
            return False
        stamp = next(iter(current))[0]
        if any(ar in docs or not _before_refund(end,stamp,rt)
               or (row.get('timestamp'), row.get('original_amount_cents'), row.get('direction'),
                   row.get('status'), row.get('fund_status')) != (stamp,paid,'支出','交易成功','已支出')
               for ar,end,row in observations[number] if row.get('refund_cents') == 0):
            return False
    ts, gross, refund, way, state, fund = next(iter(current))
    if (not 0 < refunded <= paid or times[credit] < times[debit]
            or _time(ts,events[debit]['date']) != times[debit] or _time(rt,events[credit]['date']) != times[credit]
            or (gross,refund,way,fund) != (paid,refunded,'支出','已支出')
            or state != ('交易关闭' if paid == refunded else '交易成功')
            or (amount,extra,direction,status,posting) != (refunded,0,'不计收支','退款成功','已收入')):
        return False
    return True
