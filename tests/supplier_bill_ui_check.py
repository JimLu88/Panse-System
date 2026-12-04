"""Actual browser interactions against the local isolated fixture server."""
import json
import re
from pathlib import Path
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright, expect

OUT=Path('D:/AI/畔色ERP系统/outputs/supplier-bill-workflow-20261204')
OUT.mkdir(exist_ok=True,parents=True)
image=Image.new('RGB',(800,500),'white'); draw=ImageDraw.Draw(image)
draw.text((30,30),'TEST BILL - NOT REAL\nGlass 100x200\n2 x 50 = 100\nPeriod: August 2026',(0,0,0))
image.save(OUT/'ui-test-bill.png')
with sync_playwright() as p:
    browser=p.chromium.launch(headless=True)
    page=browser.new_page(viewport={'width':1500,'height':1000})
    errors=[]
    page.on('pageerror',lambda e: errors.append(str(e)))
    page.add_init_script("localStorage.setItem('panse_token','local-test-not-a-real-token')")
    page.goto('http://127.0.0.1:18363/supplier-bills')
    page.wait_for_load_state('networkidle')
    (OUT/'ui-initial.txt').write_text(page.locator('body').inner_text(),encoding='utf-8')
    page.get_by_role('button',name='新建一批账单').click()
    expect(page.get_by_text('1. 账单原件',exact=True)).to_be_visible()
    page.locator('input[type=file]').set_input_files(str(OUT/'ui-test-bill.png'))
    expect(page.get_by_label('供应商名称',exact=True)).to_have_value('测试玻璃厂',timeout=20000)
    expect(page.get_by_text('付款月份：2026-10',exact=False)).to_be_visible()
    page.get_by_label('费用从哪月发生',exact=True).fill('2026-08')
    page.get_by_label('费用到哪月',exact=True).fill('2026-08')
    page.get_by_label('账期依据',exact=True).fill('同事确认8月用料；10月付款')
    page.get_by_role('checkbox',name='已对照原件核实明细及合计；有疑问已写在对应行').check()
    page.get_by_role('button',name='保存并自动核对付款',exact=True).click()
    expect(page.get_by_text('已保存到 ERP 档案',exact=True)).to_be_visible()
    # Changing the period invalidates the prior association until expressly reconfirmed.
    page.get_by_role('button',name='确认付款 / 分次或合并付款').click()
    expect(page.get_by_text('核对实际付款（只关联，不付款、不新增费用）',exact=True)).to_be_visible()
    page.get_by_placeholder('确认依据，例如：同事确认这笔付款支付11月玻璃账单；合并付款中本批占800元').fill('确认这笔10月付款支付本批8月玻璃账单')
    page.get_by_role('button',name='保存付款对应',exact=True).click()
    expect(page.get_by_text('待完成确认',exact=True)).to_be_visible()
    page.get_by_role('button',name='完成预处理',exact=True).click()
    expect(page.get_by_text('预处理已核',exact=True)).to_be_visible()
    page.reload(); page.wait_for_load_state('networkidle')
    expect(page.get_by_text('预处理已核',exact=True)).to_be_visible()
    expect(page.get_by_label('账期依据',exact=True)).to_have_value('同事确认8月用料；10月付款')
    page.get_by_label('补充说明',exact=True).fill('修改后必须重新完成')
    page.get_by_role('checkbox',name='已对照原件核实明细及合计；有疑问已写在对应行').check()
    page.get_by_role('button',name='保存并自动核对付款',exact=True).click()
    expect(page.get_by_text('待完成确认',exact=True)).to_be_visible()
    page.get_by_role('button',name='完成预处理',exact=True).click()
    expect(page.get_by_text('预处理已核',exact=True)).to_be_visible()
    page.get_by_role('button',name='查看原件',exact=True).click()
    expect(page.get_by_alt_text('账单原件')).to_be_visible()
    page.screenshot(path=str(OUT/'ui-original.png'),full_page=True)
    page.get_by_role('button',name='Close',exact=True).click()
    expect(page.locator('.ant-modal-mask')).not_to_be_visible()
    page.screenshot(path=str(OUT/'ui-completed.png'),full_page=True)
    page.get_by_role('button',name='给同事 Codex 的说明').click()
    expect(page.get_by_text('复制给同事的新账单对话',exact=True)).to_be_visible()
    page.get_by_role('button',name=re.compile(r'关\s*闭')).click()
    assert not errors,errors
    (OUT/'ui-verification.json').write_text(json.dumps({'passed':True,'mode':'isolated actual UI/API; OCR fixture',
        'verified':['upload-original','auto-recognition-and-apply','expense-payment-month-separation','edit-and-save',
        'payment-reconfirmation','backend-completion','edit-invalidates-completion','reload-persistence','original-preview','colleague-instructions'], 'page_errors':errors},ensure_ascii=False,indent=2),encoding='utf-8')
    browser.close()
