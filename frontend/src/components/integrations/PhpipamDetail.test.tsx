/** The "Import into Hosts" card of the phpIPAM detail view (#194). */
import { describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

// A server render reads a store's initial state, so the role is mocked.
const auth = vi.hoisted(() => ({ role: 'admin' }));
vi.mock('@/stores/auth', () => ({ useIsAdmin: () => auth.role === 'admin' }));
import { PhpipamDetail, importSummary, type PhpipamImportResult } from './PhpipamDetail';
import phpipam from './__fixtures__/phpipam.json';

const result: PhpipamImportResult = {
  at: '2026-12-25T10:00:00Z', trigger: 'scheduled', added: 2, merged: 5, skipped: 1,
  errors: ['192.0.2.9: bad'], error_count: 3,
};

function render(state: unknown, role = 'admin', configId: number | null = 7): string {
  auth.role = role;
  const qc = new QueryClient();
  if (state !== undefined) qc.setQueryData(['phpipam-import', 7], state);
  return renderToStaticMarkup(
    <QueryClientProvider client={qc}>
      <PhpipamDetail data={phpipam as never} configId={configId ?? undefined} />
    </QueryClientProvider>,
  ).replace(/<[^>]+>/g, ' ').replace(/[’]|&#x27;/g, "'").replace(/[“”]/g, '"').replace(/\s+/g, ' ');
}

describe('phpIPAM import card', () => {
  it('summarises a result', () => {
    expect(importSummary(result)).toBe('2 added, 5 merged, 1 skipped, 3 errors');
    expect(importSummary({ ...result, error_count: 0 })).toBe('2 added, 5 merged, 1 skipped');
  });

  it('offers the import to admins and names an interval that is off', () => {
    const t = render({ import_hours: 0, last: null });
    expect(t).toContain('Import into Hosts');
    expect(t).toContain('Import now');
    expect(t).toContain('Automatic import is off; set "Import into Hosts every N hours"');
    expect(t).not.toContain('Last import');
  });

  it('shows the interval and the last result with its errors', () => {
    const t = render({ import_hours: 6, last: result });
    expect(t).toContain('Runs automatically every 6 hours.');
    expect(t).toContain('(automatic): 2 added, 5 merged, 1 skipped, 3 errors');
    expect(t).toContain('192.0.2.9: bad');
    expect(t).toContain('and 2 more');
  });

  it('has no import button for other roles', () => {
    const t = render({ import_hours: 6, last: null }, 'viewer');
    expect(t).toContain('Import into Hosts');
    expect(t).not.toContain('Import now');
  });

  it('is left out without a config id', () => {
    expect(render(undefined, 'admin', null)).not.toContain('Import into Hosts');
  });
});
