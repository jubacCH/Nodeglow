// @vitest-environment jsdom
import { act } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('next/navigation', () => ({
  useParams: () => ({ type: 'gitea' }),
  useRouter: () => ({ push: () => {}, replace: () => {} }),
  usePathname: () => '/integration/gitea',
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock('@/stores/auth', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/stores/auth')>();
  return { ...actual, useIsAdmin: () => true };
});

let resolveConfig: (v: unknown) => void = () => {};
const responses: Record<string, unknown> = {
  '/api/integration/gitea/fields': {
    type: 'gitea',
    display_name: 'Gitea',
    description: '',
    fields: [
      { key: 'url', label: 'URL', field_type: 'url', placeholder: '', required: true, default: '', options: null },
      { key: 'verify_ssl', label: 'Verify SSL', field_type: 'checkbox', placeholder: '', required: false, default: false, options: null },
    ],
  },
  '/api/v1/integrations?type=gitea': [
    {
      id: 7, type: 'gitea', name: 'git', enabled: true, cluster_group: null, is_standby: false,
      created_at: '2026-12-01T00:00:00Z', status: 'ok', last_check: null, error: null,
    },
  ],
};
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    get: vi.fn(async (url: string) => {
      if (url === '/api/integration/gitea/7/config') return new Promise((r) => { resolveConfig = r; });
      if (url in responses) return responses[url];
      throw new Error(`unexpected request ${url}`);
    }),
  };
});

import IntegrationListPage from './page';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  document.body.innerHTML = '';
});

async function settle() {
  for (let i = 0; i < 5; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}

function inputByLabel(label: string): HTMLInputElement {
  const labelEl = Array.from(document.body.querySelectorAll('label')).find((l) => l.textContent?.trim().startsWith(label));
  const input = labelEl?.closest('div')?.querySelector('input') ?? labelEl?.querySelector('input');
  if (!input) throw new Error(`no input for ${label}`);
  return input as HTMLInputElement;
}

describe('integration edit dialog', () => {
  it('locks name and cluster group while the stored settings load, then fills every field', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await act(async () => {
      root.render(<QueryClientProvider client={client}><IntegrationListPage /></QueryClientProvider>);
    });
    await settle();

    const edit = document.body.querySelector('button[aria-label="Edit git"]') as HTMLButtonElement;
    expect(edit).toBeTruthy();
    await act(async () => { edit.click(); });
    await settle();

    // Loading: typing here would be overwritten by the stored values.
    expect(inputByLabel('Name').disabled).toBe(true);
    expect(inputByLabel('Cluster group').disabled).toBe(true);

    await act(async () => {
      resolveConfig({
        id: 7, name: 'git', cluster_group: 'ha-a',
        config: { url: 'https://git.example.test', verify_ssl: true }, secrets_set: [],
      });
    });
    await settle();

    expect(inputByLabel('Name').disabled).toBe(false);
    expect(inputByLabel('Cluster group').disabled).toBe(false);
    expect(inputByLabel('Cluster group').value).toBe('ha-a');
    expect(inputByLabel('URL').value).toBe('https://git.example.test');
    expect(inputByLabel('Verify SSL').checked).toBe(true);
  });
});
