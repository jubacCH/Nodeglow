/**
 * Read-model helpers for the concept F overview (docs/design/directions/concept-f.md).
 * Pure functions over the /api/v2/dashboard payload, so they are unit-tested
 * without rendering. Rule of the page: every problem appears in exactly one
 * place, and lists are capped so the page stays the same size at 50 or 500 hosts.
 */
import type {
  DashboardIncident, DashboardV2, HealthSection, HostGroup, HostStateName, SiteGroup, StateCounts,
  SyslogSection, TopoChild, TopologySection,
} from '@/types/dashboard';
import { formatAgo, formatDuration, ageSeconds, upcomingView } from './dashboard';

// ── Head sentence ────────────────────────────────────────────────────────

export interface HeroCounts {
  /** Hosts that count (disabled ones are left out, they have no light). */
  total: number;
  healthy: number;
  /** down + warning + degraded */
  issues: number;
  noData: number;
  maintenance: number;
}

export function heroCounts(health: Pick<HealthSection, 'counts'>): HeroCounts {
  const c = health.counts;
  const n = (k: HostStateName) => c?.[k] ?? 0;
  const issues = n('down') + n('warning') + n('degraded');
  return {
    total: n('up') + issues + n('unknown') + n('maintenance'),
    healthy: n('up'),
    issues,
    noData: n('unknown'),
    maintenance: n('maintenance'),
  };
}

// ── Incident → cause path ────────────────────────────────────────────────

export interface PathNode {
  id: number;
  name: string;
  state: HostStateName | null;
}

export interface IncidentCause {
  /** From the topology root down to (and including) the parent the hosts share. */
  chain: PathNode[];
  /** How many of the incident's hosts sit directly below the last node of the chain. */
  shared: number;
  /** States of those hosts, from the topology children of the cause. */
  byState: Partial<StateCounts>;
}

/**
 * The parent most of an incident's hosts share in the topology, with its
 * ancestors. Only from structural links (topology parent ids), so the page may
 * label it "Confirmed". Returns null when the incident has no recorded hosts,
 * or when no parent holds at least two of them or half of them.
 */
export function incidentCause(
  inc: Pick<DashboardIncident, 'host_ids'>,
  topo: Pick<TopologySection, 'parents' | 'roots'> | null | undefined,
): IncidentCause | null {
  const ids = inc.host_ids;
  if (!ids?.length || !topo) return null;
  const want = new Set(ids);
  let best: { parent: TopologySection['parents'][number]; kids: TopoChild[] } | null = null;
  for (const p of topo.parents) {
    const kids = (p.children ?? []).filter((k) => want.has(k.id));
    if (kids.length > (best?.kids.length ?? 0)) best = { parent: p, kids };
  }
  if (!best || (best.kids.length < 2 && best.kids.length < ids.length / 2)) return null;

  const byId = new Map<number, PathNode & { parent_id: number | null }>();
  for (const p of topo.parents) byId.set(p.id, { id: p.id, name: p.name, state: p.state, parent_id: p.parent_id });
  for (const r of topo.roots) if (!byId.has(r.id)) byId.set(r.id, { id: r.id, name: r.name, state: r.state, parent_id: null });

  const chain: PathNode[] = [];
  const seen = new Set<number>();
  let cur: (PathNode & { parent_id: number | null }) | undefined = byId.get(best.parent.id);
  while (cur && !seen.has(cur.id) && chain.length < 6) {
    seen.add(cur.id);
    chain.unshift({ id: cur.id, name: cur.name, state: cur.state });
    cur = cur.parent_id === null ? undefined : byId.get(cur.parent_id);
  }
  const byState: Partial<StateCounts> = {};
  for (const k of best.kids) {
    const s = (k.state ?? 'unknown') as HostStateName;
    byState[s] = (byState[s] ?? 0) + 1;
  }
  return { chain, shared: best.kids.length, byState };
}

// ── Needs a look ─────────────────────────────────────────────────────────

const CHANNEL_LABELS: Record<string, string> = {
  telegram: 'Telegram', discord: 'Discord', webhook: 'Webhook', email: 'Email',
  teams: 'Microsoft Teams', slack: 'Slack', ntfy: 'ntfy', pagerduty: 'PagerDuty',
  opsgenie: 'Opsgenie', jsm: 'Jira Service Management',
};

/** Display name of a notification channel id ("jsm" → "Jira Service Management"). */
export function channelLabel(id: string): string {
  return CHANNEL_LABELS[id] ?? id;
}

export type NeedTone = 'down' | 'warning' | 'unknown' | 'info';
export type NeedIcon = 'probe' | 'host' | 'integration' | 'disk' | 'certificate' | 'discovery' | 'notification';

export interface NeedItem {
  key: string;
  tone: NeedTone;
  icon: NeedIcon;
  title: string;
  detail: string;
  href: string;
  action: string;
}

/** Host ids of all open incidents; null when at least one incident did not record its hosts. */
function incidentHostIds(items: DashboardIncident[]): Set<number> | null {
  const out = new Set<number>();
  for (const i of items) {
    if (i.host_ids === null) return null;
    for (const id of i.host_ids) out.add(id);
  }
  return out;
}

/**
 * Everything that wants attention and is not an open incident: silent
 * probes (folded per probe), failing integrations, hosts with issues that no
 * open incident covers, agent volumes over a disk limit, capacity and certificate
 * forecasts (aggregated when there are several), new hosts from discovery.
 * Worst first.
 */
export function needItems(
  d: Pick<DashboardV2, 'groups' | 'health' | 'incidents' | 'upcoming'> | undefined,
  navCounts: Record<string, number> | undefined,
  now: number,
): NeedItem[] {
  if (!d) return [];
  const out: NeedItem[] = [];

  for (const g of d.groups ?? []) {
    if (g.kind !== 'probe' || g.fresh !== false || g.host_count === 0) continue;
    const age = ageSeconds(g.last_report, now);
    out.push({
      key: `probe-${g.id}`,
      tone: 'unknown',
      icon: 'probe',
      title: `${g.name} silent${age !== null ? ` for ${formatDuration(age)}` : ''}`,
      detail: `${g.host_count} host${g.host_count === 1 ? '' : 's'} without data · unknown, not up`,
      href: g.id !== null ? `/agents/${g.id}` : '/agents',
      action: 'Check',
    });
  }

  const issues = (d.health?.counts?.down ?? 0) + (d.health?.counts?.warning ?? 0) + (d.health?.counts?.degraded ?? 0);
  const inIncidents = incidentHostIds(d.incidents?.items ?? []);
  if (issues > 0 && inIncidents !== null) {
    const outside = Math.max(0, issues - inIncidents.size);
    if (outside > 0) {
      const reasons = [...(d.health?.reasons?.down ?? []), ...(d.health?.reasons?.warning ?? []), ...(d.health?.reasons?.degraded ?? [])]
        .slice(0, 2).map((r) => r.text).join(' · ');
      out.push({
        key: 'hosts-outside',
        tone: (d.health?.counts?.down ?? 0) > 0 ? 'down' : 'warning',
        icon: 'host',
        // With no open incident at all, "not in an incident" only adds noise.
        title: `${outside} host${outside === 1 ? '' : 's'} with issues${(d.incidents?.items ?? []).length > 0 ? ', not in an incident' : ''}`,
        // Why no incident covers them (grace period, no matching rule) is not known here.
        detail: reasons || 'No incident covers them yet',
        // The hosts page filters one state at a time: open it on the worst one.
        href: `/hosts?state=${(d.health?.counts?.down ?? 0) > 0 ? 'down' : (d.health?.counts?.warning ?? 0) > 0 ? 'warning' : 'degraded'}`,
        action: 'Show',
      });
    }
  }

  const muted = d.health?.muted_channels ?? [];
  if (muted.length > 0) {
    out.push({
      key: 'notify-off',
      tone: 'warning',
      icon: 'notification',
      title: 'Alerts are not sent: Send notifications is off',
      detail: `${muted.map(channelLabel).join(', ')} ${muted.length === 1 ? 'is set up but gets' : 'are set up but get'} no alerts`,
      href: '/settings?tab=notifications',
      action: 'Turn on',
    });
  }

  // Only once something is monitored: before that the welcome card leads.
  const t = d.health?.totals;
  const monitored = (t?.hosts ?? 0) + (t?.integrations ?? 0) + (t?.agents ?? 0) > 0;
  if (d.health?.no_channel && monitored) {
    out.push({
      key: 'no-channel',
      tone: 'warning',
      icon: 'notification',
      title: 'Alerts go nowhere: no notification channel is set up',
      detail: 'Incidents open, but nobody is told',
      href: '/settings?tab=notifications',
      action: 'Set up',
    });
  }

  for (const f of d.health?.failing_integrations ?? []) {
    out.push({
      key: `integration-${f.id}`,
      tone: 'warning',
      icon: 'integration',
      title: `${f.name} is failing`,
      detail: f.error ?? `${f.type} integration`,
      href: `/integration/${encodeURIComponent(f.type)}/${f.id}`,
      action: 'Open',
    });
  }

  // Agent volumes over a disk limit; critical ones get an incident once
  // they stay there, which then takes them off this list.
  const full = d.health?.full_disks ?? [];
  const pctText = (pct: number | null) => (pct === null ? '' : ` ${pct.toFixed(1)} %`);
  if (full.length === 1) {
    const f = full[0];
    out.push({
      key: 'full-disk',
      tone: f.level === 'critical' ? 'down' : 'warning',
      icon: 'disk',
      title: `${f.agent_name} · ${f.mount}${pctText(f.pct)} full`,
      detail: f.level === 'critical' ? 'Above the critical disk limit' : 'Above the disk warning limit',
      href: `/agents/${f.agent_id}`,
      action: 'Open',
    });
  } else if (full.length > 1) {
    // Fullest first (backend order): open its agent, the detail names it.
    const critical = full.some((f) => f.level === 'critical');
    out.push({
      key: 'full-disk',
      tone: critical ? 'down' : 'warning',
      icon: 'disk',
      title: `${full.length} agent volumes nearly full`,
      detail: full.slice(0, 2).map((f) => `${f.agent_name} ${f.mount}${pctText(f.pct)}`).join(' · '),
      href: `/agents/${full[0].agent_id}`,
      action: 'Review',
    });
  }

  const items = d.upcoming?.items ?? [];
  const disks = items.filter((i) => i.kind === 'disk');
  if (disks.length === 1) {
    const v = upcomingView(disks[0], now);
    out.push({ key: 'disk', tone: 'warning', icon: 'disk', title: `${v.title} full in ${v.when}`, detail: v.subtitle, href: v.href ?? '/hosts', action: 'Open' });
  } else if (disks.length > 1) {
    const first = [...disks].sort((a, b) => a.days - b.days)[0];
    // No page lists every forecast: open the object of the earliest one,
    // which the detail line names.
    out.push({
      key: 'disk', tone: 'warning', icon: 'disk',
      title: `${disks.length} volumes full within ${Math.max(...disks.map((x) => Math.ceil(x.days)))} days`,
      detail: `Earliest: ${first.title} in ~${Math.max(0, Math.round(first.days))} days`,
      href: upcomingView(first, now).href ?? '/hosts', action: 'Review',
    });
  }
  const certs = items.filter((i) => i.kind === 'certificate');
  if (certs.length === 1) {
    const v = upcomingView(certs[0], now);
    out.push({ key: 'cert', tone: 'warning', icon: 'certificate', title: `Certificate expires in ${v.when}`, detail: v.subtitle || v.title, href: v.href ?? '/ssl', action: 'Details' });
  } else if (certs.length > 1) {
    const first = [...certs].sort((a, b) => a.days - b.days)[0];
    out.push({
      key: 'cert', tone: 'warning', icon: 'certificate',
      title: `${certs.length} certificates expire within 30 days`,
      detail: `Earliest: ${first.object.name ?? first.title} in ${first.days} day${first.days === 1 ? '' : 's'}`,
      href: '/ssl', action: 'Details',
    });
  }

  const found = navCounts?.discovery ?? 0;
  if (found > 0) {
    out.push({ key: 'discovery', tone: 'info', icon: 'discovery', title: `${found} new host${found === 1 ? '' : 's'} found`, detail: 'Discovery · awaiting review', href: '/tasks', action: 'Review' });
  }

  const rank: Record<NeedTone, number> = { down: 0, unknown: 1, warning: 2, info: 3 };
  return out.map((x, i) => ({ x, i })).sort((a, b) => rank[a.x.tone] - rank[b.x.tone] || a.i - b.i).map(({ x }) => x);
}

// ── Hosts by group ───────────────────────────────────────────────────────

/** Groups worst first: silent probes, then down, warning and degraded counts. Empty unused probes are left out. */
export function rankGroups(groups: HostGroup[]): HostGroup[] {
  const score = (g: HostGroup) => (g.fresh === false && g.host_count > 0 ? 1_000_000 : 0)
    + (g.by_state.down ?? 0) * 10_000 + (g.by_state.warning ?? 0) * 100 + (g.by_state.degraded ?? 0);
  return groups
    .filter((g) => g.kind === 'direct' || g.host_count > 0 || g.fresh === false)
    .map((g, i) => ({ g, i }))
    .sort((a, b) => score(b.g) - score(a.g) || a.i - b.i)
    .map(({ g }) => g);
}

/** A site row in the checker vocabulary: silent when all its hosts sit behind silent probes. */
export function siteAsGroup(s: SiteGroup): Pick<HostGroup, 'by_state' | 'host_count' | 'fresh'> {
  const silentProbes = s.probes.filter((p) => !p.fresh);
  const silent = silentProbes.length > 0 && s.host_count > 0 && (s.by_state.unknown ?? 0) === s.host_count;
  return { by_state: s.by_state, host_count: s.host_count, fresh: silent ? false : null };
}

/** Sites worst first (silent, then down, warning, degraded); empty sites are left out. */
export function rankSites(sites: SiteGroup[]): SiteGroup[] {
  const score = (s: SiteGroup) => (siteAsGroup(s).fresh === false ? 1_000_000 : 0)
    + (s.by_state.down ?? 0) * 10_000 + (s.by_state.warning ?? 0) * 100 + (s.by_state.degraded ?? 0);
  return sites
    .filter((s) => s.host_count > 0 || s.probes.length > 0)
    .map((s, i) => ({ s, i }))
    .sort((a, b) => score(b.s) - score(a.s) || a.i - b.i)
    .map(({ s }) => s);
}

/** "via probe-bern-01", "2 probes", "default site" for the second line of a site row. */
export function siteCheckers(s: SiteGroup): string {
  const silent = s.probes.filter((p) => !p.fresh).length;
  if (s.probes.length === 0) return s.is_default ? 'default site' : 'no probe';
  const base = s.probes.length === 1 ? `via ${s.probes[0].name}` : `${s.probes.length} probes`;
  return silent && s.probes.length > 1 ? `${base}, ${silent} silent` : base;
}

/** "26 healthy · 10 issues · 1 maint." for a group row. */
export function groupSummary(g: Pick<HostGroup, 'by_state' | 'host_count' | 'fresh'>): string {
  const s = g.by_state;
  if (g.fresh === false && g.host_count > 0) return 'no data · probe silent';
  const issues = (s.down ?? 0) + (s.warning ?? 0) + (s.degraded ?? 0);
  const parts = [`${s.up ?? 0} healthy`];
  if (issues) parts.push(`${issues} issue${issues === 1 ? '' : 's'}`);
  if (s.unknown) parts.push(`${s.unknown} no data`);
  if (s.maintenance) parts.push(`${s.maintenance} maint.`);
  return parts.join(' · ');
}

// ── Sparklines ───────────────────────────────────────────────────────────

/** Syslog messages per minute, averaged per hour (oldest first). */
export function hourlySyslog(s: Pick<SyslogSection, 'buckets' | 'bucket_minutes'>): number[] {
  const m = s.bucket_minutes || 15;
  const per = Math.max(1, Math.round(60 / m));
  const out: number[] = [];
  for (let i = 0; i < s.buckets.length; i += per) {
    const chunk = s.buckets.slice(i, i + per);
    const count = chunk.reduce((a, b) => a + b.count, 0);
    out.push(Math.round((count / (chunk.length * m)) * 10) / 10);
  }
  return out;
}

/** "since 14:07 · 25 min" style age line for an incident. */
export function incidentAge(inc: Pick<DashboardIncident, 'age_seconds' | 'opened_at'>, now: number): string {
  return inc.opened_at ? formatAgo(inc.opened_at, now) : formatDuration(inc.age_seconds);
}
