import { test, expect } from '@playwright/test';

const todo = 'customer-followup';
const history = 'customer-history';
for (const perms of [[todo,history], [todo], [history]]) {
  test('独立客服菜单，按授权展示 ' + perms.join('+'), async ({page}) => {
    const user = { id: 8, role: 'operator', username: 'test', page_perms: [...perms, 'orders','alipay','importer'] };
    const calls: string[] = [];
    await page.route('**/api/**', async route => {
      const url = new URL(route.request().url()).pathname;
      calls.push(url);
      const params = new URL(route.request().url()).searchParams;
      const visible = (params.get('end') || '2026-12-14') >= '2026-12-14';
      if (url === '/api/customer-followup/0/sheets/9') {
        return route.fulfill({ contentType: 'image/png', body: Buffer.from(
          'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', 'base64') });
      }
      const result: Record<string, unknown> = {
        '/api/auth/login': { user, token: 'local-test' },
        '/api/auth/me': user,
        '/api/customer-followup/pending-count': {count: 3},
        '/api/customer-followup': {today:'2026-12-15',yesterday:'2026-12-14',reports:visible?[{employee:'鹭鸶',day:'2026-12-14',messages:5,conversations:2}]:[],
          tasks:(visible?['发图确认','补报价']:[]).map((action,i)=>({
          action,key:String(i),state:'open',employee:'客服',day:'2026-12-14',nickname:'完整昵称'+i,peer:'a'.repeat(64),
          group:'设计',outcome:'已核对 12 月 15 日网页版后续对话',summary:'客户明确提出的工作',last_update:{actor:'测试'},sheets:i?[]:[{number:787,id:9}]
        }))},
        '/api/customer-history/search': {customers:[{peer:'a'.repeat(64),nickname:'测试',count:4}],total:1,messages:4},
        '/api/customer-history/messages': {sources:{},orders:[],contacts:[],total:4,messages:[
          {speaker:'客户',label:'简短回应',text:'好的',seq:1},
          {speaker:'客服',label:'简短回应',text:'收到！',seq:2},
          {speaker:'客服',label:'固定话术',text:'欢迎光临畔色木作',seq:3},
          {speaker:'客户',label:'',text:'[商品卡片]',seq:4},
        ]},
      };
      await route.fulfill({json: result[url] ?? []});
    });
    await page.goto('/'+perms[0]);
    await page.getByPlaceholder('用户名').fill('local');
    await page.getByPlaceholder('密码').fill('local');
    await page.getByRole('button',{name:/登\s*录/}).click();
    await expect(page.getByRole('tab')).toHaveCount(perms.length);
    await page.locator('header').getByText('订单',{exact:true}).first().hover();
    await expect(page.getByRole('link',{name:'订单',exact:true})).toBeVisible();
    await expect(page.getByRole('link',{name:/客服待办|客户聊天档案|客服事项/})).toHaveCount(0);
    await page.locator('header').getByText('客服',{exact:true}).hover();
    const entry = page.getByRole('link',{name:/客服待办|客户聊天档案/});
    await expect(entry).toHaveCount(perms.length);
    await expect(entry.first()).toHaveAttribute('href','/'+perms[0]);
    await entry.first().click();
    if (perms.includes(history)) {
      await page.getByRole('tab',{name:'客户聊天档案'}).click();
      await expect(page).toHaveURL(/customer-history$/);
      await expect(page.locator('.ch-msg.buyer article')).toHaveText('好的');
      await expect(page.locator('.ch-msg.seller article')).toHaveText(['收到！','欢迎光临畔色木作']);
      await expect(page.locator('.ch-msg details:not([open])')).toHaveCount(1);
      await expect(page.locator('.ch-msg summary')).toHaveText('商品卡片');
    }
    if (perms.includes(todo)) {
      await page.getByRole('tab',{name:/客服待办/}).click();
      await expect(page).toHaveURL(/customer-followup$/);
      await expect(page.getByText('23:30 整理 · 次日 10:00 制单图群提醒')).toBeVisible();
      await expect(page.getByText('完整昵称0')).toBeVisible();
      await expect(page.getByText(/787 单/)).toBeVisible();
      await expect(page.getByText(/后续记录|网页版后续对话/)).toHaveCount(0);
      await page.getByRole('button',{name:/787 单/}).click();
      await expect(page.getByAltText('实发制单图')).toBeVisible();
      await expect.poll(()=>page.getByAltText('实发制单图').evaluate(e=>(e as HTMLImageElement).naturalWidth)).toBe(1);
      await page.locator('.ant-modal-close').click();
      await expect(page.getByRole('dialog')).toHaveCount(0);
      const pick = async (label:string,day:string) => {
        const input=page.getByPlaceholder(label);
        await input.click();
        await input.fill(day);
        await input.press('Enter');
      };
      await pick('全部日期','2026-12-13');
      await expect(page.getByText('2026-12-13 尚未生成日报')).toBeVisible();
      await expect(page.getByText('完整昵称0')).toHaveCount(0);
      await page.getByText('区间',{exact:true}).click();
      await pick('开始日期','2026-12-12');
      await pick('结束日期','2026-12-14');
      await expect(page.getByText('已生成 1 天日报，另有 2 天尚未生成')).toBeVisible();
      await expect(page.getByText('完整昵称0')).toBeVisible();
      await page.getByRole('combobox',{name:'处理类型'}).click();
      await page.getByText('补报价 (1)',{exact:true}).last().click();
      await expect(page.getByText('完整昵称0')).toHaveCount(0);
      await expect(page.getByText('完整昵称1')).toBeVisible();
    }
    for (const part of [todo,history]) {
      expect(calls.some(url=>url.startsWith('/api/'+part))).toBe(perms.includes(part));
    }
  });
}
