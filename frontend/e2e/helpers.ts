import { expect, type Page, type TestInfo } from '@playwright/test';

export const ADMIN_USER = 'admin';
export const ADMIN_PASSWORD = 'E2e-admin-password-1';

/** Light or dark, from the project's colorScheme. */
export function themeOf(testInfo: TestInfo): 'light' | 'dark' {
  return testInfo.project.use.colorScheme === 'light' ? 'light' : 'dark';
}

/**
 * The app keeps its own theme setting (default dark) instead of following the
 * browser: store the project's theme before any page script runs.
 */
export async function pinTheme(page: Page, theme: 'light' | 'dark') {
  await page.addInitScript((mode) => {
    const key = 'ng-theme';
    let stored: { state?: Record<string, unknown>; version?: number } = {};
    try { stored = JSON.parse(localStorage.getItem(key) || '{}') || {}; } catch { /* reset */ }
    localStorage.setItem(key, JSON.stringify({ ...stored, state: { ...(stored.state || {}), colorMode: mode } }));
  }, theme);
}

/**
 * Collects console errors, uncaught exceptions and failed requests of a page.
 * `check()` fails the test if anything was collected since the last call.
 */
export function guard(page: Page) {
  const problems: string[] = [];
  page.on('console', (msg) => {
    if (msg.type() === 'error') problems.push(`console: ${msg.text()} (${msg.location().url})`);
  });
  page.on('pageerror', (err) => problems.push(`page error: ${err.message}`));
  page.on('requestfailed', (req) => {
    const reason = req.failure()?.errorText || '';
    // A navigation or a refetch cancels requests still in flight: not a failure.
    if (reason === 'net::ERR_ABORTED') return;
    problems.push(`request failed: ${req.method()} ${req.url()} ${reason}`);
  });
  page.on('response', (res) => {
    if (res.status() >= 400) problems.push(`HTTP ${res.status()}: ${res.request().method()} ${res.url()}`);
  });
  return {
    check() {
      const found = problems.splice(0);
      expect(found, 'console errors or failed requests').toEqual([]);
    },
  };
}

/** Full-page screenshot, attached to the report and kept under test-results. */
export async function shot(page: Page, testInfo: TestInfo, name: string) {
  // Let entrance animations and charts settle.
  await page.waitForTimeout(600);
  const path = testInfo.outputPath(`${name}.png`);
  await page.screenshot({ path, fullPage: true });
  await testInfo.attach(name, { path, contentType: 'image/png' });
}

export async function login(page: Page) {
  await page.goto('/login');
  await page.locator('input[autocomplete=username]').fill(ADMIN_USER);
  await page.locator('input[autocomplete=current-password]').fill(ADMIN_PASSWORD);
  await page.getByRole('button', { name: /sign in/i }).click();
  await page.waitForURL((url) => !url.pathname.startsWith('/login'));
}

/**
 * No visible card title on the page is cut off with an ellipsis. Titles are
 * `truncate`d only as a last resort; a subtitle next to one must give way.
 */
export async function expectTitlesUncut(page: Page) {
  const cut = await page.locator('main section h2').evaluateAll((els) =>
    els
      .filter((el) => (el as HTMLElement).offsetParent !== null)
      .filter((el) => el.scrollWidth > el.clientWidth + 1)
      .map((el) => el.textContent ?? ''),
  );
  expect(cut, 'card titles cut off').toEqual([]);
}

/**
 * The page title (h1) is shown in full: it wraps instead of being cut, also
 * on a phone (#263).
 */
export async function expectPageTitleUncut(page: Page) {
  const h1 = page.locator('main h1').first();
  await expect(h1).toBeVisible();
  const clipped = await h1.evaluate((el) => el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1);
  expect(clipped, 'page title cut off').toBe(false);
}
