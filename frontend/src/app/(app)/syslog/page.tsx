'use client';

import { Fragment, Suspense, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { ChevronDown, ChevronRight, MapPin, Radio, ScrollText, SearchX, SlidersHorizontal } from 'lucide-react';
import { PageHeader } from '@/components/layout/PageHeader';
import { DetailItem, LogCards } from '@/components/syslog/LogCards';
import { RefusedSourcesNotice } from '@/components/syslog/RefusedSourcesNotice';
import { SyslogLiveTail } from '@/components/syslog/SyslogLiveTail';
import {
  SEVERITY_FILTER_OPTIONS, SEVERITY_LABELS, SeverityBadge, formatLogTime, hostHref,
} from '@/components/syslog/severity';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { EmptyState } from '@/components/ui/EmptyState';
import { ExportButton } from '@/components/ui/ExportButton';
import { Field, Select } from '@/components/ui/Field';
import { QueryErrorState, StaleDataBanner, formatAsOf } from '@/components/ui/QueryState';
import { Skeleton } from '@/components/ui/Skeleton';
import { TBody, THead, Table, TableContainer, Td, Th, Tr } from '@/components/ui/Table';
import { useSyslog, useSyslogSources } from '@/hooks/queries/useSyslog';
import { useDebouncedValue } from '@/hooks/useDebouncedValue';
import { useMediaQuery } from '@/hooks/useMediaQuery';
import { logPageStateFromParams } from '@/lib/logsLink';
import { cn } from '@/lib/utils';
import type { SyslogMessage } from '@/types';
import { SearchInput } from '@/components/ui/SearchInput';

const PAGE_SIZE = 200;

/** Time ranges of the Logs page, in minutes. The API accepts up to 30 days. */
const RANGES: { minutes: number; label: string; phrase: string }[] = [
  { minutes: 15, label: 'Last 15 minutes', phrase: 'the last 15 min' },
  { minutes: 60, label: 'Last hour', phrase: 'the last hour' },
  { minutes: 360, label: 'Last 6 hours', phrase: 'the last 6 h' },
  { minutes: 1440, label: 'Last 24 hours', phrase: 'the last 24 h' },
  { minutes: 10080, label: 'Last 7 days', phrase: 'the last 7 days' },
  { minutes: 43200, label: 'Last 30 days', phrase: 'the last 30 days' },
];
const DEFAULT_RANGE = 1440;

/** Below this width the list shows cards and the filters fold behind one button. */
const NARROW_QUERY = '(max-width: 759px)';

type SortKey = 'timestamp' | 'severity' | 'hostname' | 'app';
type SortDir = 'asc' | 'desc';

/** Stable row identity, so an expanded row stays open across the 10 s refetch and re-sorting. */
function rowKey(m: SyslogMessage, dup: number) {
  return `${m.timestamp}|${m.hostname}|${m.severity}|${m.template_hash || m.message.slice(0, 64)}|${dup}`;
}

export default function SyslogPage() {
  return (
    <Suspense fallback={null}>
      <SyslogView />
    </Suspense>
  );
}

function SyslogView() {
  useEffect(() => { document.title = 'Logs | Nodeglow'; }, []);
  // Links from elsewhere (an alert rule's incident) preset the filters (#276).
  const params = useSearchParams();
  const [initial] = useState(() => logPageStateFromParams(params));
  const [search, setSearch] = useState(initial.search ?? '');
  const [selectedSeverity, setSelectedSeverity] = useState<string | undefined>(initial.severity);
  const [selectedHost, setSelectedHost] = useState<string>(initial.hostname ?? '');
  const [selectedApp, setSelectedApp] = useState<string>(initial.app ?? '');
  const [rangeMinutes, setRangeMinutes] = useState<number>(
    initial.minutes !== undefined && RANGES.some((r) => r.minutes === initial.minutes) ? initial.minutes : DEFAULT_RANGE,
  );
  const [liveEnabled, setLiveEnabled] = useState(false);
  const [expandedRow, setExpandedRow] = useState<string | null>(null);
  const [sortKey, setSortKey] = useState<SortKey>('timestamp');
  const [sortDir, setSortDir] = useState<SortDir>('desc');
  const [filtersOpen, setFiltersOpen] = useState(false);
  const narrow = useMediaQuery(NARROW_QUERY);

  // Search, host, app, severity and time range are applied by the server, so the
  // search reaches every stored message in the range, not just one page.
  const debouncedSearch = useDebouncedValue(search.trim(), 300);
  const {
    data, isLoading, isError, error, refetch, dataUpdatedAt, isFetching, isPlaceholderData,
    hasNextPage, fetchNextPage, isFetchingNextPage,
  } = useSyslog({
    severity: selectedSeverity,
    hostname: selectedHost || undefined,
    app: selectedApp || undefined,
    search: debouncedSearch || undefined,
    minutes: rangeMinutes,
    pageSize: PAGE_SIZE,
  });
  const messages = useMemo(() => data?.pages.flat(), [data]);
  const range = RANGES.find((r) => r.minutes === rangeMinutes) ?? RANGES[3];

  // Every sender of the time range, so a quiet host can be picked although
  // none of its messages is among the newest ones.
  const { data: sources } = useSyslogSources(rangeMinutes);
  const hosts = useMemo(() => {
    const names = new Set((sources?.sources ?? []).map((s) => s.hostname).filter(Boolean));
    if (selectedHost) names.add(selectedHost);
    return Array.from(names).sort();
  }, [sources, selectedHost]);
  const apps = useMemo(() => {
    const names = new Set((sources?.apps ?? []).map((a) => a.app_name).filter(Boolean));
    if (selectedApp) names.add(selectedApp);
    return Array.from(names).sort();
  }, [sources, selectedApp]);

  // Key every message once, then filter + sort.
  const keyed = useMemo(() => {
    if (!messages) return [];
    const seen = new Map<string, number>();
    return messages.map((m) => {
      const base = rowKey(m, 0);
      const n = seen.get(base) ?? 0;
      seen.set(base, n + 1);
      return { msg: m, key: n === 0 ? base : rowKey(m, n) };
    });
  }, [messages]);

  const filtered = useMemo(() => {
    return [...keyed].sort((x, y) => {
      const a = x.msg;
      const b = y.msg;
      let cmp = 0;
      if (sortKey === 'timestamp') cmp = a.timestamp.localeCompare(b.timestamp);
      else if (sortKey === 'severity') cmp = a.severity - b.severity;
      else if (sortKey === 'hostname') cmp = a.hostname.localeCompare(b.hostname);
      else if (sortKey === 'app') cmp = (a.app_name || '').localeCompare(b.app_name || '');
      return sortDir === 'asc' ? cmp : -cmp;
    });
  }, [keyed, sortKey, sortDir]);

  function toggleSort(key: SortKey) {
    if (sortKey === key) {
      setSortDir((d) => (d === 'asc' ? 'desc' : 'asc'));
    } else {
      setSortKey(key);
      setSortDir(key === 'severity' || key === 'app' ? 'asc' : 'desc');
    }
  }

  const sortOf = (key: SortKey) => (sortKey === key ? sortDir : 'none');
  const hasFilters = Boolean(
    search || selectedSeverity !== undefined || selectedHost || selectedApp || rangeMinutes !== DEFAULT_RANGE,
  );
  // Filters folded behind the phone's "Filters" button (search stays visible).
  const foldedActive = [
    selectedSeverity !== undefined, Boolean(selectedHost), Boolean(selectedApp), rangeMinutes !== DEFAULT_RANGE,
  ].filter(Boolean).length;
  const resetFilters = () => {
    setSearch(''); setSelectedSeverity(undefined); setSelectedHost(''); setSelectedApp(''); setRangeMinutes(DEFAULT_RANGE);
  };
  const asOf = formatAsOf(dataUpdatedAt);
  const loadedCount = messages?.length ?? 0;
  const pagesLoaded = data?.pages.length ?? 0;
  // A new filter is on its way; the rows shown still belong to the old one.
  const updating = isFetching && isPlaceholderData;

  return (
    <div>
      <PageHeader
        title="Logs"
        description={
          <>
            Syslog messages from all sources, newest first
            {asOf && <> · Updated {asOf}</>}
          </>
        }
        actions={
          <>
            <Button
              variant={liveEnabled ? 'secondary' : 'ghost'}
              size="sm"
              aria-pressed={liveEnabled}
              onClick={() => setLiveEnabled((v) => !v)}
            >
              <Radio size={14} aria-hidden="true" />
              {liveEnabled ? 'Stop live tail' : 'Live tail'}
            </Button>
            {filtered.length > 0 && (
              <ExportButton
                data={filtered.map(({ msg: m }) => ({
                  timestamp: m.timestamp,
                  severity: SEVERITY_LABELS[m.severity] ?? m.severity,
                  hostname: m.hostname,
                  app: m.app_name,
                  message: m.message,
                }))}
                filename="syslog"
                columns={[
                  { key: 'timestamp', label: 'Timestamp' },
                  { key: 'severity', label: 'Severity' },
                  { key: 'hostname', label: 'Hostname' },
                  { key: 'app', label: 'App' },
                  { key: 'message', label: 'Message' },
                ]}
              />
            )}
          </>
        }
      />

      <SyslogLiveTail enabled={liveEnabled} severity={selectedSeverity} app={selectedApp || undefined} />

      {/* Filters */}
      <div role="search" aria-label="Filter log messages" className="mb-3 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-[minmax(0,1fr)_170px_180px_170px_170px]">
        <Field label="Search">
          <SearchInput
            value={search}
            onValueChange={setSearch}
            placeholder="Message text or app…"
          />
        </Field>
        <div className="min-[760px]:hidden">
          <Button
            variant="secondary"
            size="sm"
            aria-expanded={filtersOpen}
            aria-controls="log-filters-more"
            onClick={() => setFiltersOpen((v) => !v)}
          >
            <SlidersHorizontal size={14} aria-hidden="true" />
            {filtersOpen ? 'Hide filters' : 'Filters'}
            {foldedActive > 0 && (
                <>
                  <span aria-hidden="true" className="num rounded-chip bg-accent-soft px-1.5 text-micro text-accent">{foldedActive}</span>
                  <span className="sr-only">, {foldedActive} active</span>
                </>
              )}
          </Button>
        </div>
        <div id="log-filters-more" className={cn('contents', !filtersOpen && 'max-[759px]:hidden')}>
          <Field label="Time range">
            <Select value={rangeMinutes} onChange={(e) => setRangeMinutes(Number(e.target.value))}>
              {RANGES.map((r) => (
                <option key={r.minutes} value={r.minutes}>{r.label}</option>
              ))}
            </Select>
          </Field>
          <Field
            label="Host"
            hint={sources?.truncated ? `First ${sources.sources.length} senders by name; narrow the time range to see others.` : undefined}
          >
            <Select value={selectedHost} onChange={(e) => setSelectedHost(e.target.value)}>
              <option value="">All hosts</option>
              {hosts.map((h) => (
                <option key={h} value={h}>{h}</option>
              ))}
            </Select>
          </Field>
          <Field
            label="App"
            hint={sources?.apps_truncated ? `First ${sources.apps.length} apps by name; narrow the time range to see others.` : undefined}
          >
            <Select value={selectedApp} onChange={(e) => setSelectedApp(e.target.value)}>
              <option value="">All apps</option>
              {apps.map((a) => (
                <option key={a} value={a}>{a}</option>
              ))}
            </Select>
          </Field>
          <Field label="Severity">
            <Select
              value={selectedSeverity ?? ''}
              onChange={(e) => setSelectedSeverity(e.target.value === '' ? undefined : e.target.value)}
            >
              {SEVERITY_FILTER_OPTIONS.map((o) => (
                <option key={o.value} value={o.value}>{o.label}</option>
              ))}
            </Select>
          </Field>
        </div>
      </div>

      <div className="mb-3 flex flex-wrap items-center justify-between gap-2 text-meta text-fg-3">
        <p aria-live="polite">
          {updating
            ? 'Updating…'
            : messages
              ? hasNextPage
                ? <>Newest <span className="num text-fg-2">{loadedCount}</span> messages in {range.phrase}. Older ones load at the end of the list.</>
                : <><span className="num text-fg-2">{loadedCount}</span> {loadedCount === 1 ? 'message' : 'messages'} in {range.phrase}.</>
              : ' '}
          {pagesLoaded > 1 && !updating && <> Automatic refresh is paused while older messages are shown.</>}
        </p>
        <span className="flex gap-2">
          {pagesLoaded > 1 && (
            <Button variant="ghost" size="sm" onClick={() => refetch()} disabled={isFetching}>Refresh</Button>
          )}
          {hasFilters && (
            <Button variant="ghost" size="sm" onClick={resetFilters}>Reset filters</Button>
          )}
        </span>
      </div>

      {isError && messages && <StaleDataBanner error={error} onRetry={refetch} updatedAt={dataUpdatedAt} />}

      <RefusedSourcesNotice />

      <Card padding="none" className="overflow-hidden">
        {!isLoading && isError && !messages ? (
          <QueryErrorState error={error} onRetry={refetch} title="Could not load log messages" />
        ) : !isLoading && filtered.length === 0 ? (
          hasFilters ? (
            <EmptyState
              variant="no-results"
              icon={SearchX}
              title="No messages match these filters"
              description={`Nothing in ${range.phrase} matches. ${rangeMinutes < RANGES[RANGES.length - 1].minutes ? 'Choose a longer time range, widen' : 'Widen'} the severity or clear the search.`}
              action={<Button variant="secondary" size="sm" onClick={resetFilters}>Reset filters</Button>}
            />
          ) : (
            <EmptyState
              variant="not-configured"
              icon={ScrollText}
              title="No log messages received yet"
              description="Send syslog from your devices (default UDP 514, TCP 1514) to Nodeglow, or install an agent to collect log files and event logs."
              action={<Link href="/agents" className="text-ui font-medium text-accent hover:text-accent-hover">Set up agents</Link>}
            />
          )
        ) : narrow ? (
          <>
            {isLoading ? (
              <ul aria-label="Log messages" aria-busy="true" className="divide-y divide-border">
                {Array.from({ length: 8 }).map((_, i) => (
                  <li key={i} className="space-y-2 px-4 py-3">
                    <Skeleton className="h-3.5 w-40" />
                    <Skeleton className="h-3.5 w-full" />
                  </li>
                ))}
              </ul>
            ) : (
              <LogCards
                items={filtered}
                label="Log messages"
                expandedKey={expandedRow}
                onToggle={setExpandedRow}
                onSelectApp={setSelectedApp}
                busy={updating}
              />
            )}
            {hasNextPage && (
              <div className="flex justify-center border-t border-border p-3">
                <Button variant="secondary" size="sm" onClick={() => fetchNextPage()} disabled={isFetchingNextPage}>
                  {isFetchingNextPage ? 'Loading…' : `Load ${PAGE_SIZE} older messages`}
                </Button>
              </div>
            )}
          </>
        ) : (
          <TableContainer maxHeight="calc(100vh - 300px)" className="min-h-[240px]">
            <Table density="compact" aria-label="Log messages" aria-busy={isLoading || updating || undefined}>
              <THead sticky>
                <Tr>
                  <Th className="w-[1%]"><span className="sr-only">Details</span></Th>
                  <Th className="w-[1%]" sort={sortOf('timestamp')} onSort={() => toggleSort('timestamp')}>Time</Th>
                  <Th className="w-[1%]" sort={sortOf('severity')} onSort={() => toggleSort('severity')}>Severity</Th>
                  <Th className="w-[1%]" sort={sortOf('hostname')} onSort={() => toggleSort('hostname')}>Host</Th>
                  <Th className="w-[1%] max-[759px]:hidden" sort={sortOf('app')} onSort={() => toggleSort('app')}>App</Th>
                  <Th>Message</Th>
                </Tr>
              </THead>
              <TBody>
                {isLoading &&
                  Array.from({ length: 12 }).map((_, i) => (
                    <Tr key={i}>
                      <Td><Skeleton className="h-3.5 w-3.5" /></Td>
                      <Td><Skeleton className="h-3.5 w-20" /></Td>
                      <Td><Skeleton className="h-3.5 w-14" /></Td>
                      <Td><Skeleton className="h-3.5 w-24" /></Td>
                      <Td className="max-[759px]:hidden"><Skeleton className="h-3.5 w-16" /></Td>
                      <Td><Skeleton className="h-3.5 w-full" /></Td>
                    </Tr>
                  ))}
                {filtered.map(({ msg, key }) => {
                  const fields = msg.extracted_fields ?? {};
                  const fieldKeys = Object.keys(fields);
                  const isExpanded = expandedRow === key;
                  const time = formatLogTime(msg.timestamp);
                  const detailId = `log-detail-${key.replace(/[^a-zA-Z0-9_-]/g, '')}`.slice(0, 120);
                  return (
                    <Fragment key={key}>
                      <Tr selected={isExpanded} className="hover:bg-hover">
                        <Td className="pr-0">
                          <button
                            type="button"
                            aria-expanded={isExpanded}
                            aria-controls={isExpanded ? detailId : undefined}
                            aria-label={isExpanded ? 'Hide message details' : 'Show message details'}
                            onClick={() => setExpandedRow(isExpanded ? null : key)}
                            className="grid h-[22px] w-[22px] place-items-center rounded-ng-sm text-fg-3 hover:bg-surface-2 hover:text-fg"
                          >
                            {isExpanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
                          </button>
                        </Td>
                        <Td className="whitespace-nowrap font-mono text-meta text-fg-2">
                          <time dateTime={msg.timestamp} title={time.full}>{time.short}</time>
                        </Td>
                        <Td><SeverityBadge severity={msg.severity} /></Td>
                        <Td className="whitespace-nowrap font-mono text-meta">
                          <Link href={hostHref(msg.host_id, msg.hostname)} className="text-fg-2 hover:text-accent">
                            {msg.hostname || '—'}
                          </Link>
                        </Td>
                        <Td className="whitespace-nowrap font-mono text-meta max-[759px]:hidden">
                          {msg.app_name ? (
                            <button
                              type="button"
                              onClick={() => setSelectedApp(msg.app_name)}
                              aria-label={`Show only messages from ${msg.app_name}`}
                              title={`Show only messages from ${msg.app_name}`}
                              className="max-w-[160px] truncate rounded-ng-sm text-left text-fg-2 hover:text-accent"
                            >
                              {msg.app_name}
                            </button>
                          ) : (
                            <span className="text-fg-3">—</span>
                          )}
                        </Td>
                        <Td className="w-full max-w-0 max-[759px]:min-w-[280px]">
                          <span className="flex min-w-0 items-center gap-2">
                            <span className="truncate font-mono text-meta text-fg" title={msg.message}>{msg.message}</span>
                            {fieldKeys.length > 0 && (
                              <span className="shrink-0 rounded-chip bg-surface-2 px-1.5 text-micro text-fg-3 max-[759px]:hidden">
                                {fieldKeys.length} fields
                              </span>
                            )}
                            {msg.geo_country && (
                              <span className="inline-flex shrink-0 items-center gap-1 rounded-chip bg-surface-2 px-1.5 text-micro text-fg-3 max-[759px]:hidden">
                                <MapPin size={10} aria-hidden="true" />{msg.geo_country}
                              </span>
                            )}
                          </span>
                        </Td>
                      </Tr>
                      {isExpanded && (
                        <tr id={detailId} className="border-b border-border bg-bg">
                          <td colSpan={6} className="px-4 py-3">
                            <pre className="whitespace-pre-wrap wrap-break-word font-mono text-meta leading-relaxed text-fg">{msg.message}</pre>
                            <dl className="mt-2 flex flex-wrap gap-x-6 gap-y-1.5 text-meta">
                              <DetailItem term="time" value={time.full} />
                              {msg.app_name && <DetailItem term="app" value={msg.app_name} />}
                              {msg.source_ip && <DetailItem term="source" value={msg.source_ip} />}
                              {fieldKeys.map((k) => <DetailItem key={k} term={k} value={fields[k]} />)}
                              {msg.geo_country && (
                                <DetailItem term="geo" value={`${msg.geo_country}${msg.geo_city ? ` / ${msg.geo_city}` : ''}`} />
                              )}
                            </dl>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </TBody>
            </Table>
            {hasNextPage && (
              <div className="flex justify-center border-t border-border p-3">
                <Button variant="secondary" size="sm" onClick={() => fetchNextPage()} disabled={isFetchingNextPage}>
                  {isFetchingNextPage ? 'Loading…' : `Load ${PAGE_SIZE} older messages`}
                </Button>
              </div>
            )}
          </TableContainer>
        )}
      </Card>
    </div>
  );
}
