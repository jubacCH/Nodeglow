import { describe, expect, it } from 'vitest';
import { logPageStateFromParams, logsHref, rangeCovering } from './logsLink';

const NOW = Date.parse('2026-12-30T12:00:00Z');
const ago = (minutes: number) => new Date(NOW - minutes * 60_000);

describe('rangeCovering', () => {
  it('picks the smallest range reaching back far enough', () => {
    expect(rangeCovering(ago(5), NOW)).toBe(15);
    expect(rangeCovering(ago(15), NOW)).toBe(15);
    expect(rangeCovering(ago(16), NOW)).toBe(60);
    expect(rangeCovering(ago(60 * 30), NOW)).toBe(10080);
  });

  it('caps at the longest range', () => {
    expect(rangeCovering(ago(60 * 24 * 90), NOW)).toBe(43200);
  });
});

describe('logsHref', () => {
  it('carries the filter and a covering range', () => {
    expect(logsHref({ search: 'EXT4-fs error' }, ago(40), NOW)).toBe('/syslog?search=EXT4-fs+error&minutes=60');
    expect(logsHref({ severity: '3', app: 'sshd' }, ago(1), NOW)).toBe('/syslog?app=sshd&severity=3&minutes=15');
  });

  it('is the plain page without filter or time', () => {
    expect(logsHref({}, null, NOW)).toBe('/syslog');
  });
});

describe('logPageStateFromParams', () => {
  it('reads what logsHref writes', () => {
    const href = logsHref({ search: 'EXT4-fs error', hostname: 'nas', app: 'kernel', severity: '3' }, ago(40), NOW);
    const state = logPageStateFromParams(new URLSearchParams(href.split('?')[1]));
    expect(state).toEqual({ search: 'EXT4-fs error', hostname: 'nas', app: 'kernel', severity: '3', minutes: 60 });
  });

  it('drops malformed values', () => {
    const state = logPageStateFromParams(new URLSearchParams('severity=9&minutes=7&search=%20%20'));
    expect(state).toEqual({});
  });
});
