from datetime import datetime
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, select

from app.api import supplier_bills as api
from app.models.finance import AlipayFlow
from app.models.order import PartPurchase, PurchaseFile
from app.models.supplier import Supplier
from app.models.supplier_bill import SupplierBillPayment, SupplierBillEvent, SupplierBillAttachment
from app.services import supplier_bill_intake as svc


@pytest.fixture()
def db_session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.models import Base
    engine = create_engine('sqlite://', connect_args={'check_same_thread':False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False)() as session:
        yield session
    engine.dispose()


def flow(db, amount='-100', party='玻璃厂', month=10, **extra):
    values = dict(account='企业', transaction_no=uuid4().hex, transaction_time=datetime(2026, month, 5, 12),
                  counterparty=party, amount=Decimal(amount), transaction_type='转账', reconciliation_status='open')
    values.update(extra)
    row = AlipayFlow(**values)
    db.add(row); db.flush()
    return row


def bill(db, amount='100', **extra):
    b = svc.create(db, 'colleague')
    b.data = dict(b.data, supplier_name='玻璃厂', expense_from='2026-08', expense_to='2026-08',
                  period_basis='同事确认8月用料', total_amount=amount, lines=[{'item_name':'玻璃','amount':amount}], **extra)
    db.flush()
    return b


def test_cross_month_exact_payment_is_not_a_new_cost(db_session):
    db = db_session; f = flow(db); b = bill(db)
    before = svc.flow_snapshot(f)
    assert '已自动' in svc.auto_match(db, b, 'test')
    result = svc.detail(db, b)
    assert result['data']['expense_from'] == '2026-08'
    assert result['payment_months'] == ['2026-10']
    assert result['paid_amount'] == '100.00'
    assert svc.flow_snapshot(f) == before
    assert db.scalar(select(func.count()).select_from(PartPurchase)) == 0
    assert '已保留' in svc.auto_match(db, b, 'test')
    assert db.scalar(select(func.count()).select_from(SupplierBillPayment)) == 1


@pytest.mark.parametrize('case', ['wrong_party', 'duplicate', 'masked', 'internal', 'missing_date', 'refund', 'old_order'])
def test_ambiguous_payments_are_not_automatically_claimed(db_session, case):
    db = db_session; b = bill(db)
    kwargs = {}
    if case == 'wrong_party': kwargs['party'] = '另一个人'
    if case == 'masked': kwargs['party'] = '玻**厂'
    if case == 'internal': kwargs['remark'] = '内部划账'
    if case == 'missing_date': kwargs['transaction_time'] = None
    if case == 'old_order': kwargs['related_order_no'] = 'OLD-1'
    f = flow(db, **kwargs)
    if case == 'duplicate': flow(db)
    if case == 'refund': flow(db, amount='100', transaction_no=f.transaction_no, transaction_type='退款')
    svc.auto_match(db, b, 'test')
    assert not db.scalar(select(SupplierBillPayment.id))


def test_split_payments_and_second_possible_combination(db_session):
    db = db_session; b = bill(db)
    flow(db, '-40', month=9); flow(db, '-60', month=10)
    assert '已自动' in svc.auto_match(db, b, 'test')
    assert svc.detail(db, b)['payment_months'] == ['2026-09', '2026-10']
    b2 = bill(db)
    flow(db, '-100'); flow(db, '-30'); flow(db, '-70')
    assert '多种' in svc.auto_match(db, b2, 'test')
    assert not db.scalar(select(SupplierBillPayment.id).where(SupplierBillPayment.bill_id == b2.id))


def test_combined_payment_cannot_be_allocated_twice(db_session):
    db = db_session; f = flow(db, '-200'); b1 = bill(db, '120'); b2 = bill(db, '80')
    svc.save_payments(db, b1, [{'flow_id':f.id,'amount':'120'}], 'c', '同事确认合并付两批')
    svc.save_payments(db, b2, [{'flow_id':f.id,'amount':'80'}], 'c', '同事确认剩余80属于本批')
    b3 = bill(db, '1')
    with pytest.raises(HTTPException, match='409'):
        svc.save_payments(db, b3, [{'flow_id':f.id,'amount':'1'}], 'c', '试图重复')
    assert svc.allocated(db, f.id) == Decimal(200)


def test_stale_flow_or_changed_bill_invalidates_payment(db_session):
    db = db_session; b = bill(db); f = flow(db)
    svc.auto_match(db, b, 'test')
    f.amount = Decimal('-90'); db.flush()
    result = svc.detail(db, b)
    assert result['paid_amount'] == '0'
    assert any('变化' in q['message'] for q in result['questions'])
    f.amount = Decimal('-100'); db.flush()
    b.data = dict(b.data, supplier_name='另一工厂'); db.flush()
    assert svc.detail(db, b)['paid_amount'] == '0'


def test_missing_period_never_uses_payment_or_upload_date(db_session):
    db = db_session; b = bill(db)
    b.data = dict(b.data, expense_from='', expense_to='', period_basis='')
    flow(db); svc.auto_match(db, b, 'test')
    result = svc.detail(db, b)
    assert result['data']['expense_from'] == ''
    assert any(q['field'] == 'expense_from' for q in result['questions'])


def test_line_math_and_batch_total_are_checked(db_session):
    b = bill(db_session)
    b.data = dict(b.data, lines=[{'item_name':'玻璃','qty':'2','unit_price':'30','amount':'65'}])
    questions = svc.detail(db_session,b)['questions']
    assert any('数量×单价' in q['message'] for q in questions)
    assert any('明细加运费' in q['message'] for q in questions)


def test_revision_conflict_and_history(db_session):
    b = bill(db_session); previous = b.revision
    svc.change(db_session,b,'alice','edited',{'note':'费用8月'})
    with pytest.raises(HTTPException) as e: svc.get_bill(db_session,b.id,previous)
    assert e.value.status_code == 409
    assert svc.detail(db_session,b,True)['history'][-1]['actor'] == 'alice'


@pytest.fixture()
def client(db_session, tmp_path, monkeypatch):
    monkeypatch.setenv('DELIVERY_STORAGE_ROOT', str(tmp_path))
    app = FastAPI(); app.include_router(api.router)
    def database():
        try:
            yield db_session
        except Exception:
            db_session.rollback()
            raise
    app.dependency_overrides[api.get_db] = database
    app.dependency_overrides[api.operator] = lambda: SimpleNamespace(username='colleague',role='operator')
    # StaticPool not required: db_session keeps the same connection in tests.
    db_session.connection()
    with TestClient(app) as c: yield c


def image_bytes(color='red'):
    buf = BytesIO(); Image.new('RGB',(16,16),color).save(buf,format='PNG'); return buf.getvalue()


def upload(client,bill_id,revision=1,color='red'):
    return client.post(f'/api/supplier-bills/{bill_id}/attachments?expected_revision={revision}',files={'file':('bill.png',image_bytes(color),'image/png')})


def test_upload_duplicate_and_ocr_failure_preserves_original(client,db_session,monkeypatch):
    from app.services import supplier_bill_ocr
    def fail(*a): raise RuntimeError('not configured secret should not escape')
    monkeypatch.setattr(supplier_bill_ocr,'recognize_original',fail)
    b = client.post('/api/supplier-bills').json()
    r = upload(client,b['id']); assert r.status_code == 200, r.text
    b = r.json(); a=b['attachments'][0]
    response = client.post(f'/api/supplier-bills/{b["id"]}/attachments/{a["id"]}/recognize',json={'expected_revision':b['revision']})
    assert response.status_code == 202, response.text
    b=client.get(f'/api/supplier-bills/{b["id"]}').json(); assert b['attachments'][0]['ocr_state']=='failed'
    assert 'secret' not in response.text
    assert client.get(f'/api/supplier-bills/{b["id"]}/attachments/{a["id"]}/file').content == image_bytes()
    other=client.post('/api/supplier-bills').json()
    duplicate=upload(client,other['id'])
    assert duplicate.status_code==409
    assert duplicate.json()['detail']['bill_id']==b['id']
    assert db_session.scalar(select(func.count()).select_from(SupplierBillAttachment))==1
    assert db_session.scalar(select(func.count()).select_from(PartPurchase))==0


def test_multipage_ocr_does_not_add_totals_or_apply_twice(client, monkeypatch):
    from app.services import supplier_bill_ocr
    monkeypatch.setattr(supplier_bill_ocr,'recognize_original',lambda *a: {'raw':'原始识别','model':'test','proposal':{
        'supplier_name':'玻璃厂','bill_no':'A1','printed_period':'8月','total_amount':'100','freight':'0',
        'lines':[{'item_name':'玻璃','amount':'50'}]}})
    b=client.post('/api/supplier-bills').json()
    for color in ('red','blue'):
        b=upload(client,b['id'],b['revision'],color).json(); a=b['attachments'][-1]
        url=f'/api/supplier-bills/{b["id"]}/attachments/{a["id"]}'
        assert client.post(url+'/recognize',json={'expected_revision':b['revision']}).status_code==202
        b=client.get(f'/api/supplier-bills/{b["id"]}').json()
        b=client.post(url+'/apply-recognition',json={'expected_revision':b['revision']}).json()
        assert b['data']['total_amount']=='100'
        assert b['data']['expense_from']==''
        assert client.post(url+'/apply-recognition',json={'expected_revision':b['revision']}).status_code==409
    assert len(b['data']['lines'])==2
    assert not any('明细加运费' in q['message'] for q in b['questions'])


def test_ocr_does_not_overwrite_manual_data(client, db_session, monkeypatch):
    from app.services import supplier_bill_ocr
    b=client.post('/api/supplier-bills').json(); b=upload(client,b['id']).json(); a=b['attachments'][0]
    def edited_during_ocr(*args):
        archive=svc.get_bill(db_session,b['id']); archive.data=dict(archive.data,note='同事同时填写的说明')
        svc.change(db_session,archive,'other','edited',{}); db_session.commit()
        return {'raw':'OCR','proposal':{'lines':[]}}
    monkeypatch.setattr(supplier_bill_ocr,'recognize_original',edited_during_ocr)
    client.post(f'/api/supplier-bills/{b["id"]}/attachments/{a["id"]}/recognize',json={'expected_revision':b['revision']})
    result=client.get(f'/api/supplier-bills/{b["id"]}').json()
    assert result['data']['note']=='同事同时填写的说明'


def test_file_access_is_scoped_and_invalid_files_rejected(client):
    a=client.post('/api/supplier-bills').json(); a=upload(client,a['id']).json()
    b=client.post('/api/supplier-bills').json()
    assert client.get(f'/api/supplier-bills/{b["id"]}/attachments/{a["attachments"][0]["id"]}/file').status_code==404
    assert client.post(f'/api/supplier-bills/{b["id"]}/attachments?expected_revision=1',files={'file':('test.png',b'not an image','image/png')}).status_code==422


def test_page_permission_and_schema():
    from app.page_permissions import is_user_allowed
    assert not is_user_allowed('operator', ['purchases'], '/api/supplier-bills/123')
    assert is_user_allowed('operator', ['supplier-bills'], '/api/supplier-bills/123/attachments/456/file')
    with pytest.raises(ValueError): api.BillData(expense_from='2026-12',expense_to='2026-08')
    with pytest.raises(ValueError): api.BillData(total_amount='NaN')
    with pytest.raises(ValueError): api.BillData(total_amount='-1')


def test_legacy_references_are_read_only(db_session):
    f=flow(db_session); b=bill(db_session)
    row=PartPurchase(purchase_no='P1',supplier='玻璃厂',material_name='玻璃',qty=1,amount=100,
                     total_amount=100,payment_status='paid',alipay_flow_no=f.transaction_no)
    db_session.add(row);db_session.flush()
    assert '未找到' in svc.auto_match(db_session,b,'test')
    candidates,_=svc.candidates(db_session,b)
    assert any(x['table']=='part_purchases' for x in candidates[0]['existing_references'])
    assert row.payment_status=='paid' and f.reconciliation_status=='open'


def test_filling_unknown_period_retains_original_payment(db_session):
    b = bill(db_session); b.data = dict(b.data, expense_from='',expense_to='')
    flow(db_session); svc.auto_match(db_session,b,'test')
    b.data = dict(b.data,expense_from='2026-08',expense_to='2026-08')
    assert '已补齐' in svc.auto_match(db_session,b,'test')
    assert svc.detail(db_session,b)['paid_amount']=='100.00'


def test_shared_supplier_alias_cannot_auto_match(db_session):
    db_session.add_all([Supplier(name='玻璃厂',alipay_counterparty_keywords=['张三']),
                        Supplier(name='饰面板厂',alipay_counterparty_keywords=['张三'])])
    db_session.flush()
    b=bill(db_session); b.data=dict(b.data,supplier_name='张三')
    flow(db_session,party='张三')
    assert '多个供应商' in svc.auto_match(db_session,b,'test')
    assert not db_session.scalar(select(SupplierBillPayment.id))


def test_migration_adds_archive_without_changing_original_ledger():
    import importlib.util
    from pathlib import Path
    from sqlalchemy import create_engine, text, inspect
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    path=Path(__file__).parents[1]/'alembic/versions/0163_supplier_bill_intake.py'
    spec=importlib.util.spec_from_file_location('supplier_bill_migration',path)
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    engine=create_engine('sqlite:///:memory:')
    with engine.begin() as conn:
        conn.execute(text('create table purchase_files (id integer primary key)'))
        conn.execute(text('create table alipay_flows (id integer primary key, amount numeric)'))
        conn.execute(text('insert into alipay_flows values (1,-100)'))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        assert conn.execute(text('select amount from alipay_flows')).scalar()==-100
        assert len([n for n in inspect(conn).get_table_names() if n.startswith('supplier_bill_')])==4
        assert 'position' in {x['name'] for x in inspect(conn).get_columns('supplier_bill_attachments')}


def test_refund_explanation_is_bound_to_current_evidence(db_session):
    db=db_session; b=bill(db);f=flow(db)
    svc.save_payments(db,b,[{'flow_id':f.id,'amount':'100'}],'c','确认付款')
    refund=flow(db,'20',transaction_type='退款',month=11)
    rows=svc.detail(db,b)['possible_refunds']; assert len(rows)==1
    svc.change(db,b,'同事','unrelated_refund',{'flow_id':refund.id,'snapshot_hash':svc.snapshot_hash(rows[0]),'basis':'属于另一批账单'})
    assert not svc.detail(db,b)['possible_refunds']
    refund.amount=Decimal(25);db.flush()
    assert len(svc.detail(db,b)['possible_refunds'])==1


def test_colleague_contract_does_not_depend_on_unexposed_docs(client):
    value=client.get('/api/supplier-bills/contract').json()
    assert '/docs' not in value['instructions']
    assert value['api']['data_schema']['properties']['expense_from']
    assert 'returns 202' in value['api']['recognize']
    assert value['workflow_version'] == svc.WORKFLOW_VERSION
    assert 'completion_valid=true' in value['api']['complete']


def prepared(client, db, *, attach=True, unpaid=False):
    b = client.post('/api/supplier-bills').json()
    if attach:
        b = upload(client, b['id']).json()
    if not unpaid:
        flow(db); db.commit()
    data = dict(b['data'], supplier_name='玻璃厂', bill_no='A-1', expense_from='2026-08', expense_to='2026-08',
                period_basis='同事确认8月用料', total_amount='100.00',
                lines=[{'item_name':'玻璃', 'qty':'2', 'unit_price':'50', 'amount':'100'}], reviewed=True,
                unpaid_reason='同事确认尚未付款' if unpaid else '')
    r = client.put(f'/api/supplier-bills/{b["id"]}', json={'expected_revision':b['revision'], 'data':data})
    assert r.status_code == 200, r.text
    return r.json()


def manual_original(client, b):
    r = client.post(f'/api/supplier-bills/{b["id"]}/attachments/{b["attachments"][0]["id"]}/review',
                    json={'expected_revision':b['revision'], 'basis':'已逐张读图：玻璃2件共100元，对应第1行'})
    assert r.status_code == 200, r.text
    return r.json()


def finish(client, b):
    return client.post(f'/api/supplier-bills/{b["id"]}/complete', json={'expected_revision':b['revision']})


@pytest.mark.parametrize('attach', [False, True])
def test_reviewed_checkbox_cannot_bypass_original_processing(client, db_session, attach):
    b = prepared(client, db_session, attach=attach)
    if attach:
        assert b['attachments'][0]['ocr_state'] == 'pending'
    result = finish(client,b).json()
    assert not result['completion_valid']
    assert any(q['field']=='attachments' for q in result['questions'])
    assert not db_session.scalar(select(SupplierBillEvent.id).where(SupplierBillEvent.action=='completed'))


def test_complete_receipt_is_idempotent_and_bound_to_current_data(client, db_session):
    b = manual_original(client, prepared(client,db_session))
    assert not b['completion_valid'] and not b['questions']
    b = finish(client,b).json()
    assert b['completion_valid'] and b['status']=='预处理已核'
    assert b['payment_months']==['2026-10'] and b['data']['expense_from']=='2026-08'
    receipt = [e for e in b['history'] if e['action']=='completed'][-1]
    assert receipt['payload']['rules']==svc.WORKFLOW_VERSION and receipt['actor']=='colleague'
    repeat = finish(client,b).json()
    assert repeat['revision']==b['revision']
    b = client.put(f'/api/supplier-bills/{b["id"]}', json={'expected_revision':b['revision'],
                   'data':dict(b['data'],note='补充核对说明')}).json()
    assert not b['completion_valid']
    b = finish(client,b).json(); assert b['completion_valid']
    f = db_session.scalar(select(AlipayFlow)); f.amount=Decimal('-99'); db_session.commit()
    b = client.get(f'/api/supplier-bills/{b["id"]}').json()
    assert not b['completion_valid'] and b['paid_amount']=='0'
    assert not finish(client,b).json()['completion_valid']
    assert db_session.scalar(select(func.count()).select_from(PartPurchase))==0


@pytest.mark.parametrize('bad', ['period', 'math', 'uncertainty', 'unpaid', 'running', 'reviewed'])
def test_direct_api_cannot_complete_unresolved_batch(client, db_session, bad):
    b = manual_original(client, prepared(client,db_session,unpaid=True))
    data=dict(b['data'])
    if bad=='period': data['period_basis']=' '
    if bad=='math': data['lines'][0]['amount']='99'
    if bad=='uncertainty': data['lines'][0]['uncertainty']='规格看不清'
    if bad=='unpaid': data['unpaid_reason']=' '
    if bad=='reviewed': data['reviewed']=False
    b=client.put(f'/api/supplier-bills/{b["id"]}',json={'expected_revision':b['revision'],'data':data}).json()
    if bad=='running':
        a=db_session.get(SupplierBillAttachment,b['attachments'][0]['id']); a.ocr_state='running';db_session.commit()
    result=finish(client,b).json()
    assert not result['completion_valid'] and result['questions']


def test_unpaid_amount_and_automatic_check_are_archived(client,db_session):
    b=manual_original(client,prepared(client,db_session,unpaid=True))
    b=finish(client,b).json()
    assert b['completion_valid'] and b['unpaid_amount']=='100.00' and not b['payments']
    receipt=[e for e in b['history'] if e['action']=='completed'][-1]
    assert receipt['payload']['unpaid_amount']=='100.00'
    assert b['history'][-2]['action']=='auto_checked'


def test_duplicate_number_cannot_bypass_file_hash_with_new_scan(client,db_session):
    first=prepared(client,db_session)
    second=client.post('/api/supplier-bills').json()
    second=upload(client,second['id'],second['revision'],'blue').json()
    r=client.put(f'/api/supplier-bills/{second["id"]}',json={'expected_revision':second['revision'],'data':first['data']})
    assert r.status_code==409 and r.json()['detail']['bill_id']==first['id']
    assert client.get(f'/api/supplier-bills/{second["id"]}').json()['data']['bill_no']==''


def test_complete_checks_actual_original_bytes(client,db_session,monkeypatch):
    b=manual_original(client,prepared(client,db_session))
    b=finish(client,b).json(); assert b['completion_valid']
    monkeypatch.setattr(api.purchase_storage,'read',lambda path:b'changed original')
    r=finish(client,b)
    assert r.status_code==409 and '原件内容变化' in r.text


def test_manual_payment_api_runs_automatic_check_first(client,db_session):
    b=prepared(client,db_session)
    f=db_session.scalar(select(AlipayFlow))
    r=client.put(f'/api/supplier-bills/{b["id"]}/payments',json={'expected_revision':b['revision'],
                   'allocations':[{'flow_id':f.id,'amount':'100'}],'basis':'确认是本批玻璃付款'})
    assert r.status_code==200,r.text
    history=r.json()['history']
    assert history[-2]['action']=='auto_checked' and history[-1]['action']=='payment_links'


def test_status_is_not_a_writable_field(client):
    b=client.post('/api/supplier-bills').json()
    assert b['unpaid_amount'] is None
    r=client.put(f'/api/supplier-bills/{b["id"]}',json={'expected_revision':b['revision'],
                 'data':dict(b['data'],status='预处理已核')})
    assert r.status_code==422
