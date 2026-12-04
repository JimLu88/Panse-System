"""Local-only UI fixture server. Never imports the production app or its schedulers."""
import os
import sys
import tempfile
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = Path(tempfile.mkdtemp(prefix='supplier-bill-ui-'))
os.environ.update(DATABASE_URL='sqlite:///' + (PRIVATE/'test.sqlite').as_posix(),
                  DELIVERY_STORAGE_ROOT=str(PRIVATE/'files'), DISABLE_SCHEDULER='1', DISABLE_WATCHDOG='1', PANSE_DISABLE_NOTIFY='1')
sys.path.insert(0,str(ROOT/'backend'))
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from app.database import engine, SessionLocal
from app.models import Base
from app.models.finance import AlipayFlow
from app.models.supplier import Supplier
from app.api import supplier_bills as api
from app.services import supplier_bill_ocr

Base.metadata.create_all(engine)
with SessionLocal() as db:
    db.add(Supplier(name='测试玻璃厂',supplier_type='glass'))
    db.add(AlipayFlow(account='测试企业号',transaction_no='TEST-NOT-REAL-1001',transaction_time=datetime(2026,10,5,12),
                       transaction_type='转账',counterparty='测试玻璃厂',amount=Decimal('-100'),reconciliation_status='open'))
    db.commit()

supplier_bill_ocr.recognize_original=lambda *args: {'raw':'本地测试识别原文，不是真实财务数据','model':'UI-test-fixture','proposal':{
    'supplier_name':'测试玻璃厂','bill_no':'TEST-01','printed_period':'8月份','total_amount':'100','freight':'0',
    'lines':[{'item_name':'测试玻璃','spec':'100×200','unit':'片','qty':'2','unit_price':'50','amount':'100','raw_text':'测试玻璃 2片 50元 100元','uncertainty':''}]}}
app=FastAPI()
app.include_router(api.router)
app.dependency_overrides[api.operator]=lambda: SimpleNamespace(username='本地测试同事',role='operator')

@app.get('/api/auth/me')
def me(): return dict(id=1,username='local-test',display_name='本地测试',role='operator',is_active=True,
                     must_change_password=False,page_perms=['supplier-bills'])

@app.get('/api/alerts')
@app.get('/api/alerts/active')
def alerts(): return []

@app.get('/api/{rest:path}')
def other(rest:str): return {'count':0,'total':0,'items':[],'ok':True,'commit':'local-ui-test'}

app.mount('/assets',StaticFiles(directory=ROOT/'frontend/dist/assets'),name='assets')

@app.get('/{rest:path}')
def frontend(rest:str): return FileResponse(ROOT/'frontend/dist/index.html')

if __name__=='__main__':
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=18363,log_level='warning')
