'use client';

import { Card, CardHeader } from '@/components/ui/Card';
import { Pill } from '@/components/ui/Tag';
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table';
import { KV, KVGrid, StatGrid, StatTile, StateLabel, TableCard, formatDate } from './parts';

interface HassAutomation {
  entity_id: string;
  name: string;
  state: string;
  last_triggered: string | null;
}

interface HassPerson {
  name: string;
  state: string;
}

interface HassUnavailable {
  entity_id: string;
  name: string;
  since: string | null;
}

interface HassUpdate {
  entity_id: string;
  name: string;
  installed_version: string | null;
  latest_version: string | null;
}

interface HassData {
  version: string;
  location_name: string;
  timezone: string;
  components: number;
  entities: {
    total: number;
    by_domain: Record<string, number>;
  };
  /** Absent in snapshots taken before Nodeglow collected them. */
  recovery_mode?: boolean;
  safe_mode?: boolean;
  unavailable_count?: number;
  unavailable?: HassUnavailable[];
  updates?: HassUpdate[];
  automations: HassAutomation[];
  persons: HassPerson[];
}

/** Automation state: off is intentional (dimmed), unavailable/unknown is no data. */
function AutomationState({ state }: { state: string | null | undefined }) {
  if (state === 'on') return <StateLabel status="ok">on</StateLabel>;
  if (state === 'off') return <StateLabel status="disabled">off</StateLabel>;
  return <StateLabel status="unknown">{state || 'No data'}</StateLabel>;
}

export function HassDetail({ data }: { data: HassData }) {
  const domains = Object.entries(data.entities?.by_domain ?? {}).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  const unavailable = data.unavailable ?? [];
  const unavailableCount = data.unavailable_count;
  const updates = data.updates;
  // In recovery mode most integrations are not loaded: zero says nothing.
  const zeroIsOk = !data.recovery_mode;

  return (
    <div className="space-y-6">
      {/* Stats */}
      <StatGrid>
        <StatTile label="Total entities" value={data.entities?.total} />
        <StatTile
          label="Unavailable"
          value={unavailableCount}
          state={unavailableCount ? 'warning' : unavailableCount === 0 && zeroIsOk ? 'ok' : undefined}
        />
        <StatTile
          label="Updates available"
          value={updates?.length}
          state={updates?.length ? 'warning' : updates && zeroIsOk ? 'ok' : undefined}
        />
        <StatTile label="Automations" value={data.automations?.length} />
      </StatGrid>

      {/* Unavailable entities: their device or integration does not answer Home Assistant */}
      {unavailable.length > 0 && (
        <TableCard
          title="Unavailable entities"
          meta={unavailableCount && unavailableCount > unavailable.length
            ? `${unavailable.length} of ${unavailableCount}`
            : `${unavailable.length}`}
          maxHeight={420}
        >
          <Table>
            <THead>
              <Tr>
                <Th>Name</Th>
                <Th>Entity</Th>
                <Th numeric>Unavailable since</Th>
              </Tr>
            </THead>
            <TBody>
              {unavailable.map((e) => (
                <Tr key={e.entity_id}>
                  <Td className="max-w-[320px] truncate">{e.name}</Td>
                  <Td className="max-w-[320px] truncate font-mono text-meta text-fg-2">{e.entity_id}</Td>
                  <Td numeric muted className="whitespace-nowrap text-meta">{formatDate(e.since) ?? '—'}</Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </TableCard>
      )}

      {/* Pending updates (Home Assistant itself, add-ons, device firmware) */}
      {updates && updates.length > 0 && (
        <TableCard title="Updates available" meta={`${updates.length}`}>
          <Table>
            <THead>
              <Tr>
                <Th>Name</Th>
                <Th>Installed</Th>
                <Th>Latest</Th>
              </Tr>
            </THead>
            <TBody>
              {updates.map((u) => (
                <Tr key={u.entity_id}>
                  <Td className="max-w-[320px] truncate">{u.name}</Td>
                  <Td className="whitespace-nowrap font-mono text-meta">{u.installed_version ?? '—'}</Td>
                  <Td className="whitespace-nowrap font-mono text-meta">{u.latest_version ?? '—'}</Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </TableCard>
      )}

      {/* System info */}
      <Card as="section">
        <CardHeader title="Instance" />
        <KVGrid>
          <KV label="Location">{data.location_name}</KV>
          <KV label="Version" mono>{data.version}</KV>
          <KV label="Timezone">{data.timezone}</KV>
          <KV label="Components">{data.components}</KV>
          {data.recovery_mode !== undefined && (
            <KV label="Mode">
              {data.recovery_mode
                ? <StateLabel status="down">Recovery mode: configuration not loaded</StateLabel>
                : data.safe_mode
                  ? <StateLabel status="warning">Safe mode: custom integrations not loaded</StateLabel>
                  : <StateLabel status="ok">Normal</StateLabel>}
            </KV>
          )}
        </KVGrid>
      </Card>

      {/* Entity domains */}
      {domains.length > 0 && (
        <Card as="section">
          <CardHeader title="Entities by domain" meta={`${domains.length}`} />
          <ul className="grid grid-cols-2 gap-2 md:grid-cols-4 lg:grid-cols-5">
            {domains.map(([domain, count]) => (
              <li key={domain} className="flex min-w-0 items-center justify-between gap-2 rounded-ctl bg-surface-2 px-3 py-2">
                <span className="truncate font-mono text-meta text-fg-2">{domain}</span>
                <span className="num shrink-0 text-meta text-fg-3">{count}</span>
              </li>
            ))}
          </ul>
        </Card>
      )}

      {/* Automations */}
      {data.automations && data.automations.length > 0 && (
        <TableCard title="Automations" meta={`${data.automations.length}`}>
          <Table>
            <THead>
              <Tr>
                <Th>State</Th>
                <Th>Name</Th>
                <Th numeric>Last triggered</Th>
              </Tr>
            </THead>
            <TBody>
              {data.automations.map((a) => (
                <Tr key={a.entity_id}>
                  <Td className="whitespace-nowrap"><AutomationState state={a.state} /></Td>
                  <Td className="max-w-[320px] truncate">{a.name}</Td>
                  <Td numeric muted className="whitespace-nowrap text-meta">{formatDate(a.last_triggered) ?? '—'}</Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </TableCard>
      )}

      {/* Persons */}
      {data.persons && data.persons.length > 0 && (
        <Card as="section">
          <CardHeader title="Persons" />
          <div className="flex flex-wrap gap-2">
            {data.persons.map((p) => (
              <Pill key={p.name} tone={p.state === 'home' ? 'accent' : 'neutral'} dot>
                <span className="text-fg">{p.name}</span>
                <span className="text-fg-3">{p.state || '—'}</span>
              </Pill>
            ))}
          </div>
        </Card>
      )}
    </div>
  );
}
