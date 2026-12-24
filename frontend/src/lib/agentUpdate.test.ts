import { describe, expect, it } from 'vitest';
import { updateErrorText } from './agentUpdate';

describe('updateErrorText', () => {
  it('names the start and the reason', () => {
    const text = updateErrorText(
      { error: 'Hash verification failed', failed_since: '2026-12-20T08:00:00Z', attempts: 12 },
      'en-GB',
    );
    expect(text).toMatch(/^Self-update failing since 20 Dec 2026, \d\d:\d\d: Hash verification failed$/);
  });

  it('leaves out a missing or broken start', () => {
    expect(updateErrorText({ error: 'x', failed_since: null, attempts: 1 })).toBe('Self-update failing: x');
    expect(updateErrorText({ error: 'x', failed_since: 'nonsense', attempts: 1 })).toBe('Self-update failing: x');
  });
});
