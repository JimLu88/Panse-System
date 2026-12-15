"""Feishu signed cash ledger and period reconciliation. No settlement writes."""
from collections import defaultdict

LEDGER = "calculation_16"
BRIDGE = "calculation_17"
COLUMNS = {"流入":"inflow_cents", "流出":"outflow_cents", "流水净增":"movement_cents",
           "内部划转净额":"transfer_net_cents", "扣除划转后":"external_candidate_cents",
           "账面利润":"profit_cents", "现金与利润差额":"timing_difference_cents"}


def reconcile(datasets):
    """Independent comparator. Never claim the residual represents income."""
    events = defaultdict(list)
    checks = defaultdict(list)
    order_months = datasets.get("historical_months",datasets["months"])
    seen = set()
    for e in datasets["cash_events"]:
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


def inputs(calc,result):
    ds=result["datasets"]
    ledger=[]
    for e in ds.get("cash_events",[]):
        row=calc.base_row(dict(id=e["id"],month=e["date"][:7]))
        row.update({"内容/订单":e["id"], "日期":e["date"],"账户":e["account_id"],
                    "流水编号":e["id"],"收支类型":"内部划转" if e.get("kind")=="internal_transfer" else "其他流水",
                    "原流水分":e["amount_cents"]})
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
    return {LEDGER:ledger, BRIDGE:summary,"calculation_18":inventory}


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
    signed=calc.formula(k,"有符号分",f'SUM({calc.ref(k,"原流水分")})')
    calc.formula(k,"收支金额",f'{signed}/100')
    for label,expr in (("流入",f'MAX(0,{signed})'),("流出",f'MAX(0,0-{signed})'),
                       ("内部划转净额",f'IF({calc.ref(k,"收支类型")}="内部划转",{signed},0)')):
        calc.formula(k,label+"分",expr)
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
    return {"calculation_18":inventory,LEDGER:{f"{calc.batch}:{e['id']}":{"收支金额":e["amount_cents"],"有符号分":e["amount_cents"]}
                    for e in ds.get("cash_events",[])},
            BRIDGE:{f"{calc.batch}:{r['id']}":{**{label:r[col] for label,col in COLUMNS.items()},
                                               "流水笔数":r["record_count"]} for r in ds.get("cash_bridge",[])}}


# Formula column -> archive field. Only explicitly paired, observed values may reach the UI.
RETURNS = {
    "inventory_positions":("calculation_18","余额:",{"value_cents":"库存核算金额"}),
    "inventory_order_costs":("calculation_18","领用:",{"cost_cents":"库存核算金额"}),
    "price_calculations":("calculation_07","",{"amount_cents":"核算分"}),
    "accounts":("calculation_05", "", {"balance_cents":"核对余额分","available_cents":"快照可用分"}),
    "cashflow":("calculation_06","",{"available_cents":"可用合计分","receivable_cents":"待收合计分",
        "outstanding_cents":"待付合计分","refund_due_cents":"待退合计分","net_future_cents":"净后续流水分",
        "remaining_cash_cents":"剩余流水分","forecast_cents":"剩余流水分"}),
    "cash_events":(LEDGER,"",{"amount_cents":"有符号分"}),
    "cash_treatment":(LEDGER,"",{"amount_cents":"有符号分"}),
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
