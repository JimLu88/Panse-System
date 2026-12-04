"""Run via with_server.py on port 5198. All API traffic is mocked; no production writes."""
import json
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright, expect

out=Path(r'D:/AI/畔色ERP系统/outputs/purchase-finance-link-20261204')
out.mkdir(parents=True,exist_ok=True)
state={'linked':False,'finished':False,'writes':[]}
item=dict(id=1,order_id=1,order_no='TEST-ISOLATED',material_code='AC-L',material_name='测试灯带',qty_required='2',unit='条',
    is_factory_provided=False,source='bom',status='未采购',tracking_no=None,tracking_events=[],part_purchase_id=None)

def route(r):
    path=urlparse(r.request.url).path
    if not path.startswith('/api/'):
        if urlparse(r.request.url).hostname not in ('127.0.0.1','localhost'):r.abort()
        else:r.continue_()
        return
    if r.request.method in ('PATCH','PUT'):
        body=r.request.post_data_json
        state['writes'].append({'path':path,'body':body})
        state['linked']=body.get('part_purchase_id',body.get('purchase_id')) is not None
        r.fulfill(json={**item,'part_purchase_id':7 if state['linked'] else None});return
    if path.endswith('/bom-status'):
        data=dict(status='matched',match_type='purchased_finished_goods' if state['finished'] else 'exact',message='',retained_item_ids=[])
    elif path.endswith('/accessories'):
        data=[] if state['finished'] else [{**item,'part_purchase_id':7 if state['linked'] else None}]
    elif path.endswith('/cost-link-candidates'):
        data=[dict(id=7,purchase_no='P-TEST',material_name='测试物料',qty=2,amount='80.00',payment_status='paid')]
    elif path.endswith('/purchase-cost-evidence'):
        data=dict(order_id=1,order_qty=1,sku_code='PPS12311',purchased_finished_goods=state['finished'],
          physical_cost='980.00' if state['linked'] else '1000.00',applied_delta='-20.00' if state['linked'] else '0.00',
          applied_link_keys=['accessory:1'] if state['linked'] else [],estimate_integrity=dict(bom_known_subtotal='100.00',
          order_parts_estimate='104.00',difference='4.00',missing_price_codes=[]),
          entries=[dict(link_key='accessory:1',purchase_id=7,purchase_no='P-TEST',allocated_amount='80.00',
          replaced_estimate='100.00',status='verified',reason=None,source_file_id=None)] if state['linked'] else [])
    else:
        raise AssertionError('Unexpected API '+path)
    r.fulfill(json=data)

with sync_playwright() as p:
    browser=p.chromium.launch(headless=True)
    page=browser.new_page(viewport={'width':1400,'height':1000})
    errors=[]
    page.on('pageerror',lambda e: errors.append(str(e)))
    page.route('**/*',route)
    page.goto('http://127.0.0.1:5198/tests/purchase-cost.html')
    page.wait_for_load_state('networkidle')
    expect(page.get_by_text('采购与成本核对',exact=True)).to_be_visible()
    expect(page.get_by_text('配件清单金额与原定价待核',exact=True)).to_be_visible()
    page.get_by_role('combobox').first.click()
    page.get_by_text('P-TEST · 2件 · ¥80.00',exact=True).click()
    expect(page.get_by_text('已替换对应估算',exact=True)).to_be_visible()
    page.screenshot(path=str(out/'purchase-link-ui.png'),full_page=True)
    page.locator('.ant-select-clear').first.click(force=True)
    expect(page.get_by_text('尚未关联采购明细，订单继续按原估算计算',exact=True)).to_be_visible()
    assert state['writes'][0]['body']=={'part_purchase_id':7}
    assert state['writes'][1]['body']=={'part_purchase_id':None}
    state['finished']=True
    page.reload();page.wait_for_load_state('networkidle')
    expect(page.get_by_text('外购成品，无需配件 BOM',exact=True)).to_be_visible()
    page.get_by_role('combobox').first.click()
    page.get_by_text('P-TEST · 2件 · ¥80.00',exact=True).click()
    expect(page.get_by_text('已替换对应估算',exact=True)).to_be_visible()
    assert state['writes'][-1]['body']=={'purchase_id':7,'qty':1}
    page.screenshot(path=str(out/'finished-goods-ui.png'),full_page=True)
    assert not errors,errors
    browser.close()
(out/'browser-test.json').write_text(json.dumps({'passed':True,'mocked_api':True,'production_writes':0,
    'checks':['accessory bind','explicit null unlink','visible estimate difference','finished goods no BOM','finished goods bind'],
    'console_errors':errors,'writes':state['writes']},ensure_ascii=False,indent=2),encoding='utf-8')
print('Browser interaction passed; production writes=0')
