// @vitest-environment jsdom
import { act } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const params: Record<string, string> = {};
vi.mock('next/navigation', () => ({
  useParams: () => params,
  useRouter: () => ({ push: () => {}, replace: () => {} }),
  usePathname: () => '/integration/netbox',
  useSearchParams: () => new URLSearchParams(),
}));

const responses: Record<string, unknown> = {
  '/api/integration/netbox/fields': { type: 'netbox', display_name: 'NetBox', description: 'DCIM and IPAM', fields: [] },
  '/api/v1/integrations?type=netbox': [],
  '/api/v1/integrations/3': { id: 3, type: 'netbox', name: undefined, data: null },
};
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    get: vi.fn(async (url: string) => {
      if (url in responses) return responses[url];
      throw new Error(`unexpected request ${url}`);
    }),
  };
});

import IntegrationListPage from './page';
import IntegrationDetailPage from './[id]/page';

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
  for (const k of Object.keys(params)) delete params[k];
});

async function render(page: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => {
    root.render(<QueryClientProvider client={client}>{page}</QueryClientProvider>);
  });
  // Let the queries resolve and the page re-render.
  for (let i = 0; i < 5; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}

describe('integration pages name the type by its display name', () => {
  it('list page heading and breadcrumb read "NetBox" without opening the dialog', async () => {
    params.type = 'netbox';
    await render(<IntegrationListPage />);
    const text = document.body.textContent ?? '';
    expect(document.body.querySelector('h1')?.textContent).toBe('NetBox');
    expect(text).not.toContain('Netbox');
    expect(document.title).toBe('NetBox | Nodeglow');
  });

  it('detail page breadcrumb and back link read "NetBox"', async () => {
    params.type = 'netbox';
    params.id = '3';
    await render(<IntegrationDetailPage />);
    const text = document.body.textContent ?? '';
    expect(text).toContain('All NetBox instances');
    expect(text).not.toContain('Netbox');
  });
});
