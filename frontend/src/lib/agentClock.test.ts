import { describe, expect, it } from 'vitest';
import { clockText, offsetText } from './agentClock';

describe('clockText', () => {
  it('says how far and which way', () => {
    expect(clockText({ offset_seconds: -10800 })).toBe('Clock is 3 h behind the server');
    expect(clockText({ offset_seconds: 7320 })).toBe('Clock is 2 h 2 min ahead of the server');
  });

  it('rounds to minutes, hours and days', () => {
    expect(offsetText(-610)).toBe('10 min');
    expect(offsetText(20)).toBe('1 min');
    expect(offsetText(-(2 * 86400 + 4 * 3600 + 59))).toBe('2 d 4 h');
    expect(offsetText(86400)).toBe('1 d');
  });
});
