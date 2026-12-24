'use client';

import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table';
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

export function PhpipamDetail({ data }: { data: PhpipamData }) {
  return (
    <div className="space-y-6">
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
