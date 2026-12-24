"""Tests for Option-2 Return Disposal Ledger (calculation_12) & parameter-driven table formulas."""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.unified_finance import ShadowFinanceBase
from app.services import unified_finance_notes as notes
from app.services import unified_finance_store as store
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_formula_extensions import (
    KNOWN_FLAGS,
    build_extension_rows,
    expected_extension_values,
    install_extension_inputs,
    install_extensions,
)
from app.services.unified_finance_formulas import FormulaCalculation, MAIN_KNOWN_FLAGS
from app.services.unified_finance_return_disposal import RETURN_DISPOSAL_TABLE
from app.services.unified_finance_source import build_snapshot
from tests.test_unified_finance_order_rules import MemoryFeishu, eval_feishu_formula


def _assemble_feishu_tables(snap: dict, result: dict) -> tuple[FormulaCalculation, dict[str, list[dict]]]:
    client = MemoryFeishu()
    calc = FormulaCalculation(client, "B1")
    install_extension_inputs(calc)
    from app.services.unified_finance_inventory import install_inventory_formulas
    from app.services.unified_finance_inventory_bridge import install_inventory_bridge
    install_inventory_formulas(calc)
    install_inventory_bridge(calc)
    calc.install()
    install_extensions(calc)

    inputs = {k: v["records"] for k, v in calc.write_inputs(result, write=False).items()}
    for key, ext_rows in build_extension_rows(calc, result, snap).items():
        merged = {r["记录编号"]: r for r in inputs.get(key, [])}
        for row in ext_rows:
            merged[row["记录编号"]] = {**merged.get(row["记录编号"], {}), **row}
        inputs[key] = list(merged.values())
    return calc, inputs


def _assert_all_feishu_formulas_match(snap: dict, result: dict) -> None:
    calc, all_rows = _assemble_feishu_tables(snap, result)
    expected = calc.expected_values(result)
    for tk, tr in expected_extension_values(calc, result).items():
        target = expected.setdefault(tk, {})
        for rid, fmap in tr.items():
            target.setdefault(rid, {}).update(fmap)

    for table_key, rows_expected in expected.items():
        row_map = {r["记录编号"]: r for r in all_rows.get(table_key, [])}
        for rec_id, fields_expected in rows_expected.items():
            assert rec_id in row_map, f"Missing row {rec_id} in {table_key}"
            row = row_map[rec_id]
            for col_name, exp_val in fields_expected.items():
                if exp_val is None:
                    continue
                fkey = f"{table_key}:{col_name}"
                if fkey not in calc.formulas:
                    continue
                flag = KNOWN_FLAGS.get(table_key, {}).get(col_name) or MAIN_KNOWN_FLAGS.get(table_key, {}).get(col_name)
                if flag:
                    fk_flag = f"{table_key}:{flag}"
                    flag_v = (
                        eval_feishu_formula(calc.formulas[fk_flag], table_key, row, all_rows, calc.formulas)
                        if fk_flag in calc.formulas
                        else row.get(flag)
                    )
                    if int(flag_v or 0) == 0:
                        continue
                got = eval_feishu_formula(calc.formulas[fkey], table_key, row, all_rows, calc.formulas)
                if isinstance(exp_val, str):
                    assert str(got) == exp_val, f"{table_key}[{rec_id}].{col_name}: got {got!r}, expected {exp_val!r}"
                    continue
                if not col_name.endswith("分") and isinstance(got, (int, float)) and int(exp_val) == int(round(float(got) * 100)):
                    continue
                if isinstance(got, float):
                    got = int(round(got))
                assert int(got) == int(exp_val), f"{table_key}[{rec_id}].{col_name}: got {got}, expected {exp_val}"


def test_bed_slat_cutoff_parameter_formula_before_and_after_double11():
    source = {
        "observed_at": "2026-12-09T00:00:00+08:00",
        "tables": {
            "orders": [
                # 1) Pre-Double11 1.5m 箱体床 with 2400 Boguan bill (1770+630=2400) -> deducts 63000 slat from 166000 parts!
                {
                    "id": 1, "order_no": "BED202606190001", "order_date": "2026-06-19",
                    "status": "completed", "product_code": "PPS26330120327", "sku_code": "PPS2633012032711",
                    "product_name": "畔色1.8米箱体床樱桃木", "sku": "樱桃木箱体床-软包床头-1.5米",
                    "qty": 1, "is_custom": False, "paid_amount": "4637.08", "refund_amount": "0",
                    "wood_cost_est": "1770", "est_parts": "1660", "est_packing": "200",
                    "est_logistics": "758", "est_install": "130",
                    "actual_cost": "2400",
                },
                # 2) Post-Double11 (> 2026-11-12) same 1.5m 箱体床 with 2400 Boguan bill -> does NOT deduct 63000!
                {
                    "id": 2, "order_no": "BED202611200002", "order_date": "2026-11-20",
                    "status": "completed", "product_code": "PPS26330120327", "sku_code": "PPS2633012032711",
                    "product_name": "畔色1.8米箱体床樱桃木", "sku": "樱桃木箱体床-软包床头-1.5米",
                    "qty": 1, "is_custom": False, "paid_amount": "5200.00", "refund_amount": "0",
                    "wood_cost_est": "1770", "est_parts": "1660", "est_packing": "200",
                    "est_logistics": "758", "est_install": "130",
                    "actual_cost": "2400",
                },
                # 3) Pre-Double11 静音床 where Boguan billed 1900 (< 2350 threshold, pure wood frame) -> does NOT deduct!
                {
                    "id": 3, "order_no": "BED202606210003", "order_date": "2026-06-21",
                    "status": "completed", "product_code": "PPS26330110226", "sku_code": "PPS2633011022614",
                    "product_name": "畔色双人床樱桃木静音床", "sku": "樱桃木静音床-1.8米",
                    "qty": 1, "is_custom": False, "paid_amount": "3915.55", "refund_amount": "740.00",
                    "wood_cost_est": "1890", "est_parts": "970", "est_packing": "150",
                    "est_logistics": "260", "est_install": "50",
                    "actual_cost": "1900",
                },
            ],
            "factory_orders": [
                {"id": 11, "platform_order_no": "BED202606190001", "factory_order_no": "畔色0596", "qty": 1, "factory_bill_amount": "2400"},
                {"id": 12, "platform_order_no": "BED202611200002", "factory_order_no": "畔色1999", "qty": 1, "factory_bill_amount": "2400"},
                {"id": 13, "platform_order_no": "BED202606210003", "factory_order_no": "畔色0643", "qty": 1, "factory_bill_amount": "1900"},
            ],
        },
        "settings": [],
    }
    snap = build_snapshot(source=source, as_of="2026-12-09")
    res = calculate(snap)
    _assert_all_feishu_formulas_match(snap, res)

    by_id = {(c["order_id"], c["category"]): c["cost_cents"] for c in res["datasets"]["components"]}
    assert by_id[("BED202606190001", "parts")] == 166000
    assert any(e["code"] == "bed_board_source_missing" for e in res["datasets"]["exceptions"])
    source["tables"]["pricing_sku_costs"] = [
        {"id": 21, "sku_code": "PPS2633012032711", "bed_board": "630"},
        {"id": 22, "sku_code": "PPS2633011022614", "bed_board": "630"},
    ]
    snap = build_snapshot(source=source, as_of="2026-12-09")
    res = calculate(snap)
    _assert_all_feishu_formulas_match(snap, res)
    by_id = {(c["order_id"], c["category"]): c["cost_cents"] for c in res["datasets"]["components"]}
    # Pre-Double11 bed parts reduced from 166000 to 103000 (deducted 63000 slat!)
    assert by_id[("BED202606190001", "parts")] == 103000
    # Post-Double11 bed parts remain full 166000!
    assert by_id[("BED202611200002", "parts")] == 166000
    # 1900 wood bill (< 2350 threshold) parts remain full 97000!
    assert by_id[("BED202606210003", "parts")] == 97000


def test_margin_refund_reclassification_and_suborder_partial_refund_and_qty_deinflation():
    source = {
        "observed_at": "2026-12-09T00:00:00+08:00",
        "tables": {
            "orders": [
                # A) Unproduced bed refunded 100% via Alipay guarantee refund (stored refund_amount=0)
                {
                    "id": 1, "order_no": "3316980145008158769", "order_date": "2026-10-24",
                    "status": "signed", "sku_code": "PPS2633010022513", "sku": "樱桃木齐边床-1.5米",
                    "qty": 1, "is_custom": False, "paid_amount": "3509.90", "refund_amount": "0.00",
                    "wood_cost_est": "1670", "est_parts": "810", "est_packing": "150", "est_logistics": "300", "est_install": "50",
                },
                # B) Multi-suborder: bought cabinet (5412.73) + bed (3915.55) = 9328.28, refunded cabinet (5412.73)
                {
                    "id": 2, "order_no": "3307673964001106764", "order_date": "2026-06-10",
                    "status": "completed", "sku_code": "PFG2525001122511", "sku": "蜂蜜柜-整柜-1.2米",
                    "qty": 1, "is_custom": False, "paid_amount": "9328.28", "refund_amount": "5412.73",
                    "wood_cost_est": "1890", "est_parts": "970", "est_packing": "535", "est_logistics": "1700", "est_install": "350",
                },
                # C) Custom qty*13 inflation on sub-order (nightstand 1049.44 + custom dresser qty=13 amt=3206.18)
                {
                    "id": 3, "order_no": "3316587566026012491", "order_date": "2026-11-11",
                    "status": "shipped", "product_code": "PPS24350020425", "sku_code": "PPS2435002042599", "sku": "尺寸定制",
                    "qty": 13, "is_custom": False, "paid_amount": "4255.62", "refund_amount": "0.00",
                    "theoretical_cost": "3617.28", "wood_cost_est": "2000", "est_parts": "400",
                    "est_packing": "50", "est_logistics": "3980", "est_install": "650",
                },
            ],
            "order_details": [
                {"id": 21, "order_no": "3307673964001106764", "sub_order_no": "3307673964001142774", "source": "import", "sku_name": "蜂蜜柜-整柜-1.2米", "sku_code": "PFG2525001122511", "qty": 1, "amount": "5412.73"},
                {"id": 22, "order_no": "3307673964001106764", "sub_order_no": "3307673964001133592", "source": "import", "sku_name": "樱桃木静音床-1.8米", "sku_code": "PPS2633011022614", "qty": 1, "amount": "3915.55"},
                {"id": 31, "order_no": "3316587566026012491", "sub_order_no": "3316587566026030855", "source": "import", "sku_name": "榉木床头柜-标准", "sku_code": "PPS2638004022511", "qty": 1, "amount": "1049.44"},
                {"id": 32, "order_no": "3316587566026012491", "sub_order_no": "3316587566026021673", "source": "import", "sku_name": "尺寸定制", "sku_code": "PPS2435002042599", "qty": 13, "amount": "3206.18"},
            ],
            "pricing_sku_version": [
                {"id": 101, "sku_code": "PFG2525001122511", "period_start": "2026-01-01", "period_end": "2026-12-31", "wood_cost": "2220", "external_parts_cost": "883.08", "factory_cost": "3273.08", "packaging_cost": "170", "logistics_cost": "700", "install_cost": "150", "physical_cost": "4123.08"},
                {"id": 102, "sku_code": "PPS2633011022614", "period_start": "2026-01-01", "period_end": "2026-12-31", "wood_cost": "1890", "external_parts_cost": "970", "factory_cost": "3010", "packaging_cost": "150", "logistics_cost": "300", "install_cost": "50", "physical_cost": "3360"},
                {"id": 103, "sku_code": "PPS2638004022511", "period_start": "2026-01-01", "period_end": "2026-12-31", "wood_cost": "480", "external_parts_cost": "240", "factory_cost": "770", "packaging_cost": "50", "logistics_cost": "80", "install_cost": "0", "physical_cost": "850"},
            ],
            "after_sales": [
                {
                    "id": 2942, "platform_order_no": "3316980145008158769",
                    "reason": "畔色双人床 保证金退款-2026102423001198581436587786-T200P3316980145008158769",
                    "direct_compensation": "3509.90", "status": "auto",
                    "alipay_flow_no": "2026102423001198581436587786", "payment_link_managed": False,
                },
            ],
            "alipay_flows": [
                {
                    "id": 23248, "account": "企业号", "transaction_no": "2026102423001198581436587786",
                    "transaction_type": "交易付款", "reconciliation_type": "customer_payment",
                    "amount": "3509.90", "platform_order_no": "3316980145008158769",
                    "related_order_no": "T200P3316980145008158769", "remark": "收款",
                    "transaction_time": "2026-11-21 22:48:47+08:00", "balance": "10000.00",
                },
                {
                    "id": 23846, "account": "企业号", "transaction_no": "2026102423001198581436587786",
                    "transaction_type": "其它", "reconciliation_type": "refund_out",
                    "amount": "-3509.90", "platform_order_no": "3316980145008158769",
                    "related_order_no": "T200P3316980145008158769",
                    "remark": "畔色双人床 保证金退款-2026102423001198581436587786-T200P3316980145008158769",
                    "transaction_time": "2026-12-04 10:42:33+08:00", "balance": "6490.10",
                },
            ],
        },
        "settings": [],
    }
    snap = build_snapshot(source=source, as_of="2026-12-09")
    res = calculate(snap)
    _assert_all_feishu_formulas_match(snap, res)

    orders = {o["id"]: o for o in res["datasets"]["orders"]}
    # A) Margin refund order has 0 net revenue, 0 cost, 0 profit (not -3171.46 fake loss!)
    assert orders["3316980145008158769"]["refund_cents"] == 350990
    assert orders["3316980145008158769"]["revenue_cents"] == 0
    assert orders["3316980145008158769"]["cost_cents"] == 0
    assert orders["3316980145008158769"]["profit_cents"] == 0

    # B) Multi-suborder partial refund excludes refunded cabinet (4123.08), keeping only bed (3360.00) + actual packing diff (30)!
    # Bed physical = 1890+970+max(150,180=150 here no actual)+300+50 = 3360.00 -> order profitable (+375.44)!
    assert orders["3307673964001106764"]["profit_cents"] > 30000

    # C) Custom qty*13 de-inflated logistics from 3980 -> 380 and install from 650 -> 50 (now capped cleanly by 85% custom floor 3617.28, positive profit!)
    assert orders["3316587566026012491"]["profit_cents"] > 40000


def test_option2_return_disposal_ledger_modes_notes_and_payment_allocation_safety(tmp_path):
    source = {
        "observed_at": "2026-12-09T00:00:00+08:00",
        "tables": {
            "orders": [
                # Returned produced cabinet (#1 5120469146382024939) with settled factory bill 5200 + packing 350 + logistics 595
                {
                    "id": 10, "order_no": "5120469146382024939", "order_date": "2026-06-18",
                    "status": "completed", "sku_code": "PPS2425008080134", "sku": "洞石餐边柜整柜1.5米",
                    "product_name": "畔色洞石餐边柜", "qty": 1, "is_custom": False,
                    "paid_amount": "10110.37", "refund_amount": "10110.37",
                    "wood_cost_est": "4800", "est_parts": "1473.96", "est_packing": "430", "est_logistics": "595", "est_install": "100",
                    "actual_cost": "5200", "actual_packing": "350", "actual_logistics": "595",
                    "remark": "【已确认退款保留成本】 商品已退回待验收；木作5200，打包350，物流595，不将预估配件和安装冒充实际费用",
                },
                # Spot buyer order B
                {
                    "id": 11, "order_no": "3317045521015051466", "order_date": "2026-12-02",
                    "status": "shipped", "sku_code": "PPS2425008080134", "sku": "洞石餐边柜整柜1.5米",
                    "product_name": "畔色洞石餐边柜", "qty": 1, "is_custom": False,
                    "paid_amount": "9800.00", "refund_amount": "0",
                    "wood_cost_est": "4800", "est_parts": "1473.96", "est_packing": "430", "est_logistics": "595", "est_install": "100",
                    "seller_memo": "现货发",
                },
            ],
            "factory_orders": [
                {"id": 50, "platform_order_no": "5120469146382024939", "factory_order_no": "畔色0574", "qty": 1, "factory_bill_amount": "5200", "settlement_payment_id": 99},
            ],
            "factory_settlement_payments": [
                {"id": 99, "paid_amount": "5200.00", "alipay_flow_no": "FLOW5200", "reversed_at": None},
            ],
            "alipay_flows": [
                {"id": 901, "account": "主力号", "transaction_no": "FLOW5200", "transaction_type": "转账", "reconciliation_type": "factory_payment", "amount": "-5200.00", "remark": "博冠货款", "transaction_time": "2026-08-28 12:00:00+08:00", "balance": "50000.00"},
            ],
        },
        "settings": [],
    }

    # 1) Default conservative state: 待处置压库中 (100% body loss = 5200 + 350 + 595 = 6145.00 CNY, NOT 7798.96 with un-incurred parts!)
    snap0 = build_snapshot(source=source, as_of="2026-12-09")
    res0 = calculate(snap0)
    assert not [e for e in res0["datasets"]["exceptions"] if e["code"] == "component_overallocated"]
    _assert_all_feishu_formulas_match(snap0, res0)
    disp0 = res0["datasets"]["return_disposals"][0]
    assert disp0["id"] == "5120469146382024939"
    assert disp0["effective_status"] == "待处置压库中"
    assert disp0["total_loss_cents"] == 614500

    # Stage into shadow SQLite and apply human notes on calculation_12 (return_disposals)!
    engine = create_engine(f"sqlite:///{(tmp_path / 'shadow.sqlite').as_posix()}")
    ShadowFinanceBase.metadata.create_all(engine)
    with Session(engine) as db:
        snap0["note_revision"] = 0
        res0 = calculate(snap0)
        batch = store.stage(db, snap0, res0)
        db.commit()

        # 2) Colleague writes "特价变现 3200" on calculation_12 -> net body loss = 5200 - 3200 = 2000 (+ 945 service = 2945.00), NO component_overallocated!
        notes.save_note(
            db, batch_id=batch.id, table_key="return_disposals",
            row_id="5120469146382024939", note="特价变现 3200",
            expected_revision=0, author="colleague", origin="feishu",
        )
        db.commit()

        snap_sale = notes.apply_notes(db, build_snapshot(source=source, as_of="2026-12-09"), persist=False)
        def assert_preserved(candidate):
            assert snap0["normalized"]["allocations"]
            assert candidate["normalized"]["allocations"] == snap0["normalized"]["allocations"]
            d = calculate(candidate)["datasets"]["return_disposals"][0]
            assert d["effective_status"] == "待处置压库中" and d["total_loss_cents"] == 614500

        # A note cannot create funds or release an allocation, even with separate recovery evidence.
        assert_preserved(snap_sale)
        def with_evidence(key, row):
            from copy import deepcopy
            proof = {**row, "verified": True}
            settled = build_snapshot(source=source, as_of="2026-12-09")
            settled["normalized"][key] = [proof]
            assert_preserved(notes.apply_notes(db, settled, persist=False))
            unpaid = deepcopy(source)
            unpaid["tables"]["factory_orders"][0].pop("settlement_payment_id")
            unpaid["tables"]["factory_settlement_payments"] = []
            unpaid["tables"]["alipay_flows"] = []
            fresh = build_snapshot(source=unpaid, as_of="2026-12-09")
            assert not fresh["normalized"]["allocations"]
            no_proof = notes.apply_notes(db, deepcopy(fresh), persist=False)
            assert calculate(no_proof)["datasets"]["return_disposals"][0]["total_loss_cents"] == 614500
            fresh["normalized"][key] = [proof]
            return notes.apply_notes(db, fresh, persist=False)

        snap_sale = with_evidence("recovery_evidence", {
            "order_id": disp0["id"], "amount_cents": 320000, "source_id": "receipts:32",
        })
        res_sale = calculate(snap_sale)
        assert not [e for e in res_sale["datasets"]["exceptions"] if e["code"] == "component_overallocated"]
        _assert_all_feishu_formulas_match(snap_sale, res_sale)
        disp_sale = res_sale["datasets"]["return_disposals"][0]
        assert disp_sale["effective_status"] == "已微瑕特价变现"
        assert disp_sale["net_body_loss_cents"] == 200000
        assert disp_sale["total_loss_cents"] == 294500
        ord_sale = next(o for o in res_sale["datasets"]["orders"] if o["id"] == "5120469146382024939")
        assert ord_sale["cost_cents"] == 294500

        # 3) Colleague updates note to "现货重发 3317045521015051466" -> net body loss = 0 (+ 945 service = 945.00), NO component_overallocated!
        notes.save_note(
            db, batch_id=batch.id, table_key="return_disposals",
            row_id="5120469146382024939", note="现货重发 3317045521015051466",
            expected_revision=1, author="colleague", origin="feishu",
        )
        db.commit()

        snap_spot = notes.apply_notes(db, build_snapshot(source=source, as_of="2026-12-09"), persist=False)
        assert_preserved(snap_spot)
        snap_spot = with_evidence("return_sale_evidence", {
            "returned_order_id": disp0["id"], "sale_order_id": "3317045521015051466", "inventory_event_id": 33,
        })
        res_spot = calculate(snap_spot)
        assert not [e for e in res_spot["datasets"]["exceptions"] if e["code"] == "component_overallocated"]
        _assert_all_feishu_formulas_match(snap_spot, res_spot)
        disp_spot = res_spot["datasets"]["return_disposals"][0]
        assert disp_spot["effective_status"] == "已当现货原价重发"
        assert disp_spot["target_order_id"] == "3317045521015051466"
        assert disp_spot["net_body_loss_cents"] == 0
        assert disp_spot["total_loss_cents"] == 94500
        ord_spot = next(o for o in res_spot["datasets"]["orders"] if o["id"] == "5120469146382024939")
        assert ord_spot["cost_cents"] == 94500
    engine.dispose()
