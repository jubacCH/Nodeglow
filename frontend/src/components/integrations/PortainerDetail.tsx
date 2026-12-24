'use client';

import { Card } from '@/components/ui/Card';
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table';
import { StatGrid, StatTile, StateLabel, TableCard, isNum } from './parts';

interface PortainerContainer {
  name: string;
  image: string;
  status: string;
  state: string;
  unhealthy?: boolean;
  stack?: string;
  ports?: string;
}

interface PortainerEnvironment {
  id: number;
  name: string;
  type?: string;
  url?: string;
  status?: string;
  healthy?: boolean;
  error?: string | null;
  containers_total?: number | null;
  containers_running?: number | null;
  containers?: PortainerContainer[];
}

interface PortainerStack {
  id?: number;
  name: string;
  type: string;
  status: string;
  environment?: string;
}

interface PortainerData {
  environments?: PortainerEnvironment[];
  totals?: Partial<Record<'environments' | 'unreachable' | 'containers' | 'running' | 'stopped' | 'unhealthy' | 'restarting', number>>;
  /** null: Portainer did not let Nodeglow read them. */
  stacks?: PortainerStack[] | null;
}

/** Container state. Stopped/exited/paused are usually intentional → dimmed, not red. */
function ContainerState({ c }: { c: PortainerContainer }) {
  if (c.state === 'running' && c.unhealthy) return <StateLabel status="warning">unhealthy</StateLabel>;
  switch (c.state) {
    case 'running': return <StateLabel status="ok">running</StateLabel>;
    case 'exited':
    case 'paused':
    case 'created': return <StateLabel status="disabled">{c.state}</StateLabel>;
    case 'restarting': return <StateLabel status="warning">restarting</StateLabel>;
    case 'dead': return <StateLabel status="down">dead</StateLabel>;
    default: return <StateLabel status="unknown">{c.state || 'No data'}</StateLabel>;
  }
}

function EnvironmentCard({ env }: { env: PortainerEnvironment }) {
  const containers = env.containers ?? [];
  const title = (
    <span className="inline-flex items-center gap-3">
      <StateLabel status={env.healthy === false ? 'down' : env.healthy ? 'ok' : 'unknown'}>{env.name}</StateLabel>
      {env.type && <span className="text-meta font-normal text-fg-3">{env.type}</span>}
    </span>
  );
  const meta = isNum(env.containers_total) ? `${env.containers_running ?? 0} of ${env.containers_total} running` : undefined;

  if (env.healthy === false || !isNum(env.containers_total)) {
    let text: string;
    if (env.error) text = `Portainer cannot reach this environment: ${env.error}`;
    else if (env.healthy === false) text = `Portainer reports this environment ${env.status ?? 'down'}.`;
    else text = 'Containers are read from Docker environments only.';
    return (
      <Card padding="sm">
        <div className="mb-1 font-medium">{title}</div>
        <p className={env.healthy === false ? 'text-sm text-down' : 'text-sm text-fg-3'}>{text}</p>
      </Card>
    );
  }

  return (
    <TableCard title={title} meta={meta}>
      {containers.length === 0 ? (
        <p className="px-4 pb-4 text-sm text-fg-3">No containers in this environment.</p>
      ) : (
        <Table>
          <THead>
            <Tr>
              <Th>State</Th>
              <Th>Name</Th>
              <Th>Image</Th>
              <Th>Status</Th>
              <Th>Stack</Th>
              <Th>Ports</Th>
            </Tr>
          </THead>
          <TBody>
            {containers.map((c, i) => (
              <Tr key={`${c.name}-${i}`}>
                <Td className="whitespace-nowrap"><ContainerState c={c} /></Td>
                <Td className="max-w-[220px] truncate font-medium">{c.name}</Td>
                <Td muted className="max-w-[200px] truncate font-mono text-meta">{c.image}</Td>
                <Td muted className="whitespace-nowrap text-meta">{c.status || '—'}</Td>
                <Td muted className="max-w-[160px] truncate">{c.stack || '—'}</Td>
                <Td muted className="max-w-[240px] truncate font-mono text-meta">{c.ports || '—'}</Td>
              </Tr>
            ))}
          </TBody>
        </Table>
      )}
    </TableCard>
  );
}

export function PortainerDetail({ data }: { data: PortainerData }) {
  const environments = data.environments ?? [];
  const t = data.totals ?? {};
  const num = (v: unknown) => (isNum(v) ? v : null);
  const problems = isNum(t.unhealthy) && isNum(t.restarting) ? t.unhealthy + t.restarting : null;
  const stacks = data.stacks;

  return (
    <div className="space-y-6">
      <StatGrid cols={6}>
        <StatTile label="Environments" value={num(t.environments)} />
        <StatTile
          label="Unreachable"
          value={num(t.unreachable)}
          state={isNum(t.unreachable) && t.unreachable > 0 ? 'down' : undefined}
        />
        <StatTile label="Containers" value={num(t.containers)} />
        <StatTile label="Running" value={num(t.running)} />
        <StatTile label="Not running" value={num(t.stopped)} />
        <StatTile
          label="Unhealthy or restarting"
          value={problems}
          state={problems !== null && problems > 0 ? 'warning' : undefined}
        />
      </StatGrid>

      {environments.map((env) => <EnvironmentCard key={env.id} env={env} />)}

      {stacks && stacks.length > 0 && (
        <TableCard title="Stacks" meta={`${stacks.length}`}>
          <Table>
            <THead>
              <Tr>
                <Th>Name</Th>
                <Th>Environment</Th>
                <Th>Type</Th>
                <Th>Status</Th>
              </Tr>
            </THead>
            <TBody>
              {stacks.map((s, i) => (
                <Tr key={`${s.id ?? s.name}-${i}`}>
                  <Td className="font-medium">{s.name}</Td>
                  <Td muted>{s.environment || '—'}</Td>
                  <Td muted>{s.type}</Td>
                  <Td>
                    <StateLabel status={s.status === 'active' ? 'ok' : s.status === 'inactive' ? 'disabled' : 'unknown'}>
                      {s.status || '—'}
                    </StateLabel>
                  </Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </TableCard>
      )}
    </div>
  );
}
