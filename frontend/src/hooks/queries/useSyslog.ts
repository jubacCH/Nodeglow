import { keepPreviousData, useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { get } from '@/lib/api';
import type { SyslogMessage, SyslogSources } from '@/types';

export interface SyslogFilters {
  /** Max severity, '0'..'7'. */
  severity?: string;
  /** Exact sender hostname. */
  hostname?: string;
  /** Exact program name (syslog app name). */
  app?: string;
  /** Matches message text and program name. */
  search?: string;
  /** Time range, counted back from now. */
  minutes: number;
  /** Messages per page. */
  pageSize: number;
}

/**
 * Paging cursor: the timestamp of the last message received so far and how
 * many received messages carry exactly that timestamp. Every line of one agent
 * push shares its timestamp, so a page can end inside such a group; the count
 * lets the next page continue inside it instead of skipping the rest.
 */
export interface SyslogCursor {
  before: string;
  skip: number;
}

/** Query string for `/api/v1/syslog`; a cursor pages back from the last message. */
export function syslogParams(filters: SyslogFilters, cursor?: SyslogCursor): string {
  const params = new URLSearchParams();
  params.set('minutes', String(filters.minutes));
  params.set('limit', String(filters.pageSize));
  if (filters.severity) params.set('severity', filters.severity);
  if (filters.hostname) params.set('hostname', filters.hostname);
  if (filters.app) params.set('app', filters.app);
  const q = filters.search?.trim();
  if (q) params.set('search', q);
  if (cursor) {
    params.set('before', cursor.before);
    params.set('skip', String(cursor.skip));
  }
  return params.toString();
}

/** Cursor for the page after `pages`, or undefined when the last page was not full. */
export function nextSyslogCursor(pages: SyslogMessage[][], pageSize: number): SyslogCursor | undefined {
  const last = pages[pages.length - 1];
  if (!last || last.length < pageSize || last.length === 0) return undefined;
  const before = last[last.length - 1].timestamp;
  let skip = 0;
  for (const page of pages) for (const m of page) if (m.timestamp === before) skip += 1;
  return { before, skip };
}

/** Refresh interval of the Logs list: only while just the newest page is shown. */
export const SYSLOG_REFETCH_MS = 10_000;

/**
 * Syslog messages, newest first, filtered on the server. Each page holds up to
 * `pageSize` messages; `fetchNextPage` loads the next older ones.
 *
 * A refetch of an infinite query reloads every loaded page in turn, and each
 * page of a long range with a search is a full scan. So the list refreshes
 * itself only while it shows the newest page; once older pages are loaded it
 * stays as it is until the filters change or the user refreshes.
 */
export function useSyslog(filters: SyslogFilters) {
  return useInfiniteQuery({
    queryKey: ['syslog', filters],
    queryFn: ({ pageParam }) => get<SyslogMessage[]>(`/api/v1/syslog?${syslogParams(filters, pageParam)}`),
    initialPageParam: undefined as SyslogCursor | undefined,
    getNextPageParam: (_last, pages) => nextSyslogCursor(pages, filters.pageSize),
    placeholderData: keepPreviousData,
    refetchInterval: (query) => ((query.state.data?.pages.length ?? 0) > 1 ? false : SYSLOG_REFETCH_MS),
  });
}

/** Hostnames and program names that sent syslog in the time range, for the host and app filters; `truncated` when a list was cut. */
export function useSyslogSources(minutes: number) {
  return useQuery({
    queryKey: ['syslog-sources', minutes],
    queryFn: () => get<SyslogSources>(`/api/v1/syslog/sources?minutes=${minutes}`),
    placeholderData: keepPreviousData,
    refetchInterval: 60_000,
  });
}
