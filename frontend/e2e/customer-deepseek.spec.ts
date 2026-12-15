import { expect, test } from '@playwright/test';

test('客服待办单独设置 DeepSeek，只显示尾号，测试不带聊天或密钥', async ({ page }) => {
  const fake = 'sk-' + 'test-only-placeholder-1234';
  let configured = false;
  let tested = 0;
  await page.addInitScript(() => localStorage.setItem('panse_token', 'e2e-token'));
  await page.route('**/api/**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const json = (body: unknown) => route.fulfill({ status: 200, contentType:'application/json', body: JSON.stringify(body) });
    if (path === '/api/auth/me') return json({id:1, username:'admin',display_name:'测试管理员',role:'admin',is_active:true});
    if (path === '/api/admin/customer-deepseek') {
      if (req.method() === 'PUT') {
        expect(req.headers()['content-type']).toContain('multipart/form-data');
        expect(req.postData()).toContain(fake);
        configured = true;
      }
      if (req.method() === 'DELETE') configured = false;
      return json({configured, tail: configured ? '1234':'', model:'deepseek-v4-flash'});
    }
    if (path === '/api/admin/customer-deepseek/test') {
      expect(req.postData()).toBeFalsy();
      tested++;
      return json({ok:true,message:'DeepSeek 连接成功'});
    }
    return json([]);
  });
  await page.goto('/admin?tab=customer');
  const key = page.getByLabel('客服 DeepSeek API 密钥');
  await expect(key).toBeEnabled();
  await expect(key).toHaveAttribute('type','password');
  await key.fill(fake);
  await page.getByRole('button',{name:'保存并测试'}).click();
  await expect(page.getByText('DeepSeek 连接成功')).toBeVisible();
  await expect(key).toHaveValue('');
  await expect(page.getByText(/已保存 · 尾号 1234/)).toBeVisible();
  expect(await page.content()).not.toContain(fake);
  expect(tested).toBe(1);
  await page.reload();
  await expect(page.getByText(/已保存 · 尾号 1234/)).toBeVisible();
  await page.getByRole('button',{name:'测试已保存的密钥'}).click();
  await expect(page.getByText('DeepSeek 连接成功')).toBeVisible();
  expect(tested).toBe(2);
  await page.getByRole('button',{name:'清除密钥'}).click();
  await page.locator('.ant-popconfirm .ant-btn-primary').click();
  await expect(page.getByText('未配置',{exact:true})).toBeVisible();
});
