import { test, expect, type Page } from '@playwright/test';
import { expectPageTitleUncut, expectTitlesUncut, guard, login, pinTheme, shot, themeOf } from './helpers';

// Main flows, once per project (desktop/phone × light/dark). The tests share
// one signed-in page and run in order; each fails on a console error or a
// failed request during it.
test.describe.configure({ mode: 'serial' });

let page: Page;
let g: ReturnType<typeof guard>;

test.beforeAll(async ({ browser }, testInfo) => {
  const u = testInfo.project.use;
  const ctx = await browser.newContext({
    baseURL: u.baseURL, viewport: u.viewport, deviceScaleFactor: u.deviceScaleFactor,
    isMobile: u.isMobile, hasTouch: u.hasTouch, userAgent: u.userAgent, colorScheme: u.colorScheme,
  });
  page = await ctx.newPage();
  await pinTheme(page, themeOf(testInfo));
  g = guard(page);
});

test.afterAll(async () => {
  await page.context().close();
});

test.afterEach(() => g.check());

test('login', async ({}, testInfo) => {
  await page.goto('/');
  await page.waitForURL('**/login**');
  await expect(page.getByRole('form', { name: 'Sign in' })).toBeVisible();
  await shot(page, testInfo, 'login');
  await login(page);
  await expect(page.locator('html')).toHaveAttribute('data-theme', themeOf(testInfo));
});

test('overview', async ({}, testInfo) => {
  await page.goto('/');
  await expect(page.getByRole('main')).toBeVisible();
  await page.waitForLoadState('networkidle');
  await expectTitlesUncut(page);
  await shot(page, testInfo, 'overview');
});

const TARGET_HOST = process.env.E2E_TARGET_HOST || 'target';
const hostName = (project: string) => `e2e ${project}`;
// Long enough to need two lines on a phone: the page title must wrap.
const unreachableName = (project: string) => `${hostName(project)} unreachable on purpose`;

test('add host', async ({}, testInfo) => {
  await page.goto('/hosts');
  await page.getByRole('button', { name: 'Add host' }).first().click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  // The first field has the focus: typing right away fills in the name.
  const name = dialog.getByRole('textbox', { name: 'Name', exact: true });
  await expect(name).toBeFocused();
  await page.keyboard.type(hostName(testInfo.project.name));
  await expect(name).toHaveValue(hostName(testInfo.project.name));
  // The web server `target` of compose.e2e.yml, on port 80.
  await dialog.getByRole('textbox', { name: 'Hostname or IP' }).fill(TARGET_HOST);
  await dialog.getByRole('combobox', { name: 'Check type' }).selectOption('http');
  await shot(page, testInfo, 'add-host-form');
  await dialog.getByRole('button', { name: 'Add host' }).click();
  await page.waitForURL(/\/hosts\/\d+/);
  await expect(page.getByRole('heading', { name: hostName(testInfo.project.name) })).toBeVisible();
});

test('host check results', async ({}, testInfo) => {
  test.slow();
  // The first check runs within a scheduler cycle; the page refreshes itself.
  const checks = page.locator('section[aria-labelledby=host-checks-title]');
  await expect(checks).toBeVisible();
  const hero = page.locator('main').getByText('Up', { exact: true }).first();
  await expect(hero).toBeVisible({ timeout: 150_000 });
  await expect(page.getByText(/Check OK · [\d.]+ ms/).filter({ visible: true }).first()).toBeVisible();
  await page.waitForLoadState('networkidle');
  await shot(page, testInfo, 'host-detail');

  await page.goto('/hosts');
  await expect(page.getByText(hostName(testInfo.project.name)).filter({ visible: true }).first()).toBeVisible();
  await page.waitForLoadState('networkidle');
  await shot(page, testInfo, 'hosts-list');
});

// The page of the host above, deleted at the end of the suite.
let unreachableUrl = '';

test('host with a failing first check', async ({}, testInfo) => {
  test.slow();
  // A typo in the address: the first result is a failure, and the open page
  // must show it without a reload instead of "no result yet".
  const name = unreachableName(testInfo.project.name);
  await page.goto('/hosts');
  await page.getByRole('button', { name: 'Add host' }).first().click();
  const dialog = page.getByRole('dialog');
  await dialog.getByRole('textbox', { name: 'Name', exact: true }).fill(name);
  await dialog.getByRole('textbox', { name: 'Hostname or IP' }).fill('does-not-exist.invalid');
  await dialog.getByRole('combobox', { name: 'Check type' }).selectOption('http');
  await dialog.getByRole('button', { name: 'Add host' }).click();
  await page.waitForURL(/\/hosts\/\d+/);
  await expect(page.getByRole('heading', { name })).toBeVisible();
  const hero = page.locator('main').getByText('Down', { exact: true }).first();
  await expect(hero).toBeVisible({ timeout: 150_000 });
  await page.waitForLoadState('networkidle');
  await expectPageTitleUncut(page);
  await shot(page, testInfo, 'host-detail-down');
  unreachableUrl = page.url();
});

test('logs live tail', async ({}, testInfo) => {
  test.slow();
  // `target` (compose.e2e.yml) sends a syslog line every two seconds; they
  // pass the allowlist once the host added above is known (cache refresh).
  // The stream goes through the Next.js server like in a real installation,
  // with the browser's Accept-Encoding: a compressed stream stays empty.
  await page.goto('/syslog');
  await page.getByRole('button', { name: 'Live tail', exact: true }).click();
  const tail = page.locator('section[aria-labelledby=live-tail-title]');
  await expect(tail.getByRole('status')).toHaveText('Live');
  const line = tail.getByText(/live tail line \d+$/).first();
  await expect(line).toBeVisible({ timeout: 180_000 });
  await shot(page, testInfo, 'logs-live-tail');
  await page.getByRole('button', { name: 'Stop live tail' }).click();
  await expect(tail).toHaveCount(0);
});

test('logs search finds the program name', async ({}, testInfo) => {
  // The target's lines carry the program "e2e", which their text never
  // names: a search for it finds them only through the app name (#270).
  await page.goto('/syslog');
  await page.getByPlaceholder(/Message text or app/).fill('e2e');
  // A table on wide screens, cards on a phone (#271): both carry this name.
  const list = page.locator('[aria-label="Log messages"]');
  await expect(list.getByText(/live tail line \d+$/).first()).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText(/^No messages match/)).toHaveCount(0);
  await page.getByPlaceholder(/Message text or app/).fill('');
  // On a phone the other filters fold behind one button that counts them.
  const fold = page.getByRole('button', { name: /^Filters/ });
  if (await fold.isVisible()) await fold.click();
  await page.getByLabel('App').selectOption('e2e');
  await expect(list.getByText(/live tail line \d+$/).first()).toBeVisible({ timeout: 30_000 });
  if (testInfo.project.name.startsWith('phone')) {
    await page.getByRole('button', { name: 'Hide filters' }).click();
    await expect(page.getByRole('button', { name: /^Filters.*1 active$/ })).toBeVisible();
    await expect(page.getByLabel('App')).toBeHidden();
    // The message wraps inside its card: nothing reaches past the screen.
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    expect(overflow, 'Logs page wider than the phone').toBeLessThanOrEqual(0);
  }
  await shot(page, testInfo, 'logs-app-filter');
});

test('overview with hosts', async ({}, testInfo) => {
  // Now with the hosts added above, one of them down: the cards carry their
  // subtitles, which must not cut the titles on a phone.
  await page.goto('/');
  await expect(page.getByRole('main')).toBeVisible();
  await page.waitForLoadState('networkidle');
  await expect(page.locator('#dash-groups h2')).toBeVisible();
  // The unreachable host is still there (it is deleted only at the end).
  await expect(page.locator('#dash-needs').getByText(/^1 host with issues/)).toBeVisible();
  await expectTitlesUncut(page);
  // "Hosts by checker" explains what "Direct" means: the description must be
  // readable in full, not cut while the card has room (#248).
  const direct = page.locator('#dash-groups li', { hasText: 'Direct' }).getByText(/Checked by this Nodeglow instance/);
  await expect(direct).toBeVisible();
  const clipped = await direct.evaluate((el) => el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1);
  expect(clipped, 'Direct description cut off').toBe(false);
  await shot(page, testInfo, 'overview-hosts');
});

test('delete a host from its own page', async ({}, testInfo) => {
  // Last, so that "overview with hosts" still sees the down host.
  const name = unreachableName(testInfo.project.name);
  expect(unreachableUrl, 'unreachable host was added').toBeTruthy();
  await page.goto(unreachableUrl);
  await expect(page.getByRole('heading', { name })).toBeVisible();
  await page.getByRole('button', { name: 'Delete', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: `Delete host “${name}”?` });
  await expect(dialog).toBeVisible();
  await shot(page, testInfo, 'host-delete-confirm');
  await dialog.getByRole('button', { name: 'Delete host' }).click();
  await page.waitForURL(/\/hosts$/);
  await expect(page.getByText(`Deleted ${name}.`)).toBeVisible();
  await page.waitForLoadState('networkidle');
  await expect(page.getByText(name, { exact: true }).filter({ visible: true })).toHaveCount(0);
});
