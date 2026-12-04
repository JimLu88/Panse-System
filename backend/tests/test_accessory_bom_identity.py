from decimal import Decimal

import pytest
from app.models.bom import BomLine
from app.models.order import Order, OrderAccessoryItem
from app.services import accessory_checklist_service as svc


def seed(db, sku='PPS2625016100199', product='P26250161001'):
    order = Order(platform='淘宝', order_no='sku-isolation', product_code=product,
                  sku_code=sku, qty=2, status='paid')
    db.add(order)
    db.add_all([BomLine(product_code='PPS26250161001', sku_code=f'PPS26250161001{i}',
                        material_code=f'AC-{i}', qty_per_product=Decimal(i)) for i in [11, 12]])
    db.commit()
    return order


@pytest.mark.parametrize('sku', ['PPS2625016100199', 'PPS2625016100113', None, '', ' '])
def test_missing_custom_unfinished_standard_and_no_sku_never_take_other_specs(db_session, sku):
    order = seed(db_session, sku)
    assert svc.generate_for_order(db_session, order.id) == []
    assert svc.bom_match_status(db_session, order.id)['status'] == 'pending_review'


@pytest.mark.parametrize('sku', ['PPS2625016100111', 'P2625016100111'])
def test_exact_sku_and_product_aliases(db_session, sku):
    order = seed(db_session, sku)
    rows = svc.generate_for_order(db_session, order.id)
    assert [(r.material_code, r.qty_required) for r in rows] == [('AC-11', Decimal(22))]
    assert svc.bom_match_status(db_session, order.id)['match_type'] == 'exact'


@pytest.mark.parametrize('generic_sku', [None, '', '  '])
def test_only_genuine_product_common_bom_is_fallback(db_session, generic_sku):
    order = seed(db_session)
    db_session.add_all([
        BomLine(product_code='PPS26250161001', sku_code=generic_sku, sku=' ', material_code='AC-common'),
        BomLine(product_code='PPS26250161001', sku_code=None, sku='1.8米专用', material_code='AC-named'),
    ])
    db_session.commit()
    assert [r.material_code for r in svc.generate_for_order(db_session, order.id)] == ['AC-common']
    assert svc.bom_match_status(db_session, order.id)['match_type'] == 'product_common'


def test_exact_match_wins_over_common_and_unrelated_product(db_session):
    order = seed(db_session, 'PPS2625016100111')
    db_session.add_all([
        BomLine(product_code='PPS26250161001', material_code='AC-common'),
        BomLine(product_code='OTHER', sku_code=order.sku_code, material_code='AC-other'),
    ])
    db_session.commit()
    assert [r.material_code for r in svc.generate_for_order(db_session, order.id)] == ['AC-11']
    order.product_code = 'UNMATCHED'
    db_session.commit()
    assert svc._bom_rows_for_order(db_session, order) == []


def test_missing_product_requires_unambiguous_sku(db_session):
    order = seed(db_session, 'PPS2625016100111', None)
    assert len(svc._bom_rows_for_order(db_session, order)) == 1
    db_session.add(BomLine(product_code='OTHER', sku_code=order.sku_code, material_code='AC-other'))
    db_session.commit()
    assert svc._bom_rows_for_order(db_session, order) == []
    assert svc.bom_match_status(db_session, order.id)['match_type'] == 'ambiguous'


@pytest.mark.parametrize('progress', [
    {'status': '已下单'}, {'purchase_no': 'PO1'}, {'tracking_no': 'YT1'},
    {'tracking_events': [{'status': '已签收'}]}, {'self_delivered': True},
    {'remark': '人工核对过'}, {'part_purchase_id': 123}, {'status': '已到货'},
])
def test_resync_cleans_untouched_wrong_bom_but_preserves_purchases_and_manual(db_session, progress):
    order = seed(db_session)
    kwargs = dict(order_id=order.id, order_no=order.order_no, qty_required=3, status='未采购')
    untouched = OrderAccessoryItem(**kwargs, material_code='AC-11', source='bom')
    protected = OrderAccessoryItem(**{**kwargs, **progress}, material_code='AC-12', source='bom')
    manual = OrderAccessoryItem(**kwargs, material_code='AC-extra', source='客户备注')
    db_session.add_all([untouched, protected, manual]); db_session.commit()
    protected_id = protected.id
    rows = svc.resync_for_order(db_session, order.id)
    assert {r.material_code for r in rows} == {'AC-12', 'AC-extra'}
    assert protected.id == protected_id and protected.qty_required == Decimal(3)
    for key, value in progress.items():
        assert getattr(protected, key) == value
    assert svc.bom_match_status(db_session, order.id)['retained_item_ids'] == [protected_id]
    assert len(svc.resync_for_order(db_session, order.id)) == 2


def test_manual_same_material_not_overwritten_or_duplicated(db_session):
    order = seed(db_session, 'PPS2625016100111')
    manual = OrderAccessoryItem(order_id=order.id, order_no=order.order_no, material_code='AC-11',
                                qty_required=5, source='客户备注', status='运输中', tracking_no='YT1')
    db_session.add(manual); db_session.commit()
    rows = svc.resync_for_order(db_session, order.id)
    assert len(rows) == 1 and rows[0].id == manual.id
    assert rows[0].qty_required == 5 and rows[0].tracking_no == 'YT1'


def test_bom_status_route_is_read_only_and_returns_missing(db_session):
    from app.api.orders import accessory_bom_status
    order = seed(db_session)
    result = accessory_bom_status(order.id, db_session)
    assert result['status'] == 'pending_review'
    assert svc.get_checklist(db_session, order.id) == []
