import { describe, expect, it } from 'vitest';
import { editChanges, endpointChanged } from './integrationEdit';

const stored = { name: 'pve', host: 'https://pve.example:8006', verify_ssl: true, poll_interval_seconds: '' };

describe('endpointChanged', () => {
  it('is false for the stored address', () => {
    expect(endpointChanged(['host'], stored, { ...stored })).toBe(false);
  });
  it('ignores case and a trailing slash', () => {
    expect(endpointChanged(['host'], stored, { ...stored, host: ' HTTPS://pve.example:8006/ ' })).toBe(false);
  });
  it('is true for a new address', () => {
    expect(endpointChanged(['host'], stored, { ...stored, host: 'https://other:8006' })).toBe(true);
  });
  it('without stored values, any typed address counts', () => {
    expect(endpointChanged(['host'], null, { name: 'pve' })).toBe(false);
    expect(endpointChanged(['host'], null, { host: 'https://x' })).toBe(true);
  });
});

describe('editChanges', () => {
  it('sends nothing for an untouched form', () => {
    expect(editChanges(stored, { ...stored })).toEqual({});
  });
  it('sends only changed values, including an unchecked box and a typed secret', () => {
    expect(editChanges(stored, { ...stored, verify_ssl: false, token_secret: 'new', poll_interval_seconds: '300' }))
      .toEqual({ verify_ssl: false, token_secret: 'new', poll_interval_seconds: '300' });
  });
  it('sends everything when the stored values are unknown', () => {
    expect(editChanges(null, { name: 'x', host: 'h' })).toEqual({ name: 'x', host: 'h' });
  });
});
