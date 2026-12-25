import { useQuery } from '@tanstack/react-query';
import { get } from '@/lib/api';

export interface RefusedSyslogSource {
  source_ip: string;
  count: number;
  first_seen: string;
  last_seen: string;
  /** `listener`: sent to Nodeglow directly; `probe`: relayed by a probe. */
  via: 'listener' | 'probe';
}

export interface RefusedSyslogSources {
  allowlist_only: boolean;
  total: number;
  sources: RefusedSyslogSource[];
}

/** Sources whose syslog the host allowlist refused in the last day (#193). */
export function useRefusedSyslogSources() {
  return useQuery({
    queryKey: ['syslog-refused-sources'],
    queryFn: () => get<RefusedSyslogSources>('/syslog/api/refused-sources?limit=5'),
    refetchInterval: 30_000,
  });
}
