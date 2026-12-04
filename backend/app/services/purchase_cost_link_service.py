"""One purchase line, one conserved allocation; no writes to legacy cost fields.

New links opt into evidence review. Missing/changed evidence retains estimates.
Payment proves the purchase, never creates a second expense.
"""
from collections import defaultdict
from decimal import Decimal, ROUND_FLOOR
from sqlalchemy import select
from app.models.order import Order, OrderDetail, OrderAccessoryItem, PartPurchase
from app.models.finance import AlipayFlow
from app.models.inventory import PartReturn
from app.models.pricing import PricingSku
from app.models.pricing_ext import PricingSkuCosts
from app.models.material import Material
from app.models.purchase_cost_link import PurchaseCostLink, PurchaseCostSource, PurchaseCostEvent, PurchasedProduct

CENT = Decimal('.01')
D = lambda v: Decimal(str(v)) if v is not None else Decimal(0)
COMPONENTS = {'岩板':'rock_slab','抽屉轨道':'drawer_rail','灯带':'led_strip','玻璃':'glass',
              '电力轨道':'electric_rail','铁销':'iron_pin','连接片':'connector','mini把手':'mini_handle',
              '装饰条（不锈钢）':'stainless_trim','不锈钢装饰条':'stainless_trim',
              '柜腿':'leg','腿部':'leg','软包':'soft_pack','床铺板':'bed_board',
              '珐琅板背板':'back_panel','洞石岩板背板':'back_panel','洞石饰面板背板':'back_panel',
              '铝合金轨道':'aluminum_rail','餐边柜连接片':'connector'}


def aliases(code):
    from app.services.accessory_checklist_service import _product_code_variants
    return _product_code_variants(code)


def purchased_product(db, order):
    return db.scalar(select(PurchasedProduct).where(PurchasedProduct.product_code.in_(aliases(order.product_code)))) is not None


def has_active_link(db, order_id):
    # Monthly reports inspect thousands of orders; load only link IDs once per transaction.
    transaction = db.get_transaction()
    cached = db.info.get('purchase_cost_active_ids')
    if cached is None or cached[0] is not transaction:
        ids = set(db.scalars(select(PurchaseCostLink.order_id).where(PurchaseCostLink.active.is_(True))))
        cached = (db.get_transaction(), ids)
        db.info['purchase_cost_active_ids'] = cached
    return order_id in cached[1]


def _basis(db, o, item=None):
    """Prove the estimate being removed; never subtract an arbitrary current BOM total."""
    base = {'order_id':o.id,'sku_code':o.sku_code,'qty':str(o.qty),'est_parts':str(o.est_parts),
            'theoretical_cost':str(o.theoretical_cost),'component':None,'estimate':None}
    details=list(db.scalars(select(OrderDetail).where(OrderDetail.order_no==o.order_no,OrderDetail.source=='import')))
    if details and (any(d.sku_code not in aliases(o.sku_code) or d.product_code not in aliases(o.product_code)
                        or d.qty is None or d.qty <= 0 or D(d.refund_amount)>0
                        or d.line_status in ('cancelled','closed') for d in details)
                    or sum(D(d.qty) for d in details)!=D(o.qty)):
        return {**base,'reason':'子单规格、数量或退款与主单不一致，须逐子单核对采购范围'}
    candidates=list(db.scalars(select(PricingSku).where(PricingSku.sku_code.in_(aliases(o.sku_code)))))
    exact=[s for s in candidates if s.sku_code==o.sku_code]
    sku=exact[0] if len(exact)==1 else candidates[0] if len(candidates)==1 else None
    if sku is None or sku.product_code not in aliases(o.product_code):
        return {**base, 'reason':'缺少精确规格定价'}
    from app.services.pricing_version_service import values_at
    historical = values_at(db,sku_code=sku.sku_code,product_code=sku.product_code,on_date=o.order_date)
    if historical is not None:
        # Component costs are not versioned alongside PricingSku. Do not silently use today's split.
        return {**base,'reason':'该订单使用历史定价，缺当时分项凭据；保留原成本'}
    if item is None:
        if not purchased_product(db,o) or sku.factory_cost is None:
            return {**base, 'reason':'不是已确认的外购成品或缺整件成本'}
        if o.actual_cost is not None or D(o.est_parts) != 0 or D(sku.external_parts_cost) != 0:
            return {**base, 'reason':'已有木作或配件成本，整件采购范围须核对'}
        if o.theoretical_cost is None or D(o.theoretical_cost) != D(sku.physical_cost)*D(o.qty):
            return {**base, 'reason':'订单整件估算与精确规格不一致'}
        return {**base,'component':'finished_goods','estimate':str((D(sku.factory_cost)*D(o.qty)).quantize(CENT))}
    from app.services.accessory_checklist_service import _bom_rows_for_order
    rows = _bom_rows_for_order(db,o)
    matches = [r[0] for r in rows if r[0].material_code == item.material_code]
    if len(matches) != 1 or D(matches[0].qty_per_product)*D(o.qty) != D(item.qty_required):
        return {**base, 'reason':'配件数量或精确 BOM 待核'}
    mat = db.scalar(select(Material).where(Material.code==item.material_code))
    if mat is None or mat.price is None:
        return {**base,'reason':'配件估算单价未填写'}
    name = (mat.name or '').split('｜')[-1].strip()
    component = COMPONENTS.get(name)
    costs = db.scalar(select(PricingSkuCosts).where(PricingSkuCosts.sku_code==sku.sku_code))
    allowance = getattr(costs,component,None) if costs and component else None
    if allowance is None:
        return {**base,'reason':'配件未对应精确的定价分项'}
    # A component shared by multiple BOM materials cannot each remove its full allowance.
    competing = []
    for r in rows:
        m = db.scalar(select(Material).where(Material.code==r[0].material_code))
        if m and COMPONENTS.get((m.name or '').split('｜')[-1].strip()) == component:
            competing.append(r[0].material_code)
    estimate = (D(mat.price)*D(item.qty_required)).quantize(CENT)
    if len(competing)!=1 or estimate != (D(allowance)*D(o.qty)).quantize(CENT):
        return {**base,'reason':'BOM金额与定价分项不一致，未替换估算','component':component}
    if o.est_parts is None or D(o.est_parts) != (D(sku.external_parts_cost)*D(o.qty)).quantize(CENT) or estimate > D(o.est_parts):
        return {**base,'reason':'订单配件估算与定价版本不一致','component':component}
    return {**base,'component':component,'estimate':str(estimate),'material_code':item.material_code,
            'material_price':str(mat.price),'required_qty':str(item.qty_required)}


def _sync_related(db, purchase_id):
    from app.services.parts_recon_service import _split_order_nos
    p = db.get(PartPurchase,purchase_id)
    source = db.get(PurchaseCostSource,purchase_id)
    if source is None:
        source = PurchaseCostSource(purchase_id=purchase_id,original_related_orders=p.related_order_no,last_related_orders=p.related_order_no)
        db.add(source)
    if (p.related_order_no or '') != (source.last_related_orders or ''):
        raise ValueError('采购单关联订单已被其他入口修改，请核对后再关联')
    numbers = set(_split_order_nos(source.original_related_orders))
    for link in db.scalars(select(PurchaseCostLink).where(PurchaseCostLink.purchase_id==purchase_id,PurchaseCostLink.active.is_(True))):
        numbers.add(db.get(Order,link.order_id).order_no)
    p.related_order_no = '\n'.join(sorted(numbers)) or None
    source.last_related_orders = p.related_order_no


def bind(db, *, order_id, purchase_id, item=None, qty=None, actor='operator', key=None):
    """Caller commits one transaction. Explicit null unbinds; no cost fields are patched."""
    o = db.scalar(select(Order).where(Order.id==order_id).with_for_update())
    if not o:
        raise ValueError('订单不存在')
    key = key or (f'accessory:{item.id}' if item else f'finished:{order_id}')
    link = db.get(PurchaseCostLink,key)
    old_id = link.purchase_id if link else None
    ids = sorted({v for v in (old_id,purchase_id) if v is not None})
    # Serialize all links to the same purchase to keep allocations and metadata consistent.
    locked = list(db.scalars(select(PartPurchase).where(PartPurchase.id.in_(ids)).order_by(PartPurchase.id).with_for_update()))
    if len(locked) != len(ids):
        raise ValueError('采购单不存在')
    if purchase_id is not None:
        p = next(p for p in locked if p.id==purchase_id)
        if item and (item.order_id!=order_id or item.is_factory_provided or p.material_code!=item.material_code):
            raise ValueError('必须选择同一物料的真实采购明细，工厂提供件不能重复关联外采')
        if not item and not purchased_product(db,o):
            raise ValueError('该产品尚未确认为外购成品')
        if not item and p.material_code not in aliases(o.sku_code):
            raise ValueError('成品采购明细须填写该订单的精确规格编码')
        quantity = D(item.qty_required if item else qty)
        if not quantity.is_finite() or quantity <= 0 or quantity > D(p.qty):
            raise ValueError('分配数量必须大于0且不超过采购数量')
        if not link:
            link=PurchaseCostLink(key=key,order_id=order_id)
            db.add(link)
        link.purchase_id=purchase_id
        link.accessory_item_id=item.id if item else None
        link.kind='accessory' if item else 'finished_goods'
        link.qty=quantity
        link.active=True
        link.basis=_basis(db,o,item)
        link.actor=actor
    elif link:
        link.active=False
        link.actor=actor
    if item:
        item.part_purchase_id=purchase_id
        if purchase_id is not None:
            item.purchase_no=next(p.purchase_no for p in locked if p.id==purchase_id)
        elif old_id is not None and item.purchase_no==next(p.purchase_no for p in locked if p.id==old_id):
            item.purchase_no=None
    db.flush()
    for pid in ids:
        active=list(db.scalars(select(PurchaseCostLink).where(PurchaseCostLink.purchase_id==pid,PurchaseCostLink.active.is_(True))))
        if sum((D(l.qty) for l in active),Decimal(0)) > D(db.get(PartPurchase,pid).qty):
            raise ValueError('这笔采购分配数量已超过采购数量，未保存')
        _sync_related(db,pid)
    db.add(PurchaseCostEvent(link_key=key,actor=actor,data={'old_purchase_id':old_id,'purchase_id':purchase_id,
        'order_id':order_id,'basis':link.basis if link else {},'active':purchase_id is not None}))
    db.flush()
    db.info.pop('purchase_cost_active_ids', None)


def _purchase_evidence(db,p):
    """Each invoice line uses amount, never the repeated invoice total."""
    if p.purchase_no:
        returns = db.scalars(select(PartReturn).where(PartReturn.related_purchase_no == p.purchase_no))
        if any(not p.material_code or not row.material_code or row.material_code == p.material_code for row in returns):
            return '原采购存在退货、报废或维修记录，须核对实际保留范围',None
    if p.amount is None or D(p.amount)<=0:
        return '采购明细金额缺失',None
    if p.payment_status!='paid' or not (p.alipay_flow_no or '').strip():
        return '付款尚未核实',None
    group=list(db.scalars(select(PartPurchase).where(PartPurchase.alipay_flow_no==p.alipay_flow_no)))
    flows=list(db.scalars(select(AlipayFlow).where(AlipayFlow.transaction_no==p.alipay_flow_no,AlipayFlow.amount<0)))
    if len(flows)!=1:
        return '付款流水不存在或不能唯一确定',None
    if any(v.amount is None or D(v.amount)<=0 or v.payment_status!='paid' for v in group):
        return '同一付款含未核明细',None
    identities=[(v.material_code,v.spec,str(v.qty),str(v.amount)) for v in group]
    if len(set(identities))!=len(identities):
        return '同一付款存在重复采购明细，须核对原票',None
    if len(group)>1 and (len({v.source_file_id for v in group})!=1 or p.source_file_id is None):
        return '同一付款对应多份单据，分摊依据待核',None
    if sum((D(v.amount) for v in group),Decimal(0)) != abs(D(flows[0].amount)):
        return '采购明细合计与付款不一致（含运费时须先拆清）',None
    # Same original invoice line imported under another payment cannot be charged twice.
    if p.source_file_id:
        others=list(db.scalars(select(PartPurchase).where(PartPurchase.source_file_id==p.source_file_id,PartPurchase.id!=p.id)))
        if any((v.material_code,v.spec,D(v.qty),D(v.amount))==(p.material_code,p.spec,D(p.qty),D(p.amount)) for v in others):
            return '原票中有重复明细，未重复计费',None
    return None,flows[0].id


def split_amount(amount, weights, keys):
    """Largest-remainder whole-cent allocation, stable ties and no negative shares."""
    amount=D(amount).quantize(CENT)
    weights=[D(w) for w in weights]
    if not keys or len(weights)!=len(keys) or amount<0 or any(w<0 for w in weights):
        raise ValueError('分摊金额或数量无效')
    total=sum(weights,Decimal(0))
    if total==0:
        weights=[Decimal(1)]*len(keys);total=Decimal(len(keys))
    exact=[amount/CENT*w/total for w in weights]
    cents=[int(v.to_integral_value(rounding=ROUND_FLOOR)) for v in exact]
    remaining=int(amount/CENT)-sum(cents)
    ranked=sorted(range(len(keys)),key=lambda i:(-(exact[i]-cents[i]),keys[i]))
    for i in ranked[:remaining]:
        cents[i]+=1
    return [Decimal(v)*CENT for v in cents]


def _allocation(db,p):
    from app.services.parts_recon_service import _split_order_nos
    links=list(db.scalars(select(PurchaseCostLink).where(PurchaseCostLink.purchase_id==p.id,PurchaseCostLink.active.is_(True)).order_by(PurchaseCostLink.key)))
    if not links:
        return {},'尚未关联订单',None
    if sum((D(l.qty) for l in links),Decimal(0)) != D(p.qty):
        return {},'采购数量尚未完整分配，未把整笔金额记到部分订单',None
    orders=[db.get(Order,l.order_id) for l in links]
    if any(o is None or o.status in ('cancelled','pending_payment') or D(o.refund_amount)>0 for o in orders):
        return {},'存在取消、退款或未成交订单，采购归属待核',None
    if set(_split_order_nos(p.related_order_no)) != {o.order_no for o in orders}:
        return {},'清单与采购单的订单关联不一致',None
    for l,o in zip(links,orders):
        if l.accessory_item_id:
            item=db.get(OrderAccessoryItem,l.accessory_item_id)
            if item is None or item.part_purchase_id!=p.id or item.order_id!=o.id or item.material_code!=p.material_code or D(item.qty_required)!=D(l.qty):
                return {},'配件关联或数量发生变化，请重新核对',None
        elif p.material_code not in aliases(o.sku_code) or D(l.qty)!=D(o.qty):
            return {},'成品采购数量与订单不一致',None
    reason,flow_id=_purchase_evidence(db,p)
    if reason:
        return {},reason,None
    amount=D(p.amount).quantize(CENT)
    # Allocate whole cents first, then largest remainders with stable link-key ties.
    # Never concentrate rounded over-allocation into a negative first share.
    shares=split_amount(amount,[l.qty for l in links],[l.key for l in links])
    return {l.key:v for l,v in zip(links,shares)},None,flow_id


def order_cost_evidence(db,order):
    """Read-only contract for legacy and unified finance. No global legacy opt-in."""
    links=list(db.scalars(select(PurchaseCostLink).where(PurchaseCostLink.order_id==order.id,PurchaseCostLink.active.is_(True))))
    result={'order_id':order.id,'purchased_finished_goods':purchased_product(db,order),'entries':[],
            'sku_code':order.sku_code,'order_qty':order.qty,
            'verified_delta':'0.00','status':'unlinked' if not links else 'pending_review'}
    result['unlinked_purchase_items']=[{'item_id':i.id,'purchase_no':i.purchase_no,
        'reason':'仅登记采购单号，尚未匹配同料号的真实采购明细'} for i in db.scalars(select(OrderAccessoryItem).where(
            OrderAccessoryItem.order_id==order.id, OrderAccessoryItem.part_purchase_id.is_(None),
            OrderAccessoryItem.purchase_no.isnot(None))) if i.purchase_no]
    # Show differences without modifying pricing or treating a partial BOM sum as a full cost.
    from app.services.accessory_checklist_service import _bom_rows_for_order
    rows = _bom_rows_for_order(db,order)
    known=Decimal(0)
    missing=[]
    for row in rows:
        line=row[0]
        if (line.material_code or '').split('-')[0] in ('WD','MW','MP'):
            continue
        mat=db.scalar(select(Material).where(Material.code==line.material_code))
        if mat is None or mat.price is None:
            missing.append(line.material_code)
        else:
            known += D(mat.price)*D(line.qty_per_product)*D(order.qty)
    result['estimate_integrity']={'bom_known_subtotal':str(known.quantize(CENT)),
        'order_parts_estimate':str(order.est_parts) if order.est_parts is not None else None,
        'missing_price_codes':missing,
        'difference':str((D(order.est_parts)-known).quantize(CENT)) if order.est_parts is not None and not missing and rows else None,
        'note':'配件清单与定价估算分开核对；差额不自动加进成本'}
    used=defaultdict(list)
    for link in links:
        p=db.get(PartPurchase,link.purchase_id)
        shares,reason,flow_id=_allocation(db,p)
        item=db.get(OrderAccessoryItem,link.accessory_item_id) if link.accessory_item_id else None
        basis=_basis(db,order,item)
        if not reason:
            reason=basis.get('reason')
        if not reason and basis!=link.basis:
            reason='关联后成本依据已变化，请重新核对关联'
        entry={'link_key':link.key,'purchase_id':p.id,'purchase_no':p.purchase_no,
               'kind':link.kind,'component':basis.get('component'),'qty':str(link.qty),
               'purchase_quantity':str(p.qty),
               'purchase_line_amount':str(p.amount) if p.amount is not None else None,
               'allocation_method':'quantity_largest_remainder_cent_v1',
               'allocated_amount':str(shares[link.key]) if link.key in shares else None,
               'replaced_estimate':basis.get('estimate'),'flow_id':flow_id,
               'source_file_id':p.source_file_id,'status':'pending_review' if reason else 'verified',
               'reason':reason,'basis':basis}
        if link.key in shares:
            floor_cents=int((D(p.amount)/CENT*D(link.qty)/D(p.qty)).to_integral_value(rounding=ROUND_FLOOR))
            entry['allocation_floor_cents']=floor_cents
            entry['allocation_extra_cent']=int(shares[link.key]/CENT)-floor_cents
        result['entries'].append(entry)
        used[entry['component']].append(entry)
    # Multiple purchases must not remove the same complete component estimate twice.
    for component,entries in used.items():
        if component and len(entries)>1:
            for entry in entries:
                entry.update(status='pending_review',reason='同一成本分项关联多笔采购，请核对分批范围')
    delta=sum((D(e['allocated_amount'])-D(e['replaced_estimate']) for e in result['entries'] if e['status']=='verified'),Decimal(0))
    result['verified_delta']=str(delta.quantize(CENT))
    if links and all(e['status']=='verified' for e in result['entries']):
        result['status']='verified'
    return result


def snapshot_cost_evidence(db):
    """Capture the same read-only evidence inside the caller's frozen-source transaction.

    Consumers replay this result alongside the original source tables. They must
    prove their own matching estimate before replacing it, and cannot create an
    expense from the payment a second time.
    """
    from app.services.order_financials import physical_cost_breakdown
    ids=sorted(set(db.scalars(select(PurchaseCostLink.order_id).where(PurchaseCostLink.active.is_(True)))))
    result=[]
    for oid in ids:
        order=db.get(Order,oid)
        if order is None:
            continue
        breakdown=physical_cost_breakdown(order,db,allow_regular_size=False)
        evidence=breakdown.get('purchase_cost_evidence') or order_cost_evidence(db,order)
        result.append({**evidence,'order_no':order.order_no,
            'order_date':order.order_date.isoformat() if order.order_date else None,
            'physical_cost':str(breakdown['final']),
            'applied_delta':evidence.get('applied_delta','0.00'),
            'applied_link_keys':evidence.get('applied_link_keys',[])})
    return result
