import { keepPreviousData, useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { get } from '@/lib/api';
import type { SyslogMessage, SyslogSource } from '@/types';

export interface SyslogFilters {
  /** Max severity, '0'..'7'. */
  severity?: string;
  /** Exact sender hostname. */
  hostname?: string;
  search?: string;
  /** Time range, counted back from now. */
  minutes: number;
  /** Messages per page. */
  pageSize: number;
}

/** Query string for `/api/v1/syslog`; `before` pages back from a message's timestamp. */
export function syslogParams(filters: SyslogFilters, before?: string): string {
  const params = new URLSearchParams();
  params.set('minutes', String(filters.minutes));
  params.set('limit', String(filters.pageSize));
  if (filters.severity) params.set('severity', filters.severity);
  if (filters.hostname) params.set('hostname', filters.hostname);
  const q = filters.search?.trim();
  if (q) params.set('search', q);
  if (before) params.set('before', before);
  return params.toString();
}

/**
 * Syslog messages, newest first, filtered on the server. Each page holds up to
 * `pageSize` messages; `fetchNextPage` loads the next older ones.
 */
export function useSyslog(filters: SyslogFilters) {
  return useInfiniteQuery({
    queryKey: ['syslog', filters],
    queryFn: ({ pageParam }) => get<SyslogMessage[]>(`/api/v1/syslog?${syslogParams(filters, pageParam)}`),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => (last.length < filters.pageSize ? undefined : last[last.length - 1]?.timestamp),
    placeholderData: keepPreviousData,
    refetchInterval: 10_000,
  });
}

/** Hostnames that sent syslog in the time range, for the source filter. */
export function useSyslogSources(minutes: number) {
  return useQuery({
    queryKey: ['syslog-sources', minutes],
    queryFn: () => get<SyslogSource[]>(`/api/v1/syslog/sources?minutes=${minutes}`),
    placeholderData: keepPreviousData,
    refetchInterval: 60_000,
  });
}
