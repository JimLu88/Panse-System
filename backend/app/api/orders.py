import csv
import io
import mimetypes
from datetime import date as _date
from decimal import Decimal as _Decimal
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.order import FactoryOrder, Order
from app.schemas.order import (
    CsvImportReport,
    OrderCreate,
    OrderOut,
    OrderStatusChange,
    OrderUpdate,
)
from app.services import (
    exception_service,
    factory_dispatch_feishu_service,
    factory_forward_service,
    factory_sheet,
    import_storage,
    inspection_gallery_service,
    order_cost_service,
    order_import,
    order_message_service,
    order_service,
    order_sync_service,
    taobao_order_import,
)

router = APIRouter(prefix="/api/orders", tags=["orders"])

from app.dependencies import require_role, get_current_user
from app.models.auth import User


class ForwardChange(BaseModel):
    state: str
    revision: int


@router.post('/factory-forward/{key}')
def update_factory_forward(key: str, body: ForwardChange, background: BackgroundTasks,
                           db: Session = Depends(get_db),
                           user: User = Depends(require_role('admin', 'operator'))):
    from app.services import factory_forward_service as forwarding
    try:
        result = forwarding.change(db, key, body.state, body.revision,
                                   f'ERP:{user.id}:{user.display_name or user.username}')
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, str(exc))
    background.add_task(forwarding.run_sync)
    return result


@router.post('/factory-forward/{key}/retry-sync')
def retry_forward_sync(key: str, background: BackgroundTasks, db: Session = Depends(get_db),
                       user: User = Depends(require_role('admin', 'operator'))):
    from app.models.factory_forward import FactoryForward
    row = db.get(FactoryForward, key)
    if row is None:
        raise HTTPException(404, '尚无转发登记')
    row.sync_attempts, row.sync_pending = 0, True
    db.commit()
    background.add_task(factory_forward_service.run_sync)
    return {'ok': True}


@router.get("", response_model=list[OrderOut])
def list_orders(
    q: Optional[str] = Query(None, description="搜索订单号/客户名"),
    product: Optional[str] = Query(None, description="产品名称/编码 模糊搜索 (含内部产品名)"),
    date_from: Optional[_date] = Query(None, description="下单日期起 (含)"),
    date_to: Optional[_date] = Query(None, description="下单日期止 (含)"),
    status: Optional[str] = None,
    platform: Optional[str] = None,
    limit: int = Query(100, le=500),
    offset: int = 0,
    db: Session = Depends(get_db),
):
    from app.models.product import Product as _P
    stmt = select(Order)
    from app.services.fuzzy_search import fuzzy_clause
    if q:
        # 全站统一模糊搜索: 订单号连续匹配, 客户名允许字符间隙
        fc = fuzzy_clause(q, like_cols=[Order.order_no, Order.customer_name],
                          gap_cols=[Order.customer_name])
        if fc is not None:
            stmt = stmt.where(fc)
    if product:
        # 同时搜 淘宝标题 / 产品编码 / 内部产品名 (产品总表反查编码), 全部模糊
        pf = fuzzy_clause(product, like_cols=[_P.name, _P.sub_name], gap_cols=[_P.name, _P.sub_name])
        codes = ([c for (c,) in db.execute(select(_P.code).where(pf)).all()]
                 if pf is not None else [])
        cond = fuzzy_clause(product, like_cols=[Order.product_name, Order.product_code],
                            gap_cols=[Order.product_name])
        if codes:
            cond = or_(cond, Order.product_code.in_(codes))
        if cond is not None:
            stmt = stmt.where(cond)
    if date_from:
        stmt = stmt.where(Order.order_date >= date_from)
    if date_to:
        stmt = stmt.where(Order.order_date <= date_to)
    # 售后中 = 有"未完成"售后记录的订单 (AfterSales.status 非「已完成」); 派生归类,
    # 不依赖 Order.status (它从不为 aftersales)。已完成的售后自动排除 (2026-06-12)。
    from app.models.marketing import AfterSales
    # 「售后中」只算真正在处理的售后: 排除 已完成 + auto。
    # auto = 系统从 支付宝退款流水/平台退款/万师傅维修 自动生成的"已结算"台账(钱已入流水、
    # 服务已完成), 不是待处理案件 → 不计入售后中 (用户拍板 2026-06-12: 退款/赔付/红包不算售后中)。
    active_as_nos = {
        no for (no,) in db.execute(
            select(AfterSales.platform_order_no).where(
                AfterSales.platform_order_no.isnot(None),
                or_(
                    AfterSales.status.is_(None),
                    AfterSales.status.notin_(["已完成", "auto"]),
                ),
            )
        ).all() if no
    }
    if status == "aftersales":
        stmt = stmt.where(Order.order_no.in_(active_as_nos or {"\0__none__"}))
    elif status:
        stmt = stmt.where(Order.status == status)
    if platform:
        stmt = stmt.where(Order.platform == platform)
    stmt = stmt.order_by(Order.order_date.desc().nulls_last(), Order.id.desc()).limit(limit).offset(offset)
    rows = db.execute(stmt).scalars().all()
    # 回填内部产品名 (产品总表), 列表页直接显示内部名而非淘宝标题
    codes = {r.product_code for r in rows if r.product_code}
    name_map = {
        c: n for c, n in db.execute(
            select(_P.code, _P.name).where(_P.code.in_(codes))
        ).all()
    } if codes else {}
    for r in rows:
        r.internal_product_name = name_map.get(r.product_code)
        r.has_active_aftersales = r.order_no in active_as_nos
        # 有未完成售后 → 展示为售后中 (覆盖底层状态); 否则用原状态
        r.display_status = "aftersales" if r.has_active_aftersales else r.status
    return rows


DEFAULT_SHIP_DAYS = 30   # 工厂制作单默认发货周期(天)


class FactoryDispatchSettingsIn(BaseModel):
    auto_enabled: Optional[bool] = None
    include_images: Optional[bool] = None


@router.get("/factory-dispatch/settings")
def get_factory_dispatch_settings(db: Session = Depends(get_db)):
    """工厂系统下单表设置。同步方向固定为 ERP → 飞书，不提供回写开关。"""
    return factory_dispatch_feishu_service.get_sync_settings(db)


@router.put("/factory-dispatch/settings")
def put_factory_dispatch_settings(
    payload: FactoryDispatchSettingsIn,
    db: Session = Depends(get_db),
):
    return factory_dispatch_feishu_service.save_sync_settings(
        db,
        auto_enabled=payload.auto_enabled,
        include_images=payload.include_images,
    )


@router.get("/factory-dispatch/summary")
def factory_dispatch_summary(db: Session = Depends(get_db)):
    settings = factory_dispatch_feishu_service.get_sync_settings(db)
    return {
        **factory_dispatch_feishu_service.preview_summary(db),
        "settings": settings,
    }


@router.post("/factory-dispatch/sync")
def sync_factory_dispatch(db: Session = Depends(get_db)):
    """手动单向增量同步；即使自动开关关闭也允许人工执行一次。"""
    return factory_dispatch_feishu_service.sync(db)


@router.get("/factory-dispatch/export.xlsx")
def export_factory_dispatch(
    include_images: bool = Query(True, description="是否在 Excel 中嵌入产品图"),
    db: Session = Depends(get_db),
):
    content = factory_dispatch_feishu_service.export_workbook(
        db,
        include_images=include_images,
    )
    today = _date.today().isoformat()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": (
                f'attachment; filename="factory_dispatch_{today}.xlsx"'
            ),
        },
    )


@router.get("/urgent-fulfillment")
def urgent_fulfillment(db: Session = Depends(get_db), _=Depends(require_role("admin", "operator", "viewer"))):
    from app.services.fulfillment_deadlines import pending_orders
    return pending_orders(db)


@router.get("/factory-production")
def factory_production(
    product: Optional[str] = Query(None, description="订单号/子订单号/工厂单号/产品名称/编码/SKU"),
    db: Session = Depends(get_db),
):
    """工厂制作单视图: 列出"已付款待发货"(在工厂制作中)的订单卡片。

    默认发货截止 = 下单日 + 30天; 手动 ship_deadline 优先；客户延期单在备注
    明确写“开始制作”前按远期挂起，写明后才按客户确认的新日期倒计时。
    days_left = 生效截止 − 今天(负数=超期)。
    product 非空时匹配订单身份或产品(名称/编码/SKU/内部名)。
    """
    from app.models.product import Product
    # DB 里状态可能是中文/遗留写法(等待卖家发货/买家已付款…), 用规范化函数判"已付款待发货"。
    # 工厂制作单 = 现在"已付款但还没发货"的单(就是在工厂做的)。2026 年以前的已统一清成已发货,
    # 所以这里自然只剩 2026 之后真正未发的; 不再按 is_historical 过滤(那会把日常导入的活单也误藏)。
    # 仍排除已退款/关闭的单。
    all_orders = db.execute(
        select(Order).order_by(Order.order_date.asc().nulls_last())
    ).scalars().all()
    # 在制口径与配件采购视图共用 order_service.is_in_factory_production (已付款待发货且未退款)
    orders = [o for o in all_orders if order_service.is_in_factory_production(o)]
    from app.models.order import OrderDetail
    from app.services.order_line_delivery_service import is_master_summary_line, line_is_refunded
    imported_by_order: dict[str, list[OrderDetail]] = {}
    order_nos = [o.order_no for o in orders]
    if order_nos:
        for line in db.execute(select(OrderDetail).where(
            OrderDetail.order_no.in_(order_nos), OrderDetail.source == "import",
            OrderDetail.sub_order_no.isnot(None), OrderDetail.sub_order_no != "",
        ).order_by(OrderDetail.id)).scalars():
            imported_by_order.setdefault(line.order_no, []).append(line)
    # Read-only identity projection. Do not copy a child's number into the parent.
    active_by_order = {
        number: [line for line in lines if line.factory_delivery_required
                 and not line_is_refunded(line) and not is_master_summary_line(db, line)
                 and order_service.normalize_status(line.line_status) in {"paid", "production"}]
        for number, lines in imported_by_order.items()
    }
    factory_nos = {
        o.order_no: sorted({line.factory_no for line in active_by_order.get(o.order_no, [])
                            if line.factory_no is not None})
        if o.order_no in imported_by_order else ([o.factory_no] if o.factory_no is not None else [])
        for o in orders
    }
    product = (product or "").strip()
    if product:
        # 按产品搜索: 内部产品名(产品总表反查编码) + 订单自带名称/编码/SKU 模糊
        from app.models.product import Product as _P
        from app.services.fuzzy_search import fuzzy_clause
        pf = fuzzy_clause(product, like_cols=[_P.name, _P.sub_name], gap_cols=[_P.name, _P.sub_name])
        pcodes = {c for (c,) in db.execute(select(_P.code).where(pf)).all()} if pf is not None else set()
        s = product.lower()

        def _match(o: Order) -> bool:
            lines = active_by_order.get(o.order_no, [])
            identities = [o.order_no, *(line.sub_order_no for line in lines),
                          *(f"畔色{n}单" for n in factory_nos[o.order_no])]
            if any(s in str(value).lower() for value in identities if value):
                return True
            if o.product_code and o.product_code in pcodes:
                return True
            return any(s in (getattr(o, f) or "").lower()
                       for f in ("product_name", "product_code", "sku", "sku_code"))

        orders = [o for o in orders if _match(o)]
    codes = {o.product_code for o in orders if o.product_code}
    cat: dict[str, Optional[str]] = {}
    if codes:
        for code, c in db.execute(select(Product.code, Product.category).where(Product.code.in_(codes))).all():
            cat[code] = c
    from app.services import accessory_checklist_service as _acc
    from app.services import order_flags
    acc_sum = _acc.summary_by_order(db)   # {order_id: {total, done, pending}} 配齐进度
    out = []
    for o in orders:
        base = o.order_date
        schedule = order_flags.factory_schedule(o, ship_days=DEFAULT_SHIP_DAYS)
        original_deadline = schedule["original_deadline"]
        eff = schedule["effective_deadline"]
        days = schedule["days_left"]
        st = schedule["urgency"]
        _rdate = schedule["remote_resume_date"]
        historical_numbers = factory_nos[o.order_no] if st == "remote" else []
        numbers = [] if st == "remote" else factory_nos[o.order_no]
        label = "、".join(f"畔色{n}单" for n in numbers)
        if not label and st == "remote":
            label = f"远期单{o.remote_seq}" if o.remote_seq else "远期单"
        out.append({
            "id": o.id,
            "order_no": o.order_no,
            "order_date": base.isoformat() if base else None,
            "ship_deadline": o.ship_deadline.isoformat() if o.ship_deadline else None,
            "original_deadline": original_deadline.isoformat() if original_deadline else None,
            "is_customer_delayed": o.is_customer_delayed,
            "customer_shipping_month": o.customer_shipping_month,
            "shipping_delay_description": order_flags.shipping_delay_label(o),
            "platform_remark_tags": o.platform_remark_tags,
            "platform_remark_tags_source": o.platform_remark_tags_source,
            "customer_delay_deadline": (
                o.customer_delay_deadline.isoformat() if o.customer_delay_deadline else None
            ),
            "effective_deadline": eff.isoformat() if eff else None,
            "days_left": days,
            "remote_resume_date": _rdate.isoformat() if _rdate else None,   # 备注解析出的预定发货日(到期自动排产)
            "customer_name": o.customer_name,
            "customer_phone": o.customer_phone,
            "customer_address": o.customer_address,
            "product_name": o.product_name,
            "sku": o.sku,
            "sku_code": o.sku_code,
            "qty": o.qty,
            "category": cat.get(o.product_code or ""),
            "remark": o.remark,
            "production_note": o.production_note,
            "is_custom": o.is_custom,
            "is_remote_ship": o.is_remote_ship,
            "taobao_remote_report_required": o.taobao_remote_report_required,
            "taobao_remote_report_confirmed_at": (
                o.taobao_remote_report_confirmed_at.isoformat()
                if o.taobao_remote_report_confirmed_at else None
            ),
            "taobao_remote_report_keyword": o.taobao_remote_report_keyword,
            "status": st,   # remote/overdue/critical/urgent/normal
            "factory_no": numbers[0] if len(numbers) == 1 else None,
            "factory_nos": numbers,
            "historical_factory_nos": historical_numbers,
            "remote_seq": o.remote_seq,
            # 工厂下单号显示 (用户 2026-07-09): 远期单→"远期单N"(内部序号, 不占工厂号); 正式单→"畔色N单"; 未排→空
            "order_label": label,
            "accessory": acc_sum.get(o.id),   # {total,done,pending} 配齐进度; None=未生成配件
            "forwarding": factory_forward_service.items_for_order(db, o),
        })
    return out


@router.get("/inspection-gallery")
def inspection_gallery(
    date_from: Optional[_date] = Query(None),
    date_to: Optional[_date] = Query(None),
    product: Optional[str] = Query(None, description="产品名称/编码/SKU"),
    order_no: Optional[str] = Query(None),
    factory_no: Optional[int] = Query(None),
    limit: int = Query(500, ge=1, le=2000),
    db: Session = Depends(get_db),
):
    """工厂出厂复检图库：按日期、产品、订单或工厂下单号筛选。"""
    return inspection_gallery_service.list_images(
        db,
        date_from=date_from,
        date_to=date_to,
        product=product,
        order_no=order_no,
        factory_no=factory_no,
        limit=limit,
    )


@router.get("/inspection-gallery/{file_id}/file")
def inspection_gallery_file(file_id: int, db: Session = Depends(get_db)):
    from app.models.import_file import ImportedFile
    rec = db.get(ImportedFile, file_id)
    if rec is None or rec.kind != "factory_inspection":
        raise HTTPException(404, "验货图片不存在")
    try:
        content = import_storage.read(rec.stored_path)
    except (FileNotFoundError, PermissionError):
        raise HTTPException(404, "验货图片文件不存在")
    media_type = mimetypes.guess_type(rec.original_filename or "")[0] or "application/octet-stream"
    return Response(content=content, media_type=media_type)


@router.post("/inspection-gallery/upload/{order_id}")
async def upload_inspection_images(
    order_id: int,
    files: list[UploadFile] = File(...),
    captured_on: Optional[_date] = Form(None),
    db: Session = Depends(get_db),
):
    """网页直接上传一单的多张出厂复检原图。"""
    order = db.get(Order, order_id)
    if order is None:
        raise HTTPException(404, "订单不存在")
    if not files:
        raise HTTPException(422, "请选择图片")
    records: list[dict] = []
    try:
        for upload in files:
            content = await upload.read()
            rec = inspection_gallery_service.archive_image(
                db,
                order=order,
                content=content,
                original_name=upload.filename or "inspection.jpg",
                source="web",
                uploaded_by="ERP网页",
                captured_on=captured_on,
            )
            records.append({"id": rec.id, "filename": rec.original_filename})
        db.commit()
    except ValueError as e:
        db.rollback()
        raise HTTPException(422, str(e))
    except Exception:
        db.rollback()
        raise
    return {"ok": True, "uploaded": len(records), "records": records}


class ProductionPatch(BaseModel):
    ship_deadline: Optional[_date] = None
    production_note: Optional[str] = None
    is_remote_ship: Optional[bool] = None
    is_customer_delayed: Optional[bool] = None
    customer_delay_deadline: Optional[_date] = None


@router.patch("/{order_id}/production")
def update_production(order_id: int, body: ProductionPatch, db: Session = Depends(get_db)):
    """工厂制作单: 改截止/备注，并维护互斥的远期单、客户延期标识。"""
    o = db.get(Order, order_id)
    if not o:
        raise HTTPException(404, "order not found")
    from app.services import order_flags, remote_report_service
    was_remote = order_flags.is_remote(o)
    data = body.model_dump(exclude_unset=True)
    if order_flags.shipping_month(o) and (
        data.get("is_remote_ship") or data.get("is_customer_delayed") is False
        or data.get("customer_delay_deadline") is not None
    ):
        raise HTTPException(422, "该单已有用户确认的月粒度发货要求，不能用旧日期编辑覆盖；需明确修改发货要求")
    if "ship_deadline" in data:
        o.ship_deadline = data["ship_deadline"]
    if "production_note" in data:
        o.production_note = data["production_note"]
    if data.get("is_remote_ship") and data.get("is_customer_delayed"):
        raise HTTPException(422, "远期单与客户延期不能同时启用")
    if "customer_delay_deadline" in data:
        o.customer_delay_deadline = data["customer_delay_deadline"]
    if "is_customer_delayed" in data:
        if data["is_customer_delayed"]:
            if not o.customer_delay_deadline and not order_flags.shipping_month(o):
                raise HTTPException(422, "标记客户延期时必须填写延期后的截止日期")
            o.is_customer_delayed = True
            o.is_remote_ship = False
        else:
            o.is_customer_delayed = False
            o.customer_delay_deadline = None
    if "is_remote_ship" in data:
        o.is_remote_ship = bool(data["is_remote_ship"])
        if o.is_remote_ship:
            o.is_customer_delayed = False
            o.customer_delay_deadline = None
    keyword_transition = remote_report_service.capture_transition(o, was_remote=was_remote)
    db.commit()
    transition = None
    if not was_remote and order_flags.is_remote(o):
        from app.services import order_sheet_archive_service as osa
        transition = osa.void_remote_pushed(db, order_nos={o.order_no})
        osa.assign_remote_seqs(db)
        db.refresh(o)
    remote_report = (
        remote_report_service.send_pending_reminders(db)
        if keyword_transition else None
    )
    return {"ok": True, "id": o.id, "order_label": order_flags.factory_label(o),
            "remote_transition": transition, "remote_report": remote_report}


@router.post("/{order_id}/repush-factory")
def repush_factory(order_id: int, db: Session = Depends(get_db)):
    """工厂生产看板「重推给工厂」: 删旧下单图 → 按最新数据/备注重新生成 → 推工厂群 (用户 2026-07-09)。
    用于工厂没收到 / 改了备注要重发; 远期挂起/取消/退款/样品单会被拒绝。"""
    o = db.get(Order, order_id)
    if not o:
        raise HTTPException(404, "order not found")
    from app.services import order_sheet_archive_service as osa
    r = osa.repush_to_factory(db, o.order_no)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "重推失败(工厂群未配置或推送失败)")
    from app.services import order_post_push_audit
    checked = order_post_push_audit.attach(db, r, only_order_nos={o.order_no})
    r["ok"] = bool(r["ok"] and checked["ok"])
    return r


class LegacySingleLineDeliveryRequest(BaseModel):
    expected_order_no: str
    sub_order_no: str
    dry_run: bool = True


@router.post("/{order_id}/deliver-unsent-legacy-single-line")
def deliver_unsent_legacy_single_line(
    order_id: int, request: LegacySingleLineDeliveryRequest, db: Session = Depends(get_db),
):
    """Explicit, one-order recovery; preserves the old baseline and never scans peers."""
    order = db.get(Order, order_id)
    if order is None:
        raise HTTPException(404, "order not found")
    if order.order_no != request.expected_order_no:
        raise HTTPException(409, "order identity changed")
    from app.services import order_sheet_archive_service as sheets
    return sheets.deliver_unsent_legacy_single_line(
        db, order_no=order.order_no, sub_order_no=request.sub_order_no,
        dry_run=request.dry_run,
    )


class CostLineOut(BaseModel):
    material_code: str
    material_name: Optional[str]
    qty_per_product: _Decimal
    unit_price: Optional[_Decimal]
    line_cost: Optional[_Decimal]
    missing_price: bool


class CostBreakdownOut(BaseModel):
    order_no: str
    sku_code: Optional[str]
    qty: int
    unit_cost: _Decimal
    total_cost: _Decimal
    resolved: bool
    missing_price_count: int
    cost_incomplete: bool = False
    note: Optional[str]
    lines: list[CostLineOut]


def _bd_to_out(bd: "order_cost_service.CostBreakdown") -> CostBreakdownOut:
    return CostBreakdownOut(
        order_no=bd.order_no,
        sku_code=bd.sku_code,
        qty=bd.qty,
        unit_cost=bd.unit_cost,
        total_cost=bd.total_cost,
        resolved=bd.resolved,
        missing_price_count=bd.missing_price_count,
        cost_incomplete=bd.cost_incomplete,
        note=bd.note,
        lines=[CostLineOut(**ln.__dict__) for ln in bd.lines],
    )


@router.post("/recompute-costs", response_model=dict)
def recompute_all_costs(only_missing: bool = True, db: Session = Depends(get_db)):
    """批量反推理论成本 (按 BOM × 物料单价). only_missing 仅补空值."""
    result = order_cost_service.recompute_all(db, only_missing=only_missing)
    db.commit()
    return result


@router.post("/normalize-statuses", response_model=dict)
def normalize_statuses(db: Session = Depends(get_db)):
    """把订单的中文/遗留状态(等待买家付款/交易成功/confirmed…)批量回填为枚举。

    修「看板推进报错: 不是合法迁移」+ 让按状态门的统计纳入这些历史单。
    """
    from app.services import order_service
    result = order_service.normalize_all_statuses(db)
    db.commit()
    return result


@router.post("/backfill-theoretical-cost", response_model=dict)
def backfill_theoretical_cost(
    only_missing: bool = True, skip_closed: bool = True, db: Session = Depends(get_db),
):
    """用定价表会计总成本回填理论成本 (单一真值来源, 与 BOM 反推互补).

    适合冷启动/缺 BOM 的订单。skip_closed 跳过 cancelled 订单。
    """
    result = order_cost_service.backfill_theoretical_from_pricing(
        db, only_missing=only_missing, skip_closed=skip_closed,
    )
    db.commit()
    return result


@router.post("/rederive-refill-flags", response_model=dict)
def rederive_refill_flags(recompute_cost: bool = True, db: Session = Depends(get_db)):
    """以补单记录为准重判「是否补单」, 顺带重算改动订单的理论成本。返回明细供复核。"""
    r = order_sync_service.rederive_refill_flags(db, recompute_cost=recompute_cost)
    db.commit()
    return {
        "scanned": r.scanned, "flagged": r.flagged, "unflagged": r.unflagged,
        "flagged_orders": r.flagged_orders[:200],
        "unflagged_orders": r.unflagged_orders[:200],
    }


@router.get("/cost-completeness", response_model=dict)
def cost_completeness(db: Session = Depends(get_db)):
    """成本完整性体检: 列出定价表关键成本列为空(未知/待补)的 SKU, 供前端标「成本不完整」。"""
    return order_cost_service.cost_completeness_scan(db)


@router.post("/backfill-compensation", response_model=dict)
def backfill_compensation(db: Session = Depends(get_db)):
    """把售后表赔付按平台订单号聚合, 回写 Order.compensation_fee。"""
    r = order_sync_service.backfill_compensation_from_aftersales(db)
    db.commit()
    return {
        "aftersales_scanned": r.aftersales_scanned,
        "orders_updated": r.orders_updated,
        "total_compensation": str(r.total_compensation),
    }


@router.post("/backfill-warehouse", response_model=dict)
def backfill_warehouse(db: Session = Depends(get_db)):
    """对 warehouse 为空的存量订单自动填充仓库 (样块/补单→杭州, 其余→江西仓库)。幂等。"""
    n = order_sync_service.backfill_warehouse(db)
    db.commit()
    return {"updated": n, "message": f"已回填 {n} 条订单的发货仓库"}


@router.post("/mark-custom-sku", response_model=dict)
def mark_custom_sku(db: Session = Depends(get_db)):
    """微定制订单 SKU 追加「-改」后缀 (is_custom=True 且未标注的)。幂等。"""
    n = order_sync_service.mark_custom_sku_suffix(db)
    db.commit()
    return {"updated": n, "message": f"已为 {n} 条微定制订单 SKU 添加「-改」后缀"}


@router.get("/{order_id}/cost-breakdown", response_model=CostBreakdownOut)
def get_cost_breakdown(order_id: int, db: Session = Depends(get_db)):
    """反推过程可视化: 返回该订单理论成本的逐条物料明细 (不写库)."""
    o = db.get(Order, order_id)
    if not o:
        raise HTTPException(404, "order not found")
    return _bd_to_out(order_cost_service.compute(db, o))


@router.post("/{order_id}/recompute-cost", response_model=CostBreakdownOut)
def recompute_cost(order_id: int, db: Session = Depends(get_db)):
    """反推单条订单理论成本并写回 theoretical_cost (不动 actual_cost)."""
    o = db.get(Order, order_id)
    if not o:
        raise HTTPException(404, "order not found")
    bd = order_cost_service.recompute_and_save(db, o)
    db.commit()
    return _bd_to_out(bd)


@router.post("", response_model=OrderOut, status_code=201)
def create_order(payload: OrderCreate, db: Session = Depends(get_db)):
    existing = db.execute(select(Order).where(Order.order_no == payload.order_no)).scalar_one_or_none()
    if existing:
        raise HTTPException(409, f"order {payload.order_no} already exists")
    o = Order(**payload.model_dump(), status="pending_payment")
    db.add(o)
    db.commit()
    db.refresh(o)
    return o


@router.patch("/{order_id}", response_model=OrderOut)
def update_order(order_id: int, payload: OrderUpdate, db: Session = Depends(get_db)):
    o = db.get(Order, order_id)
    if not o:
        raise HTTPException(404, "order not found")
    if "actual_cost" in payload.model_fields_set and payload.actual_cost != o.actual_cost:
        from app.services.merged_factory_cost import cost_group
        if cost_group(db, o):
            raise HTTPException(409, "合并定制单请在工厂下单表逐单核对整单实账，避免两处金额不一致")
    # 人工编辑 → 统一历史档案 (本路由无登录依赖, actor 记空)
    from app.services import field_change_service
    field_change_service.diff_and_apply(
        db, o, payload.model_dump(exclude_unset=True),
        table="orders", pk=o.order_no, row_label=o.product_name,
        field_labels={"actual_cost": "实际成本", "actual_freight": "实际运费",
                      "buyer_freight": "买家应付邮费",
                      "tracking_no": "快递单号", "carrier": "承运商",
                      "ship_date": "发货日期", "remark": "备注"},
    )
    db.commit()
    db.refresh(o)
    return o


@router.post("/{order_id}/status", response_model=OrderOut)
def change_status(order_id: int, payload: OrderStatusChange, db: Session = Depends(get_db)):
    o = db.get(Order, order_id)
    if not o:
        raise HTTPException(404, "order not found")

    # Plan F2: 取消有活跃工厂单的订单 → 强制二选一 (future=转远期 / release=纯释放)
    if payload.status == "cancelled":
        active_fos = db.execute(
            select(FactoryOrder).where(
                FactoryOrder.source_order_id == o.id,
                FactoryOrder.voided_at.is_(None),
            )
        ).scalars().all()
        if active_fos and payload.disposition not in ("future", "release"):
            raise HTTPException(422, detail={
                "need_disposition": True,
                "message": "该订单有在制工厂单, 取消前必须选择去向: 转远期单(future) 或 纯释放库存(release)",
                "factory_orders": [
                    {"id": f.id, "factory_order_no": f.factory_order_no,
                     "qty": f.qty, "expected_delivery": str(f.expected_delivery or "")}
                    for f in active_fos
                ],
            })
        if active_fos and payload.disposition == "future":
            if not payload.planned_ship_date:
                raise HTTPException(422, detail={
                    "need_disposition": True,
                    "message": "转远期单必须填预计发货日 planned_ship_date",
                })
            from datetime import datetime as _dt, time as _t, timedelta as _td
            activate_at = _dt.combine(payload.planned_ship_date, _t(8, 0)) - _td(days=10)
            from app.services import factory_order_service as _fos, order_event_service
            fut = _fos.create_future_order(
                db, base_order_no=o.order_no, activate_at=activate_at,
                platform=o.platform or "淘宝", product_code=o.product_code,
                sku=o.sku, qty=o.qty or 1, customer_name=o.customer_name,
                remark=f"远期订单 (原单 {o.order_no} 取消转远期, 预计发货 {payload.planned_ship_date})",
            )
            order_event_service.record(
                db, order_id=o.id, kind="disposition",
                actor=payload.actor or "user",
                summary=f"取消转远期: 派生 {fut.order_no}, {activate_at:%Y-%m-%d} 自动激活重锁",
            )
        elif active_fos and payload.disposition == "release":
            from app.services import order_event_service
            order_event_service.record(
                db, order_id=o.id, kind="disposition",
                actor=payload.actor or "user",
                summary="取消纯释放: 工厂单作废, 锁定库存全部释放",
            )

    try:
        order_service.transition(
            db, o, payload.status, actor=payload.actor,
            force=payload.force or payload.confirmed,   # 看板拖拽=人工敲定, 允许任意方向(含回拖纠错)
            quiet=payload.confirmed,                     # 看板拖拽不写"强制迁移"异常, 免刷屏
        )
    except order_service.InvalidStatusTransition as e:
        raise HTTPException(400, str(e)) from e
    if payload.confirmed:
        o.kanban_confirmed = True   # 看板人工拖拽 → 标记已确定(人工敲定, 区分自动归类)
    db.commit()
    db.refresh(o)
    return o


@router.post("/import-csv", response_model=CsvImportReport)
async def import_csv(file: UploadFile = File(...), db: Session = Depends(get_db)):
    raw = await file.read()
    name = (file.filename or "").lower()
    arch = import_storage.archive(
        db, content=raw, original_name=file.filename or "orders.csv", kind="orders", source="web",
    )
    if name.endswith(".xlsx") or name.endswith(".xls"):
        report = order_import.import_orders_from_xlsx(db, raw)
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gbk", errors="replace")  # 中文 Excel 导出常见
        report = order_import.import_orders_from_csv(db, text)
    summary = {
        "inserted": report.inserted,
        "backfilled": getattr(report, "backfilled", 0),
        "skipped_duplicate": report.skipped_duplicate,
        "skipped_invalid": report.skipped_invalid,
    }
    import_storage.update_summary(db, arch.file.id, summary)
    db.commit()
    return CsvImportReport(
        inserted=report.inserted,
        backfilled=getattr(report, "backfilled", 0),
        skipped_duplicate=report.skipped_duplicate,
        skipped_invalid=report.skipped_invalid,
        errors=report.errors,
        archived_file_id=arch.file.id,
        duplicate_upload=arch.is_duplicate,
    )


class FactorySheetMaterialOut(BaseModel):
    material_code: str
    material_name: Optional[str]
    qty_per_product: _Decimal
    total_qty: _Decimal
    unit: Optional[str]
    spec: Optional[str]
    source: str = "bom"
    note: Optional[str] = None


class FactorySheetWarningOut(BaseModel):
    code: str
    message: str
    severity: str


class FactorySheetOut(BaseModel):
    order_no: str
    sheet_title: str
    order_date: Optional[_date]
    ship_date: Optional[_date]
    product_code: Optional[str]
    product_name: Optional[str]
    sku: Optional[str]
    sku_code: Optional[str]
    image_url: Optional[str]
    material_desc: Optional[str]
    dimension_desc: Optional[str]
    customer_name: Optional[str]
    customer_phone: Optional[str]
    customer_address: Optional[str]
    qty: int
    remark: Optional[str]
    materials: list[FactorySheetMaterialOut]
    is_custom_variant: bool
    dimension_changes: Optional[dict]
    warnings: list[FactorySheetWarningOut]
    # 下单图规范化 + 图库配图 (FactorySheet 新增字段, 此前漏传导致订单详情页"无产品图")
    ship_eta_auto: bool = False
    size_info: Optional[str] = None
    production_note: Optional[str] = None
    gallery_main_image: Optional[str] = None
    sku_image: Optional[str] = None
    main_material: Optional[str] = None    # 主材介绍 (图4: 下单图先写主材)
    aux_material: Optional[str] = None     # 辅材介绍 (图4: 再写辅材)


@router.post("/{order_id}/generate-factory-order")
def generate_factory_order(order_id: int, db: Session = Depends(get_db)):
    """业务需求 2/3: 从平台 Order 自动派生 FactoryOrder + 锁 BOM 库存.

    幂等. 已生成时返回已有的 FactoryOrder. 缺货时仍会创建工厂单, 但同时生成 critical Alert。
    """
    from app.services import factory_order_service
    o = db.get(Order, order_id)
    if not o:
        raise HTTPException(404, "order not found")
    if o.is_historical:
        raise HTTPException(400, "历史订单不参与工厂派生")
    try:
        fo, lock = factory_order_service.generate_factory_order_for(db, o)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.commit()
    return {
        "factory_order_id": fo.id,
        "factory_order_no": fo.factory_order_no,
        "locked_lines": lock.locked_lines,
        "shortages": lock.shortages,
        "alerts_created": lock.alerts_created,
    }


class CreateFutureOrderIn(BaseModel):
    base_order_no: str
    activate_at: str   # ISO datetime
    product_code: Optional[str] = None
    sku: Optional[str] = None
    qty: int = 1
    customer_name: Optional[str] = None
    remark: Optional[str] = None
    platform: str = "淘宝"


class GenerateOrderDetailsIn(BaseModel):
    order_nos: Optional[list[str]] = None   # 留空 = 全部订单
    only_missing: bool = True


@router.post("/generate-order-details")
def generate_order_details(payload: GenerateOrderDetailsIn, db: Session = Depends(get_db)):
    """订单细节表自动生成 — 从 订单 + BOM 联表推导, 不再手工导入.

    order_nos 留空则处理全部订单; only_missing=True 时跳过已生成的行 (增量幂等)。
    """
    from app.services import order_detail_service
    report = order_detail_service.generate(
        db, order_nos=payload.order_nos, only_missing=payload.only_missing,
    )
    db.commit()
    return {
        "orders_scanned": report.orders_scanned,
        "orders_matched": report.orders_matched,
        "details_created": report.details_created,
        "details_skipped": report.details_skipped,
        "orders_no_bom": report.orders_no_bom[:50],   # 截断, 避免响应过大
        "orders_no_bom_count": len(report.orders_no_bom),
        "orders_no_product": report.orders_no_product,
    }


@router.post("/future")
def create_future_order(payload: CreateFutureOrderIn, db: Session = Depends(get_db)):
    """业务需求 10 选项 A: 派生一个 30 天后激活的远期订单."""
    from datetime import datetime as _dt
    from app.services import factory_order_service
    try:
        activate = _dt.fromisoformat(payload.activate_at)
    except ValueError:
        raise HTTPException(400, "activate_at 不是合法 ISO 时间")
    o = factory_order_service.create_future_order(
        db,
        base_order_no=payload.base_order_no,
        activate_at=activate,
        platform=payload.platform,
        product_code=payload.product_code,
        sku=payload.sku,
        qty=payload.qty,
        customer_name=payload.customer_name,
        remark=payload.remark,
    )
    db.commit()
    return {"id": o.id, "order_no": o.order_no, "activate_at": o.activate_at.isoformat()}


class VoidFactoryOrderIn(BaseModel):
    reason: str


class OrderEventOut(BaseModel):
    id: int
    order_id: int
    kind: str
    actor: Optional[str]
    summary: str
    detail: Optional[str]
    context_json: Optional[dict]
    created_at: str


@router.get("/{order_id}/timeline", response_model=list[OrderEventOut])
def get_order_timeline(order_id: int, db: Session = Depends(get_db)):
    """Phase 8 Tier 1 #2: 订单全生命周期时间轴 (状态变化 + 工厂单 + 库存锁定 + 退货 + 评论)."""
    from app.services import order_event_service
    events = order_event_service.list_for_order(db, order_id)
    return [
        OrderEventOut(
            id=e.id, order_id=e.order_id, kind=e.kind, actor=e.actor,
            summary=e.summary, detail=e.detail,
            context_json=e.context_json,
            created_at=e.created_at.isoformat(),
        )
        for e in events
    ]


class CommentIn(BaseModel):
    text: str


@router.post("/{order_id}/comments", response_model=OrderEventOut)
def add_comment(order_id: int, payload: CommentIn,
                db: Session = Depends(get_db)):
    """Phase 8: 在订单时间轴留评论."""
    if not payload.text.strip():
        raise HTTPException(400, "评论不能为空")
    from app.services import order_event_service
    e = order_event_service.record(
        db, order_id=order_id, kind="comment",
        actor="user", summary=payload.text.strip()[:200],
        detail=payload.text.strip(),
    )
    db.commit()
    return OrderEventOut(
        id=e.id, order_id=e.order_id, kind=e.kind, actor=e.actor,
        summary=e.summary, detail=e.detail, context_json=e.context_json,
        created_at=e.created_at.isoformat(),
    )


@router.post("/factory-orders/{factory_order_id}/void")
def void_factory_order(
    factory_order_id: int, payload: VoidFactoryOrderIn, db: Session = Depends(get_db),
):
    """业务需求 11: 作废一个工厂下单单 (会同时释放锁定库存)."""
    from app.services import factory_order_service
    fo = factory_order_service.void_factory_order(
        db, factory_order_id, reason=payload.reason,
    )
    if fo is None:
        raise HTTPException(404, "factory order not found")
    db.commit()
    return {
        "id": fo.id,
        "factory_order_no": fo.factory_order_no,
        "voided_at": fo.voided_at.isoformat() if fo.voided_at else None,
        "voided_reason": fo.voided_reason,
    }


@router.get("/{order_id}/factory-sheet", response_model=FactorySheetOut)
def get_factory_sheet(order_id: int, db: Session = Depends(get_db)):
    """业务需求 §1: 生成制单图数据 (前端渲染打印).

    自动拉 BOM 物料明细 + 加密地址检测 + 定制变更信息。
    """
    try:
        sheet = factory_sheet.build(db, order_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    return FactorySheetOut(
        order_no=sheet.order_no,
        sheet_title=sheet.sheet_title,
        order_date=sheet.order_date,
        ship_date=sheet.ship_date,
        product_code=sheet.product_code,
        product_name=sheet.product_name,
        sku=sheet.sku,
        sku_code=sheet.sku_code,
        image_url=sheet.image_url,
        material_desc=sheet.material_desc,
        dimension_desc=sheet.dimension_desc,
        customer_name=sheet.customer_name,
        customer_phone=sheet.customer_phone,
        customer_address=sheet.customer_address,
        qty=sheet.qty,
        remark=sheet.remark,
        materials=[FactorySheetMaterialOut(**m.__dict__) for m in sheet.materials],
        is_custom_variant=sheet.is_custom_variant,
        dimension_changes=sheet.dimension_changes,
        warnings=[FactorySheetWarningOut(**w.__dict__) for w in sheet.warnings],
        ship_eta_auto=sheet.ship_eta_auto,
        size_info=sheet.size_info,
        production_note=sheet.production_note,
        gallery_main_image=sheet.gallery_main_image,
        sku_image=sheet.sku_image,
        main_material=sheet.main_material,
        aux_material=sheet.aux_material,
    )


@router.post("/{order_id}/confirm-tracking", response_model=OrderOut)
def confirm_tracking(order_id: int, db: Session = Depends(get_db)):
    """双核对签收: 物流确认 (有物流单号 + 人工确认快递已派送)."""
    o = db.get(Order, order_id)
    if not o:
        raise HTTPException(404, "order not found")
    o.tracking_confirmed = True
    _check_signoff(db, o)
    db.commit()
    db.refresh(o)
    return o


@router.post("/{order_id}/confirm-manual", response_model=OrderOut)
def confirm_manual(order_id: int, db: Session = Depends(get_db)):
    """双核对签收: 人工确认签收 (客户反馈/内部确认)."""
    o = db.get(Order, order_id)
    if not o:
        raise HTTPException(404, "order not found")
    o.manual_confirmed = True
    _check_signoff(db, o)
    db.commit()
    db.refresh(o)
    return o


def _check_signoff(db, o: Order) -> None:
    """两个核对都完成 → 状态迁移到 signed + 自愈遗留异常; 缺一 → 标记有疑问并写异常(幂等)."""
    from datetime import datetime, timezone
    from app.models.exception import DataException

    open_q = db.query(DataException).filter_by(
        source_table="orders", source_pk=str(o.id),
        exception_type="signoff_questioned", status="open",
    )
    if o.tracking_confirmed and o.manual_confirmed:
        o.signoff_questioned = False
        # 自愈: 两核对补齐后解除该订单遗留的签收疑问异常
        for exc in open_q.all():
            exc.status = "resolved"
            exc.resolved_by = "auto_signoff"
            exc.resolved_at = datetime.now(timezone.utc).isoformat()
        if o.status == "shipped":
            try:
                order_service.transition(db, o, "signed", actor="auto_signoff")
            except order_service.InvalidStatusTransition:
                pass
    else:
        o.signoff_questioned = True
        if not open_q.first():  # 幂等: 已有 open 的不重复堆积
            exception_service.record(
                db,
                source_table="orders",
                source_pk=o.id,
                exception_type="signoff_questioned",
                severity="warning",
                description=f"订单 {o.order_no} 签收核对未完整: 物流确认={o.tracking_confirmed}, 人工确认={o.manual_confirmed}。",
                suggestion_action="请完成物流确认和人工确认两个核对环节。",
                context={"order_no": o.order_no, "tracking_confirmed": o.tracking_confirmed, "manual_confirmed": o.manual_confirmed},
            )


# -------- 粘贴消息转订单变更 --------

class ParseMessageIn(BaseModel):
    text: str


class ParseMessageOut(BaseModel):
    order_no: Optional[str]
    changes: dict
    confidence: float
    raw_text: str
    ai_available: bool


class ApplyMessageChangeIn(BaseModel):
    changes: dict
    actor: str = "operator"


@router.post("/parse-message-change", response_model=ParseMessageOut)
def parse_message_change(payload: ParseMessageIn, db: Session = Depends(get_db)):
    """将粘贴的自然语言消息解析为订单变更字段。

    AI 可用时使用 AI 解析; 不可用时正则兜底提取订单号。
    返回结果后由前端展示确认, 再调 /{order_id}/apply-message-change 落库。
    """
    result = order_message_service.parse_change(db, payload.text)
    return ParseMessageOut(**result)


@router.post("/{order_id}/apply-message-change", response_model=OrderOut)
def apply_message_change(
    order_id: int,
    payload: ApplyMessageChangeIn,
    db: Session = Depends(get_db),
):
    """将解析出的变更字段应用到指定订单 (写库 + 记录操作事件)。"""
    try:
        o = order_message_service.apply_change(
            db, order_id=order_id, changes=payload.changes, actor=payload.actor,
        )
    except ValueError as e:
        raise HTTPException(404, str(e))
    db.commit()
    db.refresh(o)
    return o


# -------- 千牛订单 Excel 快捷导入 --------

# 千牛后台导出的 Excel 固定列名 → Order 字段
_QIANNIU_COLUMN_MAP = {
    "订单编号": "order_no",
    "子订单编号": "order_no",   # fallback
    "买家昵称": "customer_name",
    "买家": "customer_name",
    "收货人姓名": "customer_name",
    "联系手机": "customer_phone",
    "手机": "customer_phone",
    "收货地址": "customer_address",
    "省": None,  # 忽略
    "市": None,
    "区": None,
    "下单时间": "order_date",
    "付款时间": "order_date",
    "宝贝名称": "product_name",
    "商品名称": "product_name",
    "商家编码": "product_code",
    "商品编码": "product_code",
    "购买数量": "qty",
    "数量": "qty",
    "实付金额": "paid_amount",
    "买家实付金额": "paid_amount",
    "快递公司": "carrier",
    "物流公司": "carrier",
    "运单号": "tracking_no",
    "快递单号": "tracking_no",
    "发货时间": "ship_date",
    "备注": "remark",
    "买家留言": "remark",
    "卖家备注": "remark",
}


class QianiuImportResult(BaseModel):
    inserted: int
    skipped_duplicate: int
    skipped_invalid: int
    errors: list[str]


@router.get("/import-qianniu/template.csv")
def qianniu_template():
    """下载千牛订单导入模板 (与千牛后台导出格式对齐的空白 CSV)。"""
    buf = io.StringIO()
    buf.write("﻿")  # BOM
    csv.writer(buf).writerow([
        "订单编号", "买家昵称", "联系手机", "收货地址",
        "下单时间", "宝贝名称", "商家编码", "购买数量",
        "实付金额", "快递公司", "运单号", "发货时间", "买家留言",
    ])
    return StreamingResponse(
        iter([buf.getvalue().encode("utf-8")]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=qianniu_orders_template.csv"},
    )


@router.post("/import-qianniu", response_model=QianiuImportResult)
async def import_qianniu_orders(
    file: UploadFile = File(...),
    platform: str = Query("淘宝", description="平台名称 (淘宝/天猫/…)"),
    db: Session = Depends(get_db),
):
    """千牛订单导出 CSV/Excel 快捷导入。

    列名与千牛后台批量导出格式自动匹配 (无需手动配置列映射)。
    重复订单号跳过, 自动设置 status=paid, platform=淘宝 (可覆盖)。
    """
    raw = await file.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gbk", errors="replace")

    # 注入千牛列名到 order_import 的 COLUMN_ALIASES, 再调用通用导入
    from app.services import order_import as _oi
    original = dict(_oi.COLUMN_ALIASES)
    # 注入千牛列名
    for qn_col, field_name in _QIANNIU_COLUMN_MAP.items():
        if field_name and qn_col not in _oi.COLUMN_ALIASES:
            _oi.COLUMN_ALIASES[qn_col] = field_name
    # 确保 platform 列名可以被识别
    if "平台" not in _oi.COLUMN_ALIASES:
        _oi.COLUMN_ALIASES["平台"] = "platform"

    try:
        report = _oi.import_orders_from_csv(db, text)
    finally:
        # 恢复原始别名表 (避免并发污染)
        _oi.COLUMN_ALIASES.clear()
        _oi.COLUMN_ALIASES.update(original)

    db.commit()
    return QianiuImportResult(
        inserted=report.inserted,
        skipped_duplicate=report.skipped_duplicate,
        skipped_invalid=report.skipped_invalid,
        errors=report.errors,
    )


# -------- 淘宝订单多格式自动识别导入 --------

class TaobaoImportResult(BaseModel):
    detected_format: str
    inserted: int
    updated: int = 0
    skipped_duplicate: int
    skipped_invalid: int
    needs_review: int
    multi_line_orders: int
    errors: list[str]
    warnings: list[str]


@router.get("/import-taobao/detect")
async def detect_taobao_format(file: UploadFile = File(...)):
    """仅识别订单文件格式, 不入库 (上传前预检)。"""
    raw = await file.read()
    fmt = taobao_order_import.detect_format(file.filename or "", raw)
    labels = {
        "qianniu_multi": "千牛后台多表导出 (订单报表/销售明细/发货报表)",
        "sales_detail": "销售明细表 (子订单/主订单/商品属性)",
        "order_master": "订单总表格式 (请用智能导入/CSV导入)",
        "unknown": "无法识别",
    }
    return {"detected_format": fmt, "label": labels.get(fmt, fmt)}


@router.post("/import-taobao", response_model=TaobaoImportResult)
async def import_taobao(
    file: UploadFile = File(...),
    platform: str = Query("淘宝", description="平台名称"),
    force_format: Optional[str] = Query(None, description="强制格式: qianniu_multi/sales_detail"),
    db: Session = Depends(get_db),
):
    """淘宝订单自动识别导入 (两种导出格式)。

    - **千牛后台多表 Excel**: 订单报表 + 销售明细 + 发货报表, 三表按订单号关联
    - **销售明细 CSV/Excel**: 子订单编号/主订单编号/商品属性... (GBK 或 UTF-8)

    自动识别格式, 商家编码 PPS→P 还原, 商品属性提取 SKU,
    订单号科学计数法损坏自动标注, 重复订单号跳过。
    """
    raw = await file.read()
    rep = taobao_order_import.import_taobao_orders(
        db, file.filename or "", raw, platform=platform, force_format=force_format
    )
    return TaobaoImportResult(
        detected_format=rep.detected_format,
        inserted=rep.inserted,
        updated=rep.updated,
        skipped_duplicate=rep.skipped_duplicate,
        skipped_invalid=rep.skipped_invalid,
        needs_review=rep.needs_review,
        multi_line_orders=rep.multi_line_orders,
        errors=rep.errors,
        warnings=rep.warnings,
    )


# -------- 工厂单每日汇总 (手动触发) --------

@router.post("/factory-daily-summary")
def factory_daily_summary(db: Session = Depends(get_db)):
    """手动触发: 汇总今日待生产订单 (paid 状态且无工厂单) 并推送。"""
    from app.services import factory_summary_service
    return factory_summary_service.daily_summary(db)


@router.post("/scan-custom-specs")
def scan_custom_specs(db: Session = Depends(get_db)):
    """扫描"缺定制需求(尺寸/规格)"的定制订单 → 异常分类 custom_order_missing_spec。

    补全需求后这些单可用系统定制定价精确核算工厂成本(现金流工厂结算预估更准)。
    """
    from app.services import custom_order_spec_service
    result = custom_order_spec_service.scan(db)
    db.commit()
    return result


# ─────────────────────── 订单配件清单 + 物流追踪 ─────────────────────── #


class AccessoryItemOut(BaseModel):
    id: int
    order_id: int
    order_no: str
    material_code: str
    material_name: Optional[str]
    qty_required: _Decimal
    unit: Optional[str]
    is_factory_provided: bool
    source: str
    status: str
    tracking_no: Optional[str]
    carrier_code: Optional[str]
    carrier_name: Optional[str]
    tracking_last_status: Optional[str]
    tracking_updated_at: Optional[str] = None
    tracking_events: Optional[list] = None
    alert_level: Optional[str]
    alert_reason: Optional[str]
    remark: Optional[str]
    part_purchase_id: Optional[int] = None

    @classmethod
    def from_model(cls, m) -> "AccessoryItemOut":
        return cls(
            id=m.id, order_id=m.order_id, order_no=m.order_no,
            material_code=m.material_code, material_name=m.material_name,
            qty_required=m.qty_required, unit=m.unit,
            is_factory_provided=m.is_factory_provided, source=m.source, status=m.status,
            tracking_no=m.tracking_no, carrier_code=m.carrier_code, carrier_name=m.carrier_name,
            tracking_last_status=m.tracking_last_status,
            tracking_updated_at=m.tracking_updated_at.isoformat() if m.tracking_updated_at else None,
            tracking_events=m.tracking_events,
            alert_level=m.alert_level, alert_reason=m.alert_reason, remark=m.remark,
            part_purchase_id=m.part_purchase_id,
        )


@router.get("/{order_id}/accessories/bom-status")
def accessory_bom_status(order_id: int, db: Session = Depends(get_db)):
    """只读返回精确规格 BOM 是否明确及须保留人工核对的采购行。"""
    from app.services import accessory_checklist_service
    try:
        return accessory_checklist_service.bom_match_status(db, order_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@router.get("/{order_id}/accessories", response_model=list[AccessoryItemOut])
def list_accessories(order_id: int, db: Session = Depends(get_db)):
    """订单配件清单 (BOM 自动 + 客户备注新增)。首次访问自动按 BOM 生成。"""
    from app.services import accessory_checklist_service
    items = accessory_checklist_service.get_checklist(db, order_id)
    if not items:
        accessory_checklist_service.generate_for_order(db, order_id)
        items = accessory_checklist_service.get_checklist(db, order_id)
    return [AccessoryItemOut.from_model(m) for m in items]


@router.post("/{order_id}/accessories/regenerate", response_model=list[AccessoryItemOut])
def regenerate_accessories(order_id: int, db: Session = Depends(get_db)):
    """按当前 BOM 重新对齐配件清单: 刷新名字/数量、删掉不在 BOM 里的串料行、补齐缺失。

    保留客户备注行与已填的采购/物流进度。用于修复历史脏数据(如一个 sku_code 串了多产品的料)。
    """
    from app.services import accessory_checklist_service
    try:
        items = accessory_checklist_service.resync_for_order(db, order_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    return [AccessoryItemOut.from_model(m) for m in items]


class AccessoryItemUpdate(BaseModel):
    status: Optional[str] = None
    tracking_no: Optional[str] = None
    carrier_code: Optional[str] = None
    carrier_name: Optional[str] = None
    remark: Optional[str] = None
    part_purchase_id: Optional[int] = None


@router.patch("/accessories/{item_id}", response_model=AccessoryItemOut)
def update_accessory(item_id: int, payload: AccessoryItemUpdate, db: Session = Depends(get_db),
                     user=Depends(get_current_user)):
    """更新配件行 (状态/快递单号/承运商/备注)。填快递单号会自动升级为运输中。"""
    from app.services import accessory_checklist_service
    if 'part_purchase_id' in payload.model_fields_set and user.role not in ('admin','operator'):
        raise HTTPException(403, '采购成本关联需要管理员或操作员')
    try:
        item = accessory_checklist_service.update_item(db, item_id,
            **payload.model_dump(exclude_unset=True), actor=user.username)
    except ValueError as e:
        db.rollback()
        raise HTTPException(422, str(e)) from e
    return AccessoryItemOut.from_model(item)


@router.get('/{order_id}/purchase-cost-evidence')
def purchase_cost_evidence(order_id: int, db: Session = Depends(get_db),
                           user=Depends(require_role('admin', 'operator'))):
    from app.services.purchase_cost_link_service import order_cost_evidence
    order = db.get(Order,order_id)
    if not order:
        raise HTTPException(404, '订单不存在')
    result = order_cost_evidence(db,order)
    from app.services.order_financials import physical_cost_breakdown
    breakdown = physical_cost_breakdown(order,db)
    applied = breakdown.get('purchase_cost_evidence', {})
    result['application'] = applied.get('application')
    result['applied_delta'] = applied.get('applied_delta', '0.00')
    result['applied_link_keys'] = applied.get('applied_link_keys', [])
    result['physical_cost'] = str(breakdown['final'])
    return result


class FinishedPurchaseLink(BaseModel):
    purchase_id: Optional[int] = None
    qty: _Decimal = _Decimal('1')


@router.put('/{order_id}/finished-purchase-link')
def finished_purchase_link(order_id: int, body: FinishedPurchaseLink, db: Session = Depends(get_db),
                           user=Depends(require_role('admin', 'operator'))):
    from app.services.purchase_cost_link_service import bind, order_cost_evidence
    try:
        bind(db,order_id=order_id,purchase_id=body.purchase_id,qty=body.qty,actor=user.username)
        db.commit()
        return order_cost_evidence(db,db.get(Order,order_id))
    except ValueError as e:
        db.rollback()
        raise HTTPException(422,str(e)) from e


@router.post("/accessories/{item_id}/refresh-tracking", response_model=AccessoryItemOut)
def refresh_accessory_tracking(item_id: int, db: Session = Depends(get_db)):
    """实时查询该配件的物流并回写。未配置物流时返回当前数据 + 提示。"""
    from app.models.order import OrderAccessoryItem
    from app.services import logistics_tracking_service
    try:
        result = logistics_tracking_service.refresh_item(db, item_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    item = db.get(OrderAccessoryItem, item_id)
    out = AccessoryItemOut.from_model(item)
    if not result.get("ok"):
        # 把错误透出给前端 (不持久化), 提示改用手动状态
        out.alert_reason = result.get("error")
    return out


@router.get("/accessories/summary")
def accessories_summary_by_order(db: Session = Depends(get_db)):
    """看板用: 每个订单配件配齐进度 {order_id: {total, done, pending}} (只含已生成配件的订单)。"""
    from app.services import accessory_checklist_service
    return accessory_checklist_service.summary_by_order(db)


@router.get("/accessories/by-component")
def accessories_by_component(
    product: Optional[str] = Query(None, description="按产品搜索: 只看该产品用到的配件及缺口"),
    db: Session = Depends(get_db),
):
    """按配件聚合的采购视图: 还缺哪些配件(待买/已买未到) + 涉及哪些订单。
    product 非空时只统计该产品(名称/编码/SKU/内部名)订单用到的配件。"""
    from app.services import accessory_checklist_service
    return accessory_checklist_service.by_component(db, product=product)


class AccessoryBulkUpdate(BaseModel):
    item_ids: list[int]
    status: Optional[str] = None
    purchase_no: Optional[str] = None
    tracking_no: Optional[str] = None
    self_delivered: Optional[bool] = None


@router.post("/accessories/bulk-update")
def accessories_bulk_update(payload: AccessoryBulkUpdate, db: Session = Depends(get_db),
                            user=Depends(get_current_user)):
    """聚合采购视图里批量标记: 已购买(填采购单号) / 已到货 / 自送 / 物流号。"""
    from app.services import accessory_checklist_service
    if payload.purchase_no is not None and user.role not in ('admin','operator'):
        raise HTTPException(403,'采购关联需要管理员或操作员')
    try:
        n = accessory_checklist_service.bulk_update(
            db, payload.item_ids, status=payload.status, purchase_no=payload.purchase_no,
            tracking_no=payload.tracking_no, self_delivered=payload.self_delivered, actor=user.username,
        )
    except ValueError as e:
        db.rollback()
        raise HTTPException(422,str(e)) from e
    return {"updated": n}


@router.post("/accessories/backfill-all")
def accessories_backfill_all(db: Session = Depends(get_db)):
    """给所有进行中的订单(已付款/已发货/售后)批量生成+对齐配件清单(一次性补全历史单)。"""
    from app.services import accessory_checklist_service
    return accessory_checklist_service.backfill_all(db)


@router.post("/{order_id}/accessories/mark-all-arrived", response_model=list[AccessoryItemOut])
def mark_all_accessories_arrived(order_id: int, db: Session = Depends(get_db)):
    """一键配齐: 把该单所有未到货配件置「已到货」, 清掉缺料报警。"""
    from app.services import accessory_checklist_service
    accessory_checklist_service.mark_all_arrived(db, order_id)
    return [AccessoryItemOut.from_model(m) for m in accessory_checklist_service.get_checklist(db, order_id)]


@router.get("/accessories/pending-summary")
def accessories_pending_summary(db: Session = Depends(get_db)):
    """跨订单配件待办汇总 (有未到货配件的订单, 按紧急程度排序)。"""
    from app.services import accessory_checklist_service
    accessory_checklist_service.refresh_all_alerts(db)
    return {"orders": accessory_checklist_service.get_summary(db)}


# ─── 定制单核对 (推演成本; 工厂成本填入后全覆盖) — 用户拍板 2026-06-17 ──────────
@router.get("/custom-reconcile")
def custom_reconcile(only_missing: bool = True, db: Session = Depends(get_db)):
    """定制单核对: 规则推演 + 已写回(85%/AI)展示。AI 估算走后台「AI 重算兜底」按钮(避免同步超时)。"""
    from app.services import custom_order_reconcile_service as svc
    return svc.list_custom_reconcile(db, only_missing=only_missing)


class _ReconApiUrl(BaseModel):
    url: str = ""


@router.get("/custom-reconcile/external-api")
def get_recon_api(db: Session = Depends(get_db)):
    """读本地 AI 模型地址 (Ollama OpenAI-compat, 复杂定制单估价用)。"""
    from app.services import custom_order_reconcile_service as svc
    from app.services import settings_service
    return {"url": settings_service.get(db, svc.AI_BASE_URL_KEY, env_fallback=False) or ""}


@router.put("/custom-reconcile/external-api")
def put_recon_api(body: _ReconApiUrl, db: Session = Depends(get_db)):
    """配置本地 AI 模型地址 (留空=用默认 PC Ollama)。"""
    from app.services import custom_order_reconcile_service as svc
    from app.services import settings_service
    settings_service.set_value(db, svc.AI_BASE_URL_KEY, body.url.strip(),
                               description="定制单核对: 本地 AI 模型地址 (Ollama OpenAI-compat)")
    db.commit()
    return {"url": body.url.strip()}


@router.post("/{order_id}/apply-projected-cost")
def apply_projected_cost(order_id: int, db: Session = Depends(get_db)):
    """把该单推演成本写回 theoretical_cost (逐单确认; 工厂成本优先, 已有则拒绝)。"""
    from app.services import custom_order_reconcile_service as svc
    res = svc.apply_projected_cost(db, order_id)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "写入失败"))
    return res


@router.post("/custom-reconcile/ai-recompute")
def custom_reconcile_ai_recompute(background_tasks: BackgroundTasks):
    """一键 AI 重算(后台): 缺成本的定制单跑 规则→本地AI→85%, 把 85% 兜底的升级成 AI 估算并写回
    theoretical_cost(规则已算出的不动)。45 单跑 AI 要几分钟 → 后台异步, 立即返回, 完成后刷新看。
    本地模型不可达(PC没开机)→飞书报警 + 维持 85% (用户拍板 2026-06-17)。"""
    from app.services import custom_order_reconcile_service as svc
    background_tasks.add_task(svc.auto_backfill_custom_costs_bg, True)
    return {"started": True, "note": "AI 重算已在后台开始, 约 1-3 分钟, 完成后点刷新查看"}
