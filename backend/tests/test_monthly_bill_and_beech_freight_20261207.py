"""Comprehensive tests for 2026-12-07 finance & quote enhancements:
1. 《玻璃价格整理》 complete base + edging/bevel/hole/notch/tempering calculation.
2. AI bill period & subcomponent recognition + supplier_bill_intakes completion export.
3. Monthly accessory bill proportional order-month allocation + 2025 cross-year exclusion (12月除外).
4. Beech wood freight 30/70 parameter in foundation_19 + Feishu formula verification.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@pytest.fixture()
def mem_db():
    from app.models import Base
    import app.models.supplier_bill  # noqa: F401
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False)() as session:
        yield session
    engine.dispose()


def test_glass_pricing_sheet_complete_rules(mem_db):
    from app.services import custom_quote_config_service as ccfg
    from app.services import custom_quote_v2_service as v2
    from app.models.pricing import PricingSku
    from app.models.product import Product

    cfg = ccfg.get_config(mem_db)
    # Check all user-uploaded 《玻璃价格整理》 base prices
    expected_base = {
        "普通白色玻璃-5cm": 30, "普通白色玻璃-8cm": 60,
        "长虹玻璃-5cm": 55,
        "超白长虹玻璃-5cm": 65, "超白长虹玻璃-8cm": 160,
        "玉砂玻璃-5cm": 45, "玉砂玻璃-8cm": 95,
        "油砂玻璃-5cm": 95, "油砂玻璃-8cm": 120,
        "茶色玻璃-5cm": 55, "茶色玻璃-8cm": 105,
        "灰色玻璃-5cm": 55, "灰色玻璃-8cm": 105,
        "水波纹玻璃-5cm": 95, "水波纹玻璃-8cm": 160,
        "石头纹玻璃-5cm": 95,
        "水晶玻璃-5cm": 95,
        "镜子玻璃-5cm": 60,
        "小灯芯玻璃-5cm": 95, "小灯芯玻璃-8cm": 160,
    }
    for name, price in expected_base.items():
        assert ccfg.lookup_price(cfg, name, db=mem_db) == price

    # Small piece 5cm玉砂玻璃: 100cm × 40cm = 0.40㎡ (<0.50㎡ -> 小片钢化6元)
    # 原片 0.4×45=18.00 + 磨边 2*(1.0+0.4)*2=5.60 + 钢化(小片)6.00 = 29.60
    cost_small, formula_small, area_small = ccfg.compute_glass_piece_cost(
        cfg, material="玉砂玻璃-5cm", unit_price=45, length_cm=100, width_cm=40, qty=1, db=mem_db
    )
    assert area_small == pytest.approx(0.40)
    assert cost_small == pytest.approx(29.60)
    assert "钢化(小片)" in formula_small

    # Large piece 8cm水波纹玻璃 with bevel, 2 holes, 1 notch: 100cm × 60cm = 0.60㎡ (>=0.50㎡ -> 8cm大片钢化25元)
    # 原片 0.6×160=96.00 + 8cm车边 3.2m×16=51.20 + 8cm大片钢化25.00 + 打孔2×2=4.00 + 缺口1×5=5.00 = 181.20
    cost_large, formula_large, _ = ccfg.compute_glass_piece_cost(
        cfg, material="水波纹玻璃-8cm", unit_price=160, length_cm=100, width_cm=60, qty=1,
        bevel=True, holes=2, notches=1, db=mem_db
    )
    assert cost_large == pytest.approx(181.20)
    assert "车边" in formula_large and "钢化(大片)" in formula_large

    # Mirror 5cm does NOT charge tempering fee: 100cm × 60cm = 0.60㎡ -> 0.6×60=36 + 磨边3.2×2=6.4 = 42.40
    cost_mirror, formula_mirror, _ = ccfg.compute_glass_piece_cost(
        cfg, material="镜子玻璃-5cm", unit_price=60, length_cm=100, width_cm=60, qty=1, db=mem_db
    )
    assert cost_mirror == pytest.approx(42.40)
    assert "钢化" not in formula_mirror

    # Verify integration in custom_quote_v2_service.quote_light add_parts
    ccfg.save_config(mem_db, {"safety_rate": 1.0})
    mem_db.add(Product(code="G1", name="樱桃木餐边柜", category="餐厅-餐边柜", main_material="樱桃木"))
    mem_db.add(PricingSku(product_code="G1", sku="餐边柜-1.5米", sku_code="G1-1.5", daily_price=Decimal("3000")))
    mem_db.commit()
    q = v2.quote_light(
        mem_db,
        base_product_code="G1",
        target_length_m=1.5,
        add_parts=[{"material": "玻璃门", "material_real": "玉砂玻璃-5cm", "length_cm": 100, "width_cm": 40, "qty": 1}],
    )
    assert q["quote_ready"] is True
    assert q["parts_detail"][0]["material_cost"] == pytest.approx(29.60)


def test_ocr_period_and_component_hints():
    from app.services.supplier_bill_ocr import parse_bill_period_hint, infer_cost_component

    assert parse_bill_period_hint("2026年3-6月", reference_year=2026)["suggested_expense_from"] == "2026-03"
    assert parse_bill_period_hint("2026年3-6月", reference_year=2026)["suggested_expense_to"] == "2026-06"

    cross = parse_bill_period_hint("12-2月", reference_year=2026)
    assert cross["suggested_expense_from"] == "2025-12"
    assert cross["suggested_expense_to"] == "2026-02"

    y25 = parse_bill_period_hint("2025年玻璃费用", reference_year=2026)
    assert y25["suggested_expense_from"] == "2025-01"
    assert y25["suggested_expense_to"] == "2025-12"

    by_lines = parse_bill_period_hint("", [{"raw_text": "2026.04.12 超白长虹"}, {"raw_text": "2026-06-03 茶玻"}])
    assert by_lines["suggested_expense_from"] == "2026-04"
    assert by_lines["suggested_expense_to"] == "2026-06"

    assert parse_bill_period_hint("", [{"raw_text": "无日期明细"}])["suggested_expense_from"] == ""
    assert infer_cost_component("居家玻璃", [{"item_name": "5mm长虹玻璃"}]) == "glass"
    assert infer_cost_component("森尔", [{"item_name": "电力轨道"}]) == "electric_rail"
    assert infer_cost_component("和国", [{"item_name": "12mm洞石岩板"}]) == "rock_slab"
    assert infer_cost_component("挚乐", [{"item_name": "抽屉滑轨"}, {"item_name": "嵌入式灯带"}]) == "rail_led"
    assert infer_cost_component("美丽五金", [{"item_name": "三合一连接件"}]) == "hardware"


def test_monthly_bill_cross_year_proportional_allocation_and_beech_freight(mem_db, tmp_path, monkeypatch):
    from app.api import supplier_bills as sb_api
    from app.models.finance import AccountBalance, AlipayFlow
    from app.models.order import Order
    from app.models.pricing import PricingSku
    from app.models.pricing_ext import PricingSkuCosts
    from app.models.product import Product
    from app.models.settlement import OrderSettlement
    from app.services.unified_finance_source import build_snapshot
    from app.services.unified_finance_engine import calculate

    monkeypatch.setenv("DELIVERY_STORAGE_ROOT", str(tmp_path))

    # Seed SKU with glass=100, rock_slab=200 -> total parts=300; wood=1000, pack=50, log=80, inst=70 -> total=1500
    mem_db.add(Product(code="C1", name="玻璃岩板餐边柜", category="餐厅-餐边柜", main_material="樱桃木"))
    mem_db.add(PricingSku(
        product_code="C1", sku="玻璃岩板餐边柜-1.6米", sku_code="C1-1.6",
        daily_price=Decimal("4000"), wood_cost=Decimal("1000"), factory_cost=Decimal("1350"),
        external_parts_cost=Decimal("300"), packaging_cost=Decimal("50"), logistics_cost=Decimal("80"),
        install_cost=Decimal("70"), physical_cost=Decimal("1500"), accounting_cost=Decimal("1600"),
    ))
    mem_db.add(PricingSkuCosts(
        sku_code="C1-1.6", glass=Decimal("100.00"), rock_slab=Decimal("200.00"),
    ))

    # Two orders in 2026-01 (qty=1 -> glass est 100; qty=2 -> glass est 200; total 2026-01..02 glass est = 300)
    o1 = Order(
        order_no="202601000000000001", platform="淘宝", product_code="C1", product_name="玻璃岩板餐边柜",
        sku="玻璃岩板餐边柜-1.6米", sku_code="C1-1.6", qty=1, order_date=datetime(2026, 1, 10, 10, 0),
        status="completed", paid_amount=Decimal("4000.00"), refund_amount=Decimal("0.00"),
        wood_cost_est=Decimal("1000.00"), est_parts=Decimal("300.00"), est_packing=Decimal("50.00"),
        est_logistics=Decimal("80.00"), est_install=Decimal("70.00"), theoretical_cost=Decimal("1500.00"),
    )
    o2 = Order(
        order_no="202602000000000002", platform="淘宝", product_code="C1", product_name="玻璃岩板餐边柜",
        sku="玻璃岩板餐边柜-1.6米", sku_code="C1-1.6", qty=2, order_date=datetime(2026, 2, 15, 10, 0),
        status="completed", paid_amount=Decimal("8000.00"), refund_amount=Decimal("0.00"),
        wood_cost_est=Decimal("2000.00"), est_parts=Decimal("600.00"), est_packing=Decimal("100.00"),
        est_logistics=Decimal("160.00"), est_install=Decimal("140.00"), theoretical_cost=Decimal("3000.00"),
    )
    mem_db.add_all([o1, o2])
    mem_db.add_all([
        OrderSettlement(order_no=o1.order_no, pay_no="S1", entry_type="交易付款", income=Decimal("4000.00"), expense=Decimal("0.00"), settle_time=datetime(2026, 1, 15, 12, 0)),
        OrderSettlement(order_no=o2.order_no, pay_no="S2", entry_type="交易付款", income=Decimal("8000.00"), expense=Decimal("0.00"), settle_time=datetime(2026, 2, 20, 12, 0)),
        AccountBalance(account_name="主力号", period_year=2026, period_month=3, as_of_date=date(2026, 3, 31), closing_balance=Decimal("50000.00")),
        AccountBalance(account_name="企业号", period_year=2026, period_month=3, as_of_date=date(2026, 3, 31), closing_balance=Decimal("50000.00")),
    ])

    # Flow 1: Cross-year glass bill 2025-12 ~ 2026-02 total 360.00 yuan -> 2025-12 excluded (120.00), 2026 share = 240.00 yuan!
    # Split 1:2 between o1 (100 est -> 80.00 actual) and o2 (200 est -> 160.00 actual), preserving rock_slab (200 & 400)!
    f_cross = AlipayFlow(
        account="主力号", transaction_no="TX-CROSS-12-02", transaction_time=datetime(2026, 3, 5, 12, 0),
        transaction_type="转账", counterparty="测试玻璃厂", amount=Decimal("-360.00"),
        reconciliation_status="open", remark="12-2月玻璃账单",
    )
    # Flow 2: Pure 2025 bill 500.00 yuan -> 0.00 yuan in 2026!
    f_2025 = AlipayFlow(
        account="主力号", transaction_no="TX-PURE-2025", transaction_time=datetime(2026, 3, 6, 12, 0),
        transaction_type="转账", counterparty="测试玻璃厂", amount=Decimal("-500.00"),
        reconciliation_status="open", remark="2025年全年玻璃尾款",
    )
    # Flow 3: Beech wood freight 1000.00 yuan -> 30% (300.00) our cost, 70% (700.00) factory deduction!
    f_beech = AlipayFlow(
        account="主力号", transaction_no="TX-BEECH-1000", transaction_time=datetime(2026, 3, 9, 12, 0),
        transaction_type="转账", counterparty="程卫燕(**男)", amount=Decimal("-1000.00"),
        reconciliation_type="factory_payment", reconciliation_status="open", remark="3月榉木材料运费",
    )
    mem_db.add_all([f_cross, f_2025, f_beech])
    mem_db.commit()

    # Complete two supplier_bill_intakes archives via FastAPI router (testing full intake -> finance closed loop)
    app = FastAPI()
    app.include_router(sb_api.router)
    app.dependency_overrides[sb_api.get_db] = lambda: mem_db
    app.dependency_overrides[sb_api.operator] = lambda: SimpleNamespace(username="tester", role="admin")

    def create_completed_bill(exp_from: str, exp_to: str, amount: str, flow_id: int, bill_no: str, color: str):
        with TestClient(app) as client:
            b = client.post("/api/supplier-bills").json()
            buf = BytesIO()
            Image.new("RGB", (16, 16), color).save(buf, format="PNG")
            b = client.post(
                f"/api/supplier-bills/{b['id']}/attachments?expected_revision={b['revision']}",
                files={"file": (f"{bill_no}.png", buf.getvalue(), "image/png")},
            ).json()
            data = dict(
                b["data"],
                supplier_name="测试玻璃厂",
                bill_no=bill_no,
                expense_from=exp_from,
                expense_to=exp_to,
                cost_component="glass",
                period_basis=f"测试确认账期 {exp_from}~{exp_to}",
                total_amount=amount,
                lines=[{"item_name": "钢化玻璃", "qty": "1", "unit_price": amount, "amount": amount}],
                reviewed=True,
            )
            b = client.put(f"/api/supplier-bills/{b['id']}", json={"expected_revision": b["revision"], "data": data}).json()
            b = client.put(
                f"/api/supplier-bills/{b['id']}/payments",
                json={"expected_revision": b["revision"], "allocations": [{"flow_id": flow_id, "amount": amount}], "basis": "精确流水核对"},
            ).json()
            att_id = b["attachments"][0]["id"]
            b = client.post(
                f"/api/supplier-bills/{b['id']}/attachments/{att_id}/review",
                json={"expected_revision": b["revision"], "basis": "原件明细核对无误"},
            ).json()
            b = client.post(f"/api/supplier-bills/{b['id']}/complete", json={"expected_revision": b["revision"]}).json()
            assert b["completion_valid"] is True
            return b

    create_completed_bill("2025-12", "2026-02", "360.00", f_cross.id, "BILL-12-02", "green")
    create_completed_bill("2025-01", "2025-12", "500.00", f_2025.id, "BILL-2025", "blue")

    snap = build_snapshot(db=mem_db, as_of="2026-03-31", year=2026)
    res = calculate(snap)

    # 1. Verify cross-year 12-2月 bill excluded 2025-12 (120.00) and split 240.00 into 80.00 + 160.00
    comps = {c["id"]: c for c in res["datasets"]["components"]}
    # o1 parts: rock_slab (200.00) + allocated glass (80.00) = 280.00 yuan (28000 fen)
    assert comps[f"order:{o1.order_no}:parts"]["cost_cents"] == 28000
    # o2 parts: rock_slab (400.00) + allocated glass (160.00) = 560.00 yuan (56000 fen)
    assert comps[f"order:{o2.order_no}:parts"]["cost_cents"] == 56000

    # 2. Verify pure 2025 bill added 0 cents to 2026 costs and cleared 500.00 cleanly
    ct = {r["id"]: r for r in res["datasets"]["cash_treatment"]}
    assert ct[f"alipay:{f_2025.id}"]["allocated_cents"] == 0
    assert ct[f"alipay:{f_2025.id}"]["cleared_cents"] == 50000
    assert ct[f"alipay:{f_2025.id}"]["pending_cents"] == 0
    assert ct[f"alipay:{f_cross.id}"]["allocated_cents"] == 24000
    assert ct[f"alipay:{f_cross.id}"]["cleared_cents"] == 12000
    assert ct[f"alipay:{f_cross.id}"]["pending_cents"] == 0

    # 3. Verify beech wood freight 30/70 split
    assert snap["normalized"]["order_rule_parameters"]["榉木运费我方比例百分数"] == 30
    assert comps[f"beech-freight:{f_beech.id}"]["cost_cents"] == 30000
    assert ct[f"alipay:{f_beech.id}"]["allocated_cents"] == 30000
    assert ct[f"alipay:{f_beech.id}"]["pending_cents"] == 70000


def test_get_config_deep_merges_new_glass_prices_with_legacy_stored_json(mem_db):
    """Regression test (Round 3 catch): older stored custom_quote_config JSON in settings
    must not wipe out newly added _GLASS_BASE_PRICES entries in cfg['prices']."""
    import json
    from app.services import settings_service
    from app.services.custom_quote_config_service import get_config, lookup_price, compute_glass_piece_cost

    settings_service.set_value(
        mem_db,
        "custom_quote_config",
        json.dumps({"prices": {"黑胡桃木-2.2cm": 525, "超白玻璃": 260}}, ensure_ascii=False),
    )
    mem_db.commit()

    cfg = get_config(mem_db)
    assert cfg["prices"]["黑胡桃木-2.2cm"] == 525
    assert cfg["prices"]["超白玻璃"] == 260
    assert cfg["prices"]["超白长虹玻璃-8cm"] == 160
    assert cfg["prices"]["普通白色玻璃-5cm"] == 30
    assert lookup_price(cfg, "超白长虹玻璃-8cm", db=mem_db) == 160.0
    total, formula, area = compute_glass_piece_cost(
        cfg,
        material="超白长虹玻璃-8cm",
        unit_price=lookup_price(cfg, "超白长虹玻璃-8cm", db=mem_db),
        length_cm=120,
        width_cm=60,
        qty=1,
        bevel=True,
        tempered=True,
        holes=2,
        notches=1,
        db=mem_db,
    )
    assert area == 0.72
    # 0.72*160 (115.2) + 3.6*16 (57.6) + 25 + 4 + 5 = 206.80
    assert total == 206.80
    assert "车边" in formula and "大片" in formula


def test_order_by_order_audit_boundary_guards():
    """Regression tests for 4 boundary bugs uncovered during 1,008-order full reconciliation:
    1. 5,100 CNY custom cabinet with '1.7米长...加个插座' must NOT become 51 sockets.
    2. Multi-item furniture order bundled with ',商家安装 商家安装' must NOT be zeroed out.
    3. Cloned-link custom SKU like PPS2425007090198B1 must be recognized as custom (>=90).
    4. Custom order with verified factory wood bill and explicit actual_parts=0 must skip 85% floor.
    """
    from app.services.unified_finance_order_rules import (
        is_custom_order_sku,
        non_product_service_reason,
        resolve_pure_socket_package_qty,
    )
    from app.services.unified_finance_source import build_snapshot
    from app.services.unified_finance_engine import calculate

    # Guard 1: Pure socket package qty
    assert resolve_pure_socket_package_qty("追加插座", 10000) == 1
    assert resolve_pure_socket_package_qty("追加2个插座", 20000) == 2
    assert resolve_pure_socket_package_qty(
        "延迟发货，定制1.7米长，45cm深的价格是4568元。再加个插座，退432元。", 510000
    ) is None
    assert resolve_pure_socket_package_qty("插座", 400000) is None

    # Guard 2: Multi-item furniture bundled with installation/delivery service
    assert non_product_service_reason({
        "is_refill": False,
        "product_name": "畔色升降桌实木北欧日式居家电脑办公工作台智能电动学习桌书桌,商家安装 商家安装",
        "sku": "2.1米升降桌整桌-书桌+高台",
        "sku_code": "PPS2341003020114",
    }) is None
    assert non_product_service_reason({
        "is_refill": False,
        "product_name": "畔色木作 差价邮费补拍专链",
        "sku": "1㎡",
        "sku_code": "PPS0000000800000",
    }) is not None

    # Guard 3: Cloned-link custom SKU suffix B1/B2
    assert is_custom_order_sku("PPS2425007090198B1") is True
    assert is_custom_order_sku("PPS2525012041599B2") is True
    assert is_custom_order_sku("PFG2521102122211B1") is False

    # End-to-end snapshot check for Guard 3 (B1 unsplit custom floor) & Guard 4 (wood bill + actual_parts=0 skips floor)
    source = {
        "tables": {
            "orders": [
                {
                    "id": 1,
                    "order_no": "ORD-CUSTOM-B1",
                    "order_date": "2026-09-09",
                    "status": "signed",
                    "platform": "淘宝",
                    "shop": "畔色木作",
                    "product_name": "畔色榉木实木餐边柜",
                    "sku": "其它尺寸定制备用",
                    "sku_code": "PPS2425007090198B1",
                    "qty": 1,
                    "paid_amount": "6988.00",
                    "refund_amount": "0.00",
                    "theoretical_cost": "870.00",
                    "wood_cost_est": None,
                    "est_parts": "0.00",
                    "est_packing": "365.00",
                    "est_logistics": "700.00",
                    "est_install": "165.00",
                    "is_custom": False,
                    "is_refill": False,
                },
                {
                    "id": 2,
                    "order_no": "ORD-AUDITED-BACKBOARD",
                    "order_date": "2026-05-22",
                    "status": "signed",
                    "platform": "淘宝",
                    "shop": "畔色木作",
                    "product_name": "畔色樱桃木餐边柜",
                    "sku": "其他定制",
                    "sku_code": "PPS2525010040599",
                    "qty": 1,
                    "paid_amount": "1605.12",
                    "refund_amount": "0.00",
                    "theoretical_cost": "4631.83",
                    "wood_cost_est": "3000.00",
                    "est_parts": "0.00",
                    "est_packing": "170.00",
                    "est_logistics": "350.00",
                    "est_install": "90.00",
                    "actual_cost": "180.00",
                    "actual_parts": "0.00",
                    "actual_logistics": "55.00",
                    "actual_install": "0.00",
                    "is_custom": True,
                    "is_refill": False,
                },
            ],
            "factory_orders": [
                {
                    "id": 101,
                    "factory_order_no": "畔色0384",
                    "platform_order_no": "ORD-AUDITED-BACKBOARD",
                    "qty": 1,
                    "factory_bill_amount": "180.00",
                }
            ],
            "logistics_bills": [
                {
                    "id": 201,
                    "order_no": "ORD-AUDITED-BACKBOARD",
                    "freight_fee": "55.00",
                }
            ],
        }
    }
    snap = build_snapshot(source=source, year=2026, as_of="2026-12-05")
    res = calculate(snap)
    rules = {r["order_id"]: r for r in snap["normalized"]["order_rule_rows"]}
    comps_by_oid = {}
    for c in res["datasets"]["components"]:
        if c["order_id"] and c["category"] not in ("platform", "tax", "aftersales"):
            comps_by_oid[c["order_id"]] = comps_by_oid.get(c["order_id"], 0) + (c["cost_cents"] or 0)

    # ORD-CUSTOM-B1 must trigger 定制兜底85% (6988.00 * 85% = 5939.80 yuan = 593980 fen)
    assert rules["ORD-CUSTOM-B1"]["effective_mode"] == "定制兜底85%"
    assert comps_by_oid["ORD-CUSTOM-B1"] == 593980

    # ORD-AUDITED-BACKBOARD has verified factory bill + explicit actual_parts=0 -> skips 85% floor (790.00 vs 1,364.35)!
    assert rules["ORD-AUDITED-BACKBOARD"]["effective_mode"] == "常规五分项"
    assert comps_by_oid["ORD-AUDITED-BACKBOARD"] == 79000


