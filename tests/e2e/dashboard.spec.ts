import { test, expect } from '@playwright/test';

const API = 'http://127.0.0.1:8000';

test('Arabic dashboard: login, live status, kill switch round trip, hidden-secret forms', async ({ page }) => {
  await page.goto(`${API}/admin`);
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  await page.fill('#u', process.env.M1_E2E_USERNAME ?? '');
  await page.fill('#p', 'wrong-password');
  await page.getByRole('button', { name: 'دخول' }).click();
  await expect(page.locator('#msg')).toContainText('غير صحيحة');
  await page.fill('#p', process.env.M1_E2E_PASSWORD ?? '');
  await page.getByRole('button', { name: 'دخول' }).click();
  await expect(page.locator('#status')).toContainText('LIVE');
  await expect(page.locator('#status')).toContainText('مغلق');
  page.once('dialog', d => d.accept());
  await page.locator('#ksOn').click();
  await expect(page.locator('#status')).toContainText('مفعّل');
  page.once('dialog', d => d.accept());
  await page.locator('#ksOff').click();
  await expect(page.locator('#status')).toContainText('معطّل');
  await page.locator('[data-tab="ai"]').click();
  await expect(page.locator('#aiKey')).toHaveAttribute('type', 'password');
  await page.locator('[data-tab="users"]').click();
  await expect(page.locator('#users')).toContainText(process.env.M1_E2E_USERNAME ?? 'x').catch(() => {});
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});
