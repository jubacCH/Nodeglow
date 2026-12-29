'use client';

import { Card, CardHeader } from '@/components/ui/Card';
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table';
import type { HealthState } from '@/lib/status';
import { KV, KVGrid, StatGrid, StatTile, StateLabel, TableCard, UsageBar, isNum, uptime } from './parts';

interface FirewallInterface {
  name?: string;
  status?: string;
  ipaddr?: string;
  media?: string;
  enabled?: boolean;
  [key: string]: unknown;
}

interface FirewallGateway {
  name: string;
  address?: string;
  status?: string;
  status_text?: string;
  loss?: string | null;
  delay?: string | null;
}

interface FirewallData {
  fw_type: string;
  version: string;
  hostname: string;
  cpu_pct: number | null;
  mem_pct: number | null;
  uptime_s: number | null;
  interfaces: FirewallInterface[];
  gateways?: FirewallGateway[];
  /** Sections the API key (OPNsense) or user (pfSense) could not read. */
  unreadable?: string[];
  /** pfSense REST API v2: the privileges those sections need. */
  missing_privileges?: string[];
  /** Older pfSense snapshots only. */
  alerts?: number;
}

// The OPNsense privilege that opens each section (System → Access → Users).
const SECTION_PRIVILEGE: Record<string, string> = {
  resources: 'Lobby: Dashboard',
  time: 'Lobby: Dashboard',
  activity: 'Diagnostics: System Activity',
  interfaces: 'Status: Interfaces',
  gateways: 'System: Gateways',
};

// dpinger states as the collector reports them; "none" is online (or not monitored).
function gatewayState(status: string | undefined): HealthState {
  const s = status?.toLowerCase();
  if (s === 'none') return 'ok';
  if (s === 'down') return 'down';
  if (s === 'loss' || s === 'delay' || s === 'delay+loss') return 'warning';
  return 'unknown';
}

/** A disabled interface has no link by intent: dimmed, not red (it raises no alert). */
function ifaceState(iface: FirewallInterface): HealthState | 'disabled' {
  if (iface.enabled === false) return 'disabled';
  const s = iface.status?.toLowerCase();
  if (s === 'up') return 'ok';
  if (s === 'down' || s === 'no carrier') return 'down';
  return 'unknown';
}

export function FirewallDetail({ data }: { data: FirewallData }) {
  const alerts = isNum(data.alerts) ? data.alerts : null;
  const gateways = data.gateways ?? null;
  const unreadable = data.unreadable ?? [];
  return (
    <div className="space-y-6">
      {/* Stats */}
      <StatGrid>
        <StatTile label="Type" value={data.fw_type ? data.fw_type.toUpperCase() : null} />
        <StatTile label="Uptime" value={uptime(data.uptime_s)} />
        <StatTile label="Interfaces" value={data.interfaces ? data.interfaces.length : null} />
        {gateways ? (
          <StatTile
            label="Gateways down"
            value={unreadable.includes('gateways') ? null : gateways.filter((g) => gatewayState(g.status) === 'down').length}
            state={gateways.some((g) => gatewayState(g.status) === 'down') ? 'down' : undefined}
          />
        ) : (
          <StatTile label="Alerts" value={alerts} state={alerts !== null && alerts > 0 ? 'warning' : undefined} />
        )}
      </StatGrid>

      {/* System info + metrics */}
      <Card as="section" className="space-y-4">
        <CardHeader title="System" className="mb-0" />
        <KVGrid className="md:grid-cols-3">
          <KV label="Hostname" mono>{data.hostname}</KV>
          <KV label="Version" mono>{data.version}</KV>
          <KV label="Firewall">{data.fw_type}</KV>
        </KVGrid>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <UsageBar label="CPU" pct={data.cpu_pct} />
          <UsageBar label="Memory" pct={data.mem_pct} />
        </div>
      </Card>

      {unreadable.length > 0 && (
        <Card as="section">
          {data.fw_type === 'pfsense' ? (
            <p className="text-meta text-fg-2">
              Not readable with this pfSense user: {unreadable.join(', ')}. Give the user{' '}
              {data.missing_privileges?.length
                ? <>these privileges (System → User Manager → Privileges): {data.missing_privileges.join(', ')}.</>
                : 'the REST API privileges for these endpoints (System → User Manager → Privileges).'}
            </p>
          ) : (
            <p className="text-meta text-fg-2">
              Not readable with this API key: {unreadable.join(', ')}. Give its user these privileges in OPNsense
              (System → Access → Users):{' '}
              {Array.from(new Set(unreadable.map((k) => SECTION_PRIVILEGE[k] ?? k))).join(', ')}.
            </p>
          )}
        </Card>
      )}

      {/* Gateways */}
      {gateways && gateways.length > 0 && (
        <TableCard title="Gateways" meta={`${gateways.length}`}>
          <Table>
            <THead>
              <Tr>
                <Th>Status</Th>
                <Th>Name</Th>
                <Th>Address</Th>
                <Th>Loss</Th>
                <Th>Delay</Th>
              </Tr>
            </THead>
            <TBody>
              {gateways.map((gw) => (
                <Tr key={gw.name}>
                  <Td className="whitespace-nowrap">
                    <StateLabel status={gatewayState(gw.status)}>{gw.status_text || gw.status || 'No data'}</StateLabel>
                  </Td>
                  <Td className="font-mono">{gw.name}</Td>
                  <Td muted className="font-mono">{gw.address || '—'}</Td>
                  <Td muted className="num">{gw.loss ?? '—'}</Td>
                  <Td muted className="num">{gw.delay ?? '—'}</Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </TableCard>
      )}

      {/* Interfaces */}
      {data.interfaces && data.interfaces.length > 0 && (
        <TableCard title="Interfaces" meta={`${data.interfaces.length}`}>
          <Table>
            <THead>
              <Tr>
                <Th>Status</Th>
                <Th>Name</Th>
                <Th>IP address</Th>
                <Th>Media</Th>
              </Tr>
            </THead>
            <TBody>
              {data.interfaces.map((iface, i) => (
                <Tr key={iface.name ?? i}>
                  <Td className="whitespace-nowrap">
                    <StateLabel status={ifaceState(iface)}>
                      {iface.enabled === false ? 'Disabled' : (iface.status ?? 'No data')}
                    </StateLabel>
                  </Td>
                  <Td className="font-mono">{iface.name ?? '—'}</Td>
                  <Td muted className="font-mono">{iface.ipaddr || '—'}</Td>
                  <Td muted>{iface.media || '—'}</Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </TableCard>
      )}
    </div>
  );
}
