import { describe, expect, it } from 'vitest';
import {
  hostStateRank, hostStatusProp, normalizeHostState, observedText, reasonText, stateFromLegacyParam,
} from './hostState';
import { EMPTY_HOST_FORM, hasErrors, hostnameHint, latencyPlaceholder, onlyHttpChecks, validateHostForm } from './hostForm';
import { thresholdFact } from './detail/MetricSections';
import { bulkDeleteConfirm, bulkUpdatesFor, describeBulkResult, hostDeleteConfirm } from './bulk';
import { withGaps } from './detail/latency';
import { parseCheckTypes } from './detail/checks';

describe('host state', () => {
  it('treats anything unexpected as unknown, never up', () => {
    expect(normalizeHostState(undefined)).toBe('unknown');
    expect(normalizeHostState('online')).toBe('unknown');
    expect(normalizeHostState('degraded')).toBe('degraded');
  });

  it('maps onto the design-system vocabulary', () => {
    expect(hostStatusProp('up')).toBe('ok');
    expect(hostStatusProp('maintenance')).toBe('maint');
    expect(hostStatusProp('disabled')).toBe('disabled');
    expect(hostStatusProp('unknown')).toBe('unknown');
  });

  it('sorts worst first like the backend', () => {
    const order = (['up', 'disabled', 'unknown', 'down', 'warning', 'maintenance', 'degraded'] as const)
      .slice().sort((a, b) => hostStateRank(a) - hostStateRank(b));
    expect(order).toEqual(['down', 'warning', 'degraded', 'unknown', 'maintenance', 'up', 'disabled']);
  });

  it('reads legacy ?status= links', () => {
    expect(stateFromLegacyParam('online')).toBe('up');
    expect(stateFromLegacyParam('offline')).toBe('down');
    expect(stateFromLegacyParam('error')).toBe('warning');
    expect(stateFromLegacyParam('all')).toBeNull();
    expect(stateFromLegacyParam('bogus')).toBeNull();
  });

  it('describes stale data as "no data since", never as observed', () => {
    const t = new Date(Date.now() - 12 * 60_000).toISOString();
    expect(observedText('unknown', t)).toMatch(/^No data since .* \(12m ago\)$/);
    expect(observedText('unknown', null)).toBe('Never observed');
    // ClickHouse unreachable (#203): the time is unknown, not "never".
    expect(observedText('unknown', null, true)).toBe('Last data unknown');
    expect(observedText('unknown', t, true)).toMatch(/^No data since /);
    expect(observedText('up', t)).toBe('Observed 12m ago');
    expect(reasonText('unknown', null)).toMatch(/Not observed/);
    expect(reasonText('down', 'Not responding')).toBe('Not responding');
  });
});

describe('host form validation', () => {
  const ok = { ...EMPTY_HOST_FORM, name: 'Web', hostname: 'web.example.com' };

  it('accepts a minimal host', () => {
    expect(hasErrors(validateHostForm(ok, 'add'))).toBe(false);
  });

  it('requires name and hostname', () => {
    const e = validateHostForm(EMPTY_HOST_FORM, 'add');
    expect(e.name).toBeTruthy();
    expect(e.hostname).toBeTruthy();
  });

  it('rejects URLs, spaces and bad ports', () => {
    expect(validateHostForm({ ...ok, hostname: 'https://x.example' }, 'add').hostname).toMatch(/without http/);
    expect(validateHostForm({ ...ok, hostname: 'a b' }, 'add').hostname).toBeTruthy();
    expect(validateHostForm({ ...ok, port: '70000' }, 'add').port).toBeTruthy();
    expect(validateHostForm({ ...ok, check_type: 'tcp' }, 'add').port).toMatch(/needs a port/);
    expect(validateHostForm({ ...ok, hostname: '2001:db8::1' }, 'add').hostname).toBeUndefined();
  });

  it('takes a URL for HTTP(S) checks, as the check requests it (#259)', () => {
    for (const check_type of ['http', 'https', 'http,https']) {
      expect(validateHostForm({ ...ok, check_type, hostname: 'http://192.0.2.10/' }, 'edit').hostname).toBeUndefined();
      expect(validateHostForm({ ...ok, check_type, hostname: 'https://x.example:8443/health' }, 'add').hostname).toBeUndefined();
      // The scheme is case-insensitive; the backend lower-cases it.
      expect(validateHostForm({ ...ok, check_type, hostname: 'HTTPS://x.example/health' }, 'edit').hostname).toBeUndefined();
      expect(validateHostForm({ ...ok, check_type, hostname: 'ftp://x.example' }, 'edit').hostname).toMatch(/http:\/\/ or https:\/\//);
      expect(validateHostForm({ ...ok, check_type, hostname: 'https://x .example' }, 'edit').hostname).toBeTruthy();
    }
    expect(validateHostForm({ ...ok, check_type: 'tcp', hostname: 'http://x.example' }, 'edit').hostname).toMatch(/without http/);
  });

  it('needs the bare host when an HTTP check runs next to ping, TCP or DNS (#259)', () => {
    // Those checks use the address as written and cannot resolve a URL.
    for (const check_type of ['icmp,https', 'http,tcp:443', 'dns,http']) {
      expect(validateHostForm({ ...ok, check_type, hostname: 'https://x.example/health' }, 'edit').hostname).toMatch(/bare host/);
      expect(validateHostForm({ ...ok, check_type, hostname: 'x.example' }, 'edit').hostname).toBeUndefined();
    }
    expect(onlyHttpChecks('http, https')).toBe(true);
    expect(onlyHttpChecks('icmp,https')).toBe(false);
    expect(onlyHttpChecks('')).toBe(false);
  });

  it('words the address hint after the check type (#259)', () => {
    expect(hostnameHint('https')).toMatch(/URL/);
    expect(hostnameHint('http,https')).toMatch(/URL/);
    expect(hostnameHint('icmp,http')).toMatch(/without protocol/);
    expect(hostnameHint('icmp')).toMatch(/without protocol/);
  });

  it('names the threshold an empty field falls back to, never a made-up one (#259)', () => {
    expect(latencyPlaceholder(300)).toBe('Global: 300 ms');
    expect(latencyPlaceholder(null)).toBe('No threshold');
    expect(latencyPlaceholder(undefined)).toBe('');
    expect(thresholdFact({ latency_threshold_ms: 150, global_latency_threshold_ms: 300 })).toBe('150 ms');
    expect(thresholdFact({ latency_threshold_ms: null, global_latency_threshold_ms: 300 })).toBe('300 ms (global)');
    expect(thresholdFact({ latency_threshold_ms: null, global_latency_threshold_ms: null })).toBe('None');
  });

  it('validates the latency threshold in edit mode', () => {
    expect(validateHostForm({ ...ok, latency_threshold_ms: '0' }, 'edit').latency_threshold_ms).toBeTruthy();
    expect(validateHostForm({ ...ok, latency_threshold_ms: '250' }, 'edit').latency_threshold_ms).toBeUndefined();
  });
});

describe('bulk results', () => {
  it('builds the update payload', () => {
    expect(bulkUpdatesFor({ kind: 'maintenance', on: false })).toEqual({ maintenance: false });
    expect(bulkUpdatesFor({ kind: 'probe', probeId: null })).toEqual({ probe_id: null });
    expect(bulkUpdatesFor({ kind: 'site', siteId: 4, siteName: 'Bern' })).toEqual({ site_id: 4 });
    expect(bulkUpdatesFor({ kind: 'site', siteId: null })).toEqual({ site_id: null });
  });

  it('names the site a move went to', () => {
    const res = { updated: 3, ids: [1, 2, 3], missing: [], ignored_fields: [] };
    expect(describeBulkResult({ kind: 'site', siteId: 4, siteName: 'Bern' }, res).message).toBe('Moved to Bern: 3 hosts.');
    expect(describeBulkResult({ kind: 'site', siteId: null }, res).message).toBe('Site set to automatic for 3 hosts.');
  });

  it('reports missing hosts and ignored fields', () => {
    const names = new Map([[7, 'nas']]);
    const r = describeBulkResult(
      { kind: 'enabled', on: false },
      { updated: 2, ids: [1, 2], missing: [7], ignored_fields: ['foo'] },
      names,
    );
    expect(r.tone).toBe('warning');
    expect(r.message).toBe('Monitoring disabled for 2 hosts.');
    expect(r.details[0]).toMatch(/1 host no longer exists .*nas/);
    expect(r.details[1]).toMatch(/ignored the field foo/);
  });

  it('flags a change that touched nothing', () => {
    const r = describeBulkResult({ kind: 'maintenance', on: true }, { updated: 0, ids: [], missing: [3], ignored_fields: [] });
    expect(r.tone).toBe('error');
  });
});

describe('latency gaps', () => {
  it('breaks the line where checks are missing', () => {
    const base = Date.parse('2026-10-10T10:00:00Z');
    const at = (min: number) => new Date(base + min * 60_000).toISOString();
    const pts = withGaps([0, 1, 2, 3, 20, 21].map((m) => ({ timestamp: at(m), success: true, latency_ms: 5 })));
    expect(pts.filter((p) => p.ms === null)).toHaveLength(1);
    expect(pts).toHaveLength(7);
  });
});

describe('check types', () => {
  it('parses tcp ports including the legacy form', () => {
    expect(parseCheckTypes('icmp,tcp:22,tcp:443', null).ports).toEqual([22, 443]);
    expect(parseCheckTypes('tcp', 8080).ports).toEqual([8080]);
    expect(parseCheckTypes('', null).types).toEqual(['icmp']);
  });
});

describe('delete confirm text', () => {
  const names = new Map([[1, 'web-1'], [2, 'web-2'], [3, 'db-1']]);

  it('names the single host and uses singular', () => {
    const t = bulkDeleteConfirm([1], names);
    expect(t.title).toBe('Delete host “web-1”?');
    expect(t.description).toContain('the host is removed');
  });

  it('names a few hosts and counts many', () => {
    expect(bulkDeleteConfirm([1, 2, 3], names).description).toContain('the hosts “web-1”, “web-2” and “db-1” are removed');
    const many = bulkDeleteConfirm([1, 2, 3, 4, 5, 6], names);
    expect(many.title).toBe('Delete 6 hosts?');
    expect(many.description).not.toContain('web-1');
    expect(bulkDeleteConfirm([9]).title).toBe('Delete host “#9”?');
  });

  it('warns that synced hosts come back and agents keep running', () => {
    expect(hostDeleteConfirm({ name: 'nas', source: 'manual' }).description).not.toMatch(/sync|agent/);
    const pve = hostDeleteConfirm({ name: 'vm-1', source: 'proxmox' });
    expect(pve.title).toBe('Delete host “vm-1”?');
    expect(pve.description).toContain('Proxmox may add it again on its next sync');
    const scanned = hostDeleteConfirm({ name: '10.0.0.5', source: 'scanner' }).description;
    expect(scanned).toContain('subnet scanner may add it again on its next scan');
    expect(scanned).toContain('Auto-add is off');
    expect(hostDeleteConfirm({ name: 'srv', source: 'agent', agent: { agent_id: 3 } }).description).toContain('agent on it keeps running');
  });
});
