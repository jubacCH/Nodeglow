import { describe, expect, it } from 'vitest';
import { portScanEmpty, timeUntil } from './portScan';

const NOW = Date.parse('2026-12-30T12:00:00Z');

describe('timeUntil', () => {
  it('rounds down to minutes and hours', () => {
    expect(timeUntil('2026-12-30T12:00:30Z', NOW)).toBe('within a minute');
    expect(timeUntil('2026-12-30T11:59:00Z', NOW)).toBe('within a minute');
    expect(timeUntil('2026-12-30T12:12:00Z', NOW)).toBe('in 12m');
    expect(timeUntil('2026-12-30T15:00:00Z', NOW)).toBe('in 3h');
    expect(timeUntil('2026-12-30T15:20:59Z', NOW)).toBe('in 3h 20m');
  });
});

describe('portScanEmpty', () => {
  it('does not claim "no open ports" before the first scan', () => {
    const e = portScanEmpty({ scanned_at: null, next_scan_at: '2026-12-30T15:20:00Z' }, NOW);
    expect(e.title).toBe('Not scanned yet');
    expect(e.description).toContain('runs in 3h 20m');
    expect(e.description).toContain('Scan now');
  });

  it('says no open ports once a scan found none', () => {
    const e = portScanEmpty({ scanned_at: '2026-12-30T11:00:00Z', next_scan_at: null }, NOW);
    expect(e.title).toBe('No open ports found');
    expect(e.description).toContain('every 6 hours');
  });
});
