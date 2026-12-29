import { describe, expect, it } from 'vitest';
import { syslogParams } from './useSyslog';

describe('syslogParams', () => {
  it('sends search, sender, severity, time range and page size to the server', () => {
    const qs = new URLSearchParams(syslogParams({
      search: '  SIGSEGV ', hostname: 'web-1', severity: '3', minutes: 60, pageSize: 200,
    }));
    expect(Object.fromEntries(qs)).toEqual({
      minutes: '60', limit: '200', severity: '3', hostname: 'web-1', search: 'SIGSEGV',
    });
  });

  it('pages back with the timestamp of the last message', () => {
    const qs = new URLSearchParams(syslogParams({ minutes: 15, pageSize: 200 }, '2026-12-29T10:00:00.250000Z'));
    expect(qs.get('before')).toBe('2026-12-29T10:00:00.250000Z');
    expect(qs.has('search')).toBe(false);
  });
});
