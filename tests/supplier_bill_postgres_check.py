"""Concurrent writes in a disposable local PostgreSQL database, never production."""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from uuid import uuid4

os.environ.update(DATABASE_URL='postgresql+psycopg2://postgres@127.0.0.1:18364/bill_test',PANSE_DISABLE_NOTIFY='1',DISABLE_SCHEDULER='1')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from fastapi import HTTPException
from app.models import Base
from app.models.finance import AlipayFlow
from app.models.supplier_bill import SupplierBillPayment
from app.services import supplier_bill_intake as svc

engine=create_engine(os.environ['DATABASE_URL'])
Base.metadata.create_all(engine)
Session=sessionmaker(bind=engine,autoflush=False)
with Session() as db:
    a=svc.create(db,'test'); b=svc.create(db,'test')
    for bill in (a,b):bill.data=dict(bill.data,supplier_name='TEST',total_amount='100')
    f=AlipayFlow(account='TEST',transaction_no=uuid4().hex,counterparty='TEST',amount=Decimal('-100'),
                 transaction_time=datetime(2026,10,5,tzinfo=timezone.utc),transaction_type='转账',reconciliation_status='open')
    db.add(f);db.commit(); ids=[a.id,b.id];flow_id=f.id
barrier=Barrier(2)
def claim(index):
    with Session() as db:
        barrier.wait(timeout=10)
        try:
            bill=svc.get_bill(db,ids[index],1)
            svc.save_payments(db,bill,[{'flow_id':flow_id,'amount':'80'}],'test','concurrent test')
            db.commit();return 'accepted'
        except HTTPException as e:
            db.rollback();return e.status_code
with ThreadPoolExecutor(2) as pool:claims=list(pool.map(claim,[0,1]))
assert sorted(map(str,claims))==['409','accepted'],claims
with Session() as db:
    assert db.scalar(select(func.sum(SupplierBillPayment.amount)))==Decimal('80')
    bill=svc.create(db,'test');db.commit();bid=bill.id
barrier=Barrier(2)
def edit(index):
    with Session() as db:
        barrier.wait(timeout=10)
        try:
            bill=svc.get_bill(db,bid,1);bill.data=dict(bill.data,note=str(index));svc.change(db,bill,str(index),'edited',{})
            db.commit();return 'accepted'
        except HTTPException as e:db.rollback();return e.status_code
with ThreadPoolExecutor(2) as pool:edits=list(pool.map(edit,[0,1]))
assert sorted(map(str,edits))==['409','accepted'],edits
with Session() as db:
    a=svc.create(db,'test');b=svc.create(db,'test');db.commit();duplicate_ids=[a.id,b.id]
barrier=Barrier(2)
def same_number(index):
    with Session() as db:
        barrier.wait(timeout=10)
        try:
            bill=svc.get_bill(db,duplicate_ids[index],1)
            bill.data=dict(bill.data,supplier_name='编号查重供应商',bill_no='SAME-001')
            svc.assert_unique_bill(db,bill);svc.change(db,bill,'test','edited',{})
            db.commit();return 'accepted'
        except HTTPException as e:db.rollback();return e.status_code
with ThreadPoolExecutor(2) as pool:duplicates=list(pool.map(same_number,[0,1]))
assert sorted(map(str,duplicates))==['409','accepted'],duplicates
out={'database':'disposable local PostgreSQL','cross_bill_allocation':claims,'same_bill_edit':edits,
     'concurrent_duplicate_number':duplicates,'passed':True}
Path('D:/AI/畔色ERP系统/outputs/supplier-bill-workflow-20261204/postgres-concurrency.json').write_text(json.dumps(out,indent=2),encoding='utf-8')
print(json.dumps(out))
