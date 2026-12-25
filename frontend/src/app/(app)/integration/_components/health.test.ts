import { describe, expect, it } from 'vitest';
import { lastGoodNote } from './health';

describe('lastGoodNote', () => {
  it('names the time of the last good data under a failed collection', () => {
    const note = lastGoodNote({
      data_json: { download_mbps: 595.19 },
      data_timestamp: '2026-12-25T00:04:49Z',
      timestamp: '2026-12-25T00:05:49Z',
    });
    expect(note).toMatch(/^Below: the last successful collection, /);
    expect(note).toContain(new Date('2026-12-25T00:04:49Z').toLocaleString());
  });

  it('says when nothing was ever collected', () => {
    expect(lastGoodNote({ data_json: null, data_timestamp: null, timestamp: '2026-12-25T00:05:49Z' }))
      .toBe('No data was collected in this attempt, and none before.');
  });

  it('keeps the partial-data wording when the failed attempt carried data itself', () => {
    expect(lastGoodNote({ data_json: { a: 1 }, data_timestamp: '2026-12-25T00:05:49Z', timestamp: '2026-12-25T00:05:49Z' }))
      .toBe('Data below may be incomplete or outdated.');
  });
});
