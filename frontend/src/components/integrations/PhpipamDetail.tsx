'use client';

import { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table';
import { Card, CardHeader } from '@/components/ui/Card';
import { Button } from '@/components/ui/Button';
import { apiErrorMessage, get, post } from '@/lib/api';
import { timeAgo } from '@/lib/utils';
import { useIsAdmin } from '@/stores/auth';
import { useToastStore } from '@/stores/toast';
import Link from 'next/link';
import { StatGrid, StatTile, TableCard, UsageBar, formatDate, usageState } from './parts';

interface PhpipamAddress {
  ip: string;
  hostname: string;
  last_seen: string;
  mac: string;
  subnet_id: number;
  /** CIDR of the subnet (empty in snapshots from before it was collected). */
  subnet?: string;
}

interface PhpipamSubnet {
  id: number;
  cidr: string;
  description: string;
  section: string;
  used: number;
  /** Text: IPv6 subnets exceed a safe integer. */
  maxhosts: string;
  percent: number;
  /** phpIPAM's own alert threshold, 0 = none. */
  threshold: number;
}

interface PhpipamData {
  addresses_total: number;
  addresses_active: number;
  addresses_inactive: number;
  subnets_count: number;
  subnets?: PhpipamSubnet[];
  addresses: PhpipamAddress[];
}

/** The stored result of the last host import (button or interval). */
export interface PhpipamImportResult {
  at: string;
  trigger: 'manual' | 'scheduled';
  added: number;
  merged: number;
  skipped: number;
  errors: string[];
  error_count: number;
}

interface PhpipamImportState {
  import_hours: number;
  last: PhpipamImportResult | null;
}

/** "2 added, 5 merged, 1 skipped" plus the error count, for the toast and the card. */
export function importSummary(r: PhpipamImportResult): string {
  const parts = [`${r.added} added`, `${r.merged} merged`, `${r.skipped} skipped`];
  if (r.error_count > 0) parts.push(`${r.error_count} error${r.error_count === 1 ? '' : 's'}`);
  return parts.join(', ');
}

export function PhpipamDetail({ data, configId }: { data: PhpipamData; configId?: number }) {
  return (
    <div className="space-y-6">
      {configId ? <PhpipamImportCard configId={configId} /> : null}

      {/* Summary stats */}
      <StatGrid>
        <StatTile label="Total addresses" value={data.addresses_total} />
        <StatTile label="Active" value={data.addresses_active} />
        <StatTile label="Inactive" value={data.addresses_inactive} />
        <StatTile label="Subnets" value={data.subnets_count} />
      </StatGrid>

      {data.subnets && data.subnets.length > 0 && (
        <TableCard title="Subnets" meta={`${data.subnets_count}`}>
          <Table>
            <THead>
              <Tr>
                <Th>Subnet</Th>
                <Th>Description</Th>
                <Th>Section</Th>
                <Th className="w-[260px]">Usage</Th>
                <Th numeric>Threshold</Th>
              </Tr>
            </THead>
            <TBody>
              {data.subnets.map((s) => (
                <Tr key={s.id}>
                  <Td className="whitespace-nowrap font-mono">{s.cidr}</Td>
                  <Td className="max-w-[260px] truncate">{s.description || <span className="text-fg-3">—</span>}</Td>
                  <Td muted>{s.section || '—'}</Td>
                  <Td>
                    <UsageBar
                      label={`${s.used} used`}
                      pct={s.percent}
                      detail={`${s.percent.toFixed(1)} %`}
                      state={s.threshold > 0 ? (s.percent >= s.threshold ? 'warning' : 'ok') : usageState(s.percent, 101, 101)}
                    />
                  </Td>
                  <Td numeric muted>{s.threshold > 0 ? `${s.threshold} %` : '—'}</Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </TableCard>
      )}

      {/* Address table */}
      {data.addresses && data.addresses.length > 0 && (
        <TableCard title="Addresses" meta={`${data.addresses.length}`}>
          <Table>
            <THead>
              <Tr>
                <Th>IP</Th>
                <Th>Hostname</Th>
                <Th>MAC</Th>
                <Th numeric>Subnet</Th>
                <Th numeric>Last seen</Th>
              </Tr>
            </THead>
            <TBody>
              {data.addresses.map((a) => (
                <Tr key={`${a.ip}-${a.subnet_id}`}>
                  <Td className="whitespace-nowrap font-mono">
                    <Link href={'/hosts?q=' + encodeURIComponent(a.ip)} className="text-accent hover:underline">{a.ip}</Link>
                  </Td>
                  <Td className="max-w-[260px] truncate">
                    {a.hostname ? <Link href={'/hosts?q=' + encodeURIComponent(a.hostname)} className="text-accent hover:underline">{a.hostname}</Link> : <span className="text-fg-3">—</span>}
                  </Td>
                  <Td muted className="whitespace-nowrap font-mono">{a.mac || '—'}</Td>
                  <Td numeric muted className="whitespace-nowrap font-mono">{a.subnet || a.subnet_id || '—'}</Td>
                  <Td numeric muted className="whitespace-nowrap text-meta">{formatDate(a.last_seen) ?? '—'}</Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </TableCard>
      )}
    </div>
  );
}

function PhpipamImportCard({ configId }: { configId: number }) {
  const isAdmin = useIsAdmin();
  const toast = useToastStore();
  const qc = useQueryClient();
  const [busy, setBusy] = useState(false);
  const key = ['phpipam-import', configId];
  const state = useQuery<PhpipamImportState>({
    queryKey: key,
    queryFn: () => get(`/api/v1/integrations/phpipam/${configId}/import`),
  });
  const last = state.data?.last ?? null;
  const hours = state.data?.import_hours ?? 0;

  async function runImport() {
    setBusy(true);
    try {
      const res = await post<PhpipamImportResult>(`/api/v1/integrations/phpipam/${configId}/import`);
      qc.setQueryData<PhpipamImportState>(key, (old) => ({ import_hours: old?.import_hours ?? hours, last: res }));
      qc.invalidateQueries({ queryKey: ['hosts'] });
      qc.invalidateQueries({ queryKey: ['hosts-v1'] });
      if (res.error_count > 0 && res.added + res.merged === 0) {
        toast.show(`Import failed: ${res.errors[0] ?? 'unknown error'}`, 'error');
      } else {
        toast.show(`Imported into Hosts: ${importSummary(res)}`, res.error_count > 0 ? 'warning' : 'success');
      }
    } catch (e) {
      toast.show(apiErrorMessage(e, 'The import could not be started.'), 'error');
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card as="section" aria-labelledby="phpipam-import-title">
      <CardHeader
        title="Import into Hosts"
        titleId="phpipam-import-title"
        actions={isAdmin ? (
          <Button size="sm" loading={busy} onClick={runImport}>
            {busy ? 'Importing…' : 'Import now'}
          </Button>
        ) : undefined}
        className="flex-wrap"
      />
      <p className="text-ui text-fg-2">
        Adds every active address as a ping host. A host that already has the address is kept and takes the name from
        phpIPAM; nothing is deleted.{' '}
        {state.data && (hours > 0
          ? <>Runs automatically every {hours === 1 ? 'hour' : `${hours} hours`}.</>
          : <>Automatic import is off; set &ldquo;Import into Hosts every N hours&rdquo; in this{' '}
              <Link href="/integration/phpipam" className="text-accent hover:underline">integration&rsquo;s settings</Link>.</>)}
      </p>
      {last && (
        <div className="mt-3 text-ui" role="status">
          <p className={last.error_count > 0 ? 'text-warning' : 'text-fg'}>
            Last import{' '}
            <time dateTime={last.at} title={new Date(last.at).toLocaleString()}>{timeAgo(last.at)}</time>
            {' '}({last.trigger === 'manual' ? 'started by hand' : 'automatic'}): {importSummary(last)}
          </p>
          {last.errors.length > 0 && (
            <ul className="mt-1 list-disc space-y-0.5 pl-5 font-mono text-meta text-down">
              {last.errors.map((e, i) => <li key={i} className="wrap-break-word">{e}</li>)}
              {last.error_count > last.errors.length && (
                <li className="list-none text-fg-3">and {last.error_count - last.errors.length} more</li>
              )}
            </ul>
          )}
        </div>
      )}
    </Card>
  );
}
