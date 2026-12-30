'use client';

import { useState } from 'react';
import Link from 'next/link';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { SeverityBadge, formatLogStamp, formatLogTime, hostHref } from '@/components/syslog/severity';
import { cn } from '@/lib/utils';

/** The fields of a log message a card can show; everything past the message is optional. */
export interface LogCardMessage {
  timestamp: string;
  severity: number;
  hostname: string;
  app_name: string;
  message: string;
  host_id?: number | null;
  source_ip?: string;
  extracted_fields?: Record<string, string>;
  geo_country?: string;
  geo_city?: string;
}

/**
 * Log messages as cards for narrow screens: time · severity · host · app on
 * the first line, the message wrapped below (three lines, all of it when
 * opened), and the details wrapping inside the card.
 */
export function LogCards({
  items, label, showHost = true, expandedKey, onToggle, onSelectApp, busy,
}: {
  items: { key: string; msg: LogCardMessage }[];
  label: string;
  /** False where every message comes from the same host (host page). */
  showHost?: boolean;
  /** Controlled open card; without it the list keeps its own state. */
  expandedKey?: string | null;
  onToggle?: (key: string | null) => void;
  onSelectApp?: (app: string) => void;
  busy?: boolean;
}) {
  const [ownExpanded, setOwnExpanded] = useState<string | null>(null);
  const controlled = onToggle !== undefined;
  const open = controlled ? expandedKey ?? null : ownExpanded;
  const setOpen = controlled ? onToggle : setOwnExpanded;

  return (
    <ul aria-label={label} aria-busy={busy || undefined} className={cn('divide-y divide-border', busy && 'opacity-60')}>
      {items.map(({ key, msg }) => {
        const isOpen = open === key;
        const fields = msg.extracted_fields ?? {};
        const fieldKeys = Object.keys(fields);
        const detailId = `log-card-${key.replace(/[^a-zA-Z0-9_-]/g, '')}`.slice(0, 120);
        const time = formatLogTime(msg.timestamp);
        return (
          <li key={key} className={cn('min-w-0 px-4 py-2.5', isOpen && 'bg-hover')}>
            <div className="flex min-w-0 items-center gap-2 text-meta">
              <time dateTime={msg.timestamp} title={time.full} className="shrink-0 whitespace-nowrap font-mono text-fg-2">
                {formatLogStamp(msg.timestamp)}
              </time>
              <SeverityBadge severity={msg.severity} short className="shrink-0" />
              {showHost && (
                <Link href={hostHref(msg.host_id, msg.hostname)} className="min-w-0 truncate font-mono text-fg-2 hover:text-accent">
                  {msg.hostname || '—'}
                </Link>
              )}
              {msg.app_name && (onSelectApp ? (
                <button
                  type="button"
                  onClick={() => onSelectApp(msg.app_name)}
                  aria-label={`Show only messages from ${msg.app_name}`}
                  className="min-w-0 truncate font-mono text-fg-3 hover:text-accent"
                >
                  {msg.app_name}
                </button>
              ) : (
                <span className="min-w-0 truncate font-mono text-fg-3">{msg.app_name}</span>
              ))}
            </div>
            <button
              type="button"
              aria-expanded={isOpen}
              aria-controls={isOpen ? detailId : undefined}
              onClick={() => setOpen(isOpen ? null : key)}
              className="mt-1 flex w-full min-w-0 items-start gap-1.5 rounded-ng-sm text-left"
            >
              <span
                className={cn(
                  'min-w-0 flex-1 whitespace-pre-wrap wrap-break-word font-mono text-meta leading-relaxed text-fg',
                  !isOpen && 'line-clamp-3',
                )}
              >
                {msg.message}
              </span>
              <span className="mt-0.5 shrink-0 text-fg-3" aria-hidden="true">
                {isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
              </span>
              <span className="sr-only">{isOpen ? 'Hide message details' : 'Show message details'}</span>
            </button>
            {isOpen && (
              <dl id={detailId} className="mt-2 flex flex-col gap-1 text-meta">
                <DetailItem term="time" value={time.full} />
                {msg.app_name && <DetailItem term="app" value={msg.app_name} />}
                {msg.source_ip && <DetailItem term="source" value={msg.source_ip} />}
                {fieldKeys.map((k) => <DetailItem key={k} term={k} value={fields[k]} />)}
                {msg.geo_country && (
                  <DetailItem term="geo" value={`${msg.geo_country}${msg.geo_city ? ` / ${msg.geo_city}` : ''}`} />
                )}
              </dl>
            )}
          </li>
        );
      })}
    </ul>
  );
}

/** One term/value pair of a log message's details; the value wraps instead of overflowing. */
export function DetailItem({ term, value }: { term: string; value: string }) {
  return (
    <div className="flex min-w-0 items-baseline gap-1.5">
      <dt className="shrink-0 font-medium text-fg-2">{term}</dt>
      <dd className="min-w-0 break-all font-mono text-fg">{value}</dd>
    </div>
  );
}
