import { test, expect } from '@playwright/test';
import { ADMIN_PASSWORD, ADMIN_USER, guard, shot } from './helpers';

// First run: the setup wizard asks for the setup token (install.sh prints it,
// stack.sh passes it in) and creates the admin. Runs once for the whole suite.
test('setup wizard creates the admin', async ({ browser, page, request }, testInfo) => {
  const status = await (await request.get('/setup/status')).json();
  test.skip(status.setup_complete, 'setup already done on this stack');
  const token = process.env.E2E_SETUP_TOKEN;
  expect(token, 'E2E_SETUP_TOKEN must hold the stack\'s setup token').toBeTruthy();

  // The wizard in every variant before it is completed.
  for (const v of [
    { name: 'desktop-light', viewport: { width: 1440, height: 900 }, colorScheme: 'light' as const },
    { name: 'phone-light', viewport: { width: 412, height: 915 }, colorScheme: 'light' as const, isMobile: true, hasTouch: true },
    { name: 'phone-dark', viewport: { width: 412, height: 915 }, colorScheme: 'dark' as const, isMobile: true, hasTouch: true },
  ]) {
    const ctx = await browser.newContext({ ...v, baseURL: testInfo.project.use.baseURL });
    const p = await ctx.newPage();
    const g = guard(p);
    await p.goto('/login');
    await p.waitForURL('**/setup');
    await expect(p.getByRole('button', { name: 'Get started' })).toBeVisible();
    await shot(p, testInfo, `setup-wizard-${v.name}`);
    g.check();
    await ctx.close();
  }

  const g = guard(page);
  // An unconfigured installation sends the login page to the wizard.
  await page.goto('/login');
  await page.waitForURL('**/setup');
  await shot(page, testInfo, 'setup-wizard-desktop-dark');
  await page.getByLabel('Setup token').fill(token!);
  await page.getByLabel('Admin username').fill(ADMIN_USER);
  await page.getByLabel('Admin password').fill(ADMIN_PASSWORD);
  await page.getByRole('button', { name: 'Get started' }).click();
  // A refused form comes back as /setup?error=...: fail with its text, not a timeout.
  await page.waitForURL((url) => !url.pathname.startsWith('/setup') || url.searchParams.has('error'));
  expect(new URL(page.url()).searchParams.get('error')).toBeNull();
  await shot(page, testInfo, 'after-setup');
  g.check();

  expect((await (await request.get('/setup/status')).json()).setup_complete).toBe(true);
});
