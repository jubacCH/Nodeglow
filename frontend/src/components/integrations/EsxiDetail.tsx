'use client';

import { Card, CardHeader } from '@/components/ui/Card';
import { Badge } from '@/components/ui/Badge';
import { StatusPill } from '@/components/ui/StatusPill';
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table';
import type { HealthState } from '@/lib/status';
import { KV, KVGrid, SectionTitle, StatGrid, StatTile, TableCard, UsageBar, formatBytes, formatDate, isNum, uptime } from './parts';

interface EsxiAbout {
  full_name: string | null;
  version: string | null;
  build: string | null;
  api_version: string | null;
}

interface EsxiHost {
  id: string;
  name: string;
  connection_state: string | null;
  power_state: string | null;
  maintenance: boolean | null;
  overall_status: string | null;
  vendor: string | null;
  model: string | null;
  cpu_model: string | null;
  cpu_cores: number | null;
  cpu_threads: number | null;
  cpu_mhz_total: number | null;
  cpu_used_mhz: number | null;
  cpu_pct: number | null;
  mem_total: number | null;
  mem_used: number | null;
  mem_pct: number | null;
  uptime_s: number | null;
  boot_time: string | null;
  net_kbps: number | null;
  disk_kbps: number | null;
}

interface EsxiVm {
  id: string;
  name: string;
  power_state: string | null;
  overall_status: string | null;
  template: boolean | null;
  cpu_count: number | null;
  memory_mib: number | null;
  cpu_used_mhz: number | null;
  host_mem_mib: number | null;
  storage_committed: number | null;
  guest_os: string | null;
  ip_address: string | null;
}

interface EsxiDatastore {
  id: string;
  name: string;
  type: string | null;
  accessible: boolean | null;
  capacity: number | null;
  used: number | null;
  pct: number | null;
}

interface EsxiTotals {
  hosts_total: number | null;
  hosts_connected: number | null;
  vms_total: number | null;
  vms_powered_on: number | null;
  templates_total: number | null;
  datastores_total: number | null;
}

interface EsxiData {
  collected_at?: string;
  about: EsxiAbout | null;
  hosts: EsxiHost[] | null;
  vms: EsxiVm[] | null;
  datastores: EsxiDatastore[] | null;
  totals?: EsxiTotals;
  unavailable?: string[];
}

function statusState(v: string | null | undefined): HealthState {
  if (v === 'green') return 'ok';
  if (v === 'red') return 'down';
  if (v === 'yellow') return 'warning';
  return 'unknown';
}

function powerState(v: string | null | undefined): HealthState {
  if (v === 'poweredOn') return 'ok';
  if (v === 'suspended') return 'warning';
  return 'unknown';
}

/** camelCase vSphere enum → words ("notResponding" → "not responding"). */
function pretty(v: string | null | undefined): string | undefined {
  return v ? v.replace(/([a-z])([A-Z])/g, '$1 $2').toLowerCase() : undefined;
}

/** KB/s → readable throughput. */
function throughput(kbps: number | null | undefined): string | null {
  if (!isNum(kbps)) return null;
  return `${formatBytes(kbps * 1024)}/s`;
}

function HostCard({ h }: { h: EsxiHost }) {
  const connected = h.connection_state === 'connected';
  return (
    <Card as="section" className="space-y-4">
      <CardHeader
        title={h.name}
        meta={
          <span className="flex flex-wrap items-center gap-2">
            <StatusPill status={connected ? statusState(h.overall_status) : 'down'} size="sm">
              {connected ? h.overall_status || undefined : pretty(h.connection_state)}
            </StatusPill>
            {h.maintenance && <Badge>maintenance</Badge>}
          </span>
        }
      />
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <UsageBar
          label="CPU"
          pct={h.cpu_pct}
          detail={isNum(h.cpu_pct) && isNum(h.cpu_used_mhz) && isNum(h.cpu_mhz_total)
            ? `${(h.cpu_used_mhz / 1000).toFixed(1)} / ${(h.cpu_mhz_total / 1000).toFixed(1)} GHz (${h.cpu_pct.toFixed(1)} %)`
            : undefined}
        />
        <UsageBar
          label="Memory"
          pct={h.mem_pct}
          detail={isNum(h.mem_pct) && isNum(h.mem_used) && isNum(h.mem_total)
            ? `${formatBytes(h.mem_used)} / ${formatBytes(h.mem_total)} (${h.mem_pct.toFixed(1)} %)`
            : undefined}
        />
      </div>
      <KVGrid>
        <KV label="Network">{throughput(h.net_kbps)}</KV>
        <KV label="Disk I/O">{throughput(h.disk_kbps)}</KV>
        <KV label="Uptime">{uptime(h.uptime_s)}</KV>
        <KV label="Booted">{formatDate(h.boot_time)}</KV>
        <KV label="Hardware">{[h.vendor, h.model].filter(Boolean).join(' ') || null}</KV>
        <KV label="CPU">{h.cpu_model}</KV>
        <KV label="Cores / threads">
          {isNum(h.cpu_cores) ? `${h.cpu_cores} / ${isNum(h.cpu_threads) ? h.cpu_threads : '—'}` : null}
        </KV>
        <KV label="Power">{pretty(h.power_state)}</KV>
      </KVGrid>
    </Card>
  );
}

export function EsxiDetail({ data }: { data: EsxiData }) {
  const { about, hosts, vms, datastores } = data;
  const totals = data.totals ?? ({} as Partial<EsxiTotals>);
  const unavailable = data.unavailable ?? [];
  const vmsLine = isNum(totals.vms_powered_on) && isNum(totals.vms_total)
    ? `${totals.vms_powered_on}/${totals.vms_total}`
    : null;
  const hostsLine = isNum(totals.hosts_connected) && isNum(totals.hosts_total)
    ? `${totals.hosts_connected}/${totals.hosts_total}`
    : null;
  const realVms = (vms ?? []).filter((v) => !v.template);

  return (
    <div className="space-y-6">
      {unavailable.length > 0 && (
        <Card as="section">
          <CardHeader title="Not available" meta={`${unavailable.length}`} />
          <ul className="space-y-1 text-ui text-fg-2">
            {unavailable.map((u) => (
              <li key={u} className="wrap-break-word">{u}</li>
            ))}
          </ul>
        </Card>
      )}

      {about && (
        <Card as="section">
          <CardHeader title="ESXi" />
          <KVGrid className="md:grid-cols-3">
            <KV label="Product">{about.full_name}</KV>
            <KV label="Version" mono>{about.version}</KV>
            <KV label="Build" mono>{about.build}</KV>
          </KVGrid>
        </Card>
      )}

      <StatGrid>
        <StatTile
          label="Host connected"
          value={hostsLine}
          state={isNum(totals.hosts_connected) && isNum(totals.hosts_total) && totals.hosts_connected < totals.hosts_total ? 'down' : undefined}
        />
        <StatTile label="VMs powered on" value={vmsLine} />
        <StatTile label="Templates" value={totals.templates_total} />
        <StatTile label="Datastores" value={totals.datastores_total} />
      </StatGrid>

      {(hosts ?? []).map((h) => <HostCard key={h.id || h.name} h={h} />)}

      {datastores && datastores.length > 0 && (
        <section>
          <SectionTitle meta={`${datastores.length}`}>Datastores</SectionTitle>
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            {datastores.map((d) => (
              <Card key={d.id || d.name} padding="sm" className="space-y-3">
                <div className="flex min-w-0 items-center justify-between gap-2">
                  <span className="truncate text-ui font-medium text-fg">{d.name}</span>
                  <span className="flex items-center gap-2">
                    {d.accessible === false && <StatusPill status="down" size="sm">inaccessible</StatusPill>}
                    {d.type && <Badge>{d.type}</Badge>}
                  </span>
                </div>
                <UsageBar
                  label="Usage"
                  pct={d.pct}
                  detail={isNum(d.pct) && isNum(d.used) && isNum(d.capacity)
                    ? `${formatBytes(d.used)} / ${formatBytes(d.capacity)} (${d.pct.toFixed(1)} %)`
                    : undefined}
                />
              </Card>
            ))}
          </div>
        </section>
      )}

      {realVms.length > 0 && (
        <TableCard title="Virtual machines" meta={`${realVms.length}`} maxHeight={480}>
          <Table>
            <THead>
              <Tr>
                <Th>Name</Th>
                <Th>Power</Th>
                <Th>Status</Th>
                <Th numeric>vCPU</Th>
                <Th numeric>Memory</Th>
                <Th numeric>CPU used</Th>
                <Th numeric>Disk</Th>
                <Th>IP</Th>
                <Th>Guest OS</Th>
              </Tr>
            </THead>
            <TBody>
              {realVms.map((v) => (
                <Tr key={v.id || v.name}>
                  <Td className="whitespace-nowrap">{v.name}</Td>
                  <Td><StatusPill status={powerState(v.power_state)} size="sm">{pretty(v.power_state)}</StatusPill></Td>
                  <Td><StatusPill status={statusState(v.overall_status)} size="sm">{v.overall_status || undefined}</StatusPill></Td>
                  <Td numeric>{isNum(v.cpu_count) ? v.cpu_count : '—'}</Td>
                  <Td numeric className="whitespace-nowrap">
                    {isNum(v.memory_mib) ? formatBytes(v.memory_mib * 1024 * 1024) : '—'}
                  </Td>
                  <Td numeric className="whitespace-nowrap">{isNum(v.cpu_used_mhz) ? `${v.cpu_used_mhz} MHz` : '—'}</Td>
                  <Td numeric className="whitespace-nowrap">{formatBytes(v.storage_committed) ?? '—'}</Td>
                  <Td muted className="whitespace-nowrap font-mono">{v.ip_address ?? '—'}</Td>
                  <Td muted>{v.guest_os ?? '—'}</Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </TableCard>
      )}
    </div>
  );
}
