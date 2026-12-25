'use client';

import Link from 'next/link';
import { ShieldAlert } from 'lucide-react';
import { useRefusedSyslogSources } from '@/hooks/queries/useRefusedSyslogSources';
import { timeAgo } from '@/lib/utils';

/**
 * Devices that send syslog but are not hosts yet: the host allowlist refuses
 * them. Without this the logs page just stays empty (#193).
 */
export function RefusedSourcesNotice() {
  const { data } = useRefusedSyslogSources();
  if (!data || data.total === 0) return null;
  const more = data.total - data.sources.length;
  return (
    <section
      aria-labelledby="refused-sources-title"
      className="mb-3 rounded-ctl border border-degraded/40 bg-degraded-soft px-3 py-2.5 text-meta text-fg-2"
    >
      <h2 id="refused-sources-title" className="flex items-center gap-2 text-ui font-medium text-degraded">
        <ShieldAlert size={14} aria-hidden="true" className="shrink-0" />
        Syslog from {data.total === 1 ? 'an unknown source' : `${data.total} unknown sources`} was refused
      </h2>
      <p className="mt-1">
        Only known hosts may send syslog (
        <Link href="/settings?tab=monitoring" className="text-accent hover:text-accent-hover">Host allowlist</Link>
        ). Add a source as a host to accept its messages; that takes effect within two minutes.
      </p>
      <ul className="mt-2 divide-y divide-degraded/20">
        {data.sources.map((s) => (
          <li key={s.source_ip} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-1.5">
            <span className="num font-medium text-fg">{s.source_ip}</span>
            <span className="text-fg-3">
              {s.count.toLocaleString()} {s.count === 1 ? 'message' : 'messages'}
              {s.via === 'probe' ? ' via a probe' : ''}, last {timeAgo(s.last_seen)}
            </span>
            <Link
              href={`/hosts?add=1&hostname=${encodeURIComponent(s.source_ip)}`}
              className="ml-auto font-medium text-accent hover:text-accent-hover"
              aria-label={`Add ${s.source_ip} as a host`}
            >
              Add as host
            </Link>
          </li>
        ))}
      </ul>
      {more > 0 && <p className="mt-1 text-fg-3">and {more} more; the backend log names each one.</p>}
    </section>
  );
}
