import { describe, expect, it } from 'vitest';

import { schedulerRow } from './schedulerState';

describe('schedulerRow', () => {
  it('reports a scheduler waiting for Redis past the lease TTL as down', () => {
    const row = schedulerRow(
      { mode: 'leader-election', state: 'stalled', jobs_running: false, redis_unanswered_seconds: 95, error: 'ConnectionError: refused' },
      40,
      40,
    );
    expect(row.state).toBe('down');
    expect(row.label).toBe('Stalled');
    expect(row.detail).toContain('95 s');
    expect(row.detail).toContain('REDIS_URL');
  });

  it('shows a standby instance as fine', () => {
    expect(schedulerRow({ mode: 'leader-election', state: 'standby', jobs_running: false }, 40, 40).state).toBe('ok');
  });

  it('keeps the single-instance row as before', () => {
    expect(schedulerRow({ mode: 'single', state: 'running', jobs_running: true }, 40, 0)).toEqual({
      state: 'ok', detail: '40 scheduled · 0 paused', label: 'Scheduled',
    });
    expect(schedulerRow(undefined, 0, 0).state).toBe('unknown');
  });

  it('never shows a stopped scheduler as fine', () => {
    expect(schedulerRow({ mode: 'single', state: 'stopped', jobs_running: false }, 40, 0).state).toBe('down');
  });
});
