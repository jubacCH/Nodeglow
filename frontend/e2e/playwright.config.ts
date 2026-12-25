import { defineConfig, devices } from '@playwright/test';

// Main flows against a running stack (see README.md): desktop and phone, each
// in light and dark. The `setup` project completes the first-run wizard once;
// the four flow projects depend on it.
const baseURL = process.env.E2E_BASE_URL || 'http://127.0.0.1:8100';

const desktop = { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } };
// Chromium with a phone viewport and touch: the suite needs one browser only.
const phone = { ...devices['Pixel 7'], browserName: 'chromium' as const };

export default defineConfig({
  testDir: '.',
  testMatch: '*.e2e.ts',
  outputDir: './test-results',
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 90_000,
  expect: { timeout: 15_000 },
  reporter: [['list'], ['html', { outputFolder: './report', open: 'never' }]],
  use: {
    baseURL,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [
    { name: 'setup', testMatch: 'setup.e2e.ts', use: { ...desktop, colorScheme: 'dark' } },
    { name: 'desktop-light', testMatch: 'flows.e2e.ts', dependencies: ['setup'], use: { ...desktop, colorScheme: 'light' } },
    { name: 'desktop-dark', testMatch: 'flows.e2e.ts', dependencies: ['setup'], use: { ...desktop, colorScheme: 'dark' } },
    { name: 'phone-light', testMatch: 'flows.e2e.ts', dependencies: ['setup'], use: { ...phone, colorScheme: 'light' } },
    { name: 'phone-dark', testMatch: 'flows.e2e.ts', dependencies: ['setup'], use: { ...phone, colorScheme: 'dark' } },
  ],
});
