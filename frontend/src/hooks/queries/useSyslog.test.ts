import { describe, expect, it } from 'vitest';
import { nextSyslogCursor, syslogParams } from './useSyslog';
import type { SyslogMessage } from '@/types';

const msg = (timestamp: string, message = 'x') => ({ timestamp, message }) as SyslogMessage;

describe('syslogParams', () => {
  it('sends search, sender, severity, time range and page size to the server', () => {
    const qs = new URLSearchParams(syslogParams({
      search: '  SIGSEGV ', hostname: 'web-1', app: 'sshd', severity: '3', minutes: 60, pageSize: 200,
    }));
    expect(Object.fromEntries(qs)).toEqual({
      minutes: '60', limit: '200', severity: '3', hostname: 'web-1', app: 'sshd', search: 'SIGSEGV',
    });
  });

  it('pages back with the timestamp of the last message and how many share it', () => {
    const qs = new URLSearchParams(syslogParams(
      { minutes: 15, pageSize: 200 }, { before: '2026-12-29T10:00:00.250000Z', skip: 4 },
    ));
    expect(qs.get('before')).toBe('2026-12-29T10:00:00.250000Z');
    expect(qs.get('skip')).toBe('4');
    expect(qs.has('search')).toBe(false);
  });
});

describe('nextSyslogCursor', () => {
  it('stops after a page that is not full', () => {
    expect(nextSyslogCursor([[msg('b'), msg('a')]], 3)).toBeUndefined();
    expect(nextSyslogCursor([[]], 3)).toBeUndefined();
  });

  it('counts every loaded message with the last timestamp, across pages', () => {
    // One agent push at "t" spans the end of page 1 and all of page 2.
    const pages = [[msg('u'), msg('t', '1'), msg('t', '2')], [msg('t', '3'), msg('t', '4'), msg('t', '5')]];
    expect(nextSyslogCursor(pages, 3)).toEqual({ before: 't', skip: 5 });
  });

  it('skips just the last message when its timestamp is unique', () => {
    expect(nextSyslogCursor([[msg('c'), msg('b'), msg('a')]], 3)).toEqual({ before: 'a', skip: 1 });
  });
});
