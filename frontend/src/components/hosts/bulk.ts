/** Bulk host actions against PATCH /api/v1/hosts/bulk (pure helpers, tested). */

export interface BulkUpdates {
  maintenance?: boolean;
  maintenance_hours?: number;
  enabled?: boolean;
  probe_id?: number | null;
  site_id?: number | null;
  check_type?: string;
  latency_threshold_ms?: number | null;
}

export interface BulkResponse {
  ok?: boolean;
  updated: number;
  ids: number[];
  missing: number[];
  ignored_fields: string[];
}

export type BulkAction =
  /** hours: how long it lasts; without it, until somebody ends it. */
  | { kind: 'maintenance'; on: boolean; hours?: number }
  | { kind: 'enabled'; on: boolean }
  | { kind: 'probe'; probeId: number | null; probeName?: string }
  /** siteId null = automatic (the probe's site, else the default). */
  | { kind: 'site'; siteId: number | null; siteName?: string }
  | { kind: 'edit'; updates: BulkUpdates }
  | { kind: 'delete' };

export function bulkUpdatesFor(action: Exclude<BulkAction, { kind: 'delete' }>): BulkUpdates {
  switch (action.kind) {
    case 'maintenance':
      return action.on && action.hours
        ? { maintenance: true, maintenance_hours: action.hours }
        : { maintenance: action.on };
    case 'enabled': return { enabled: action.on };
    case 'probe': return { probe_id: action.probeId };
    case 'site': return { site_id: action.siteId };
    case 'edit': return action.updates;
  }
}

const plural = (n: number, word = 'host') => `${n} ${word}${n === 1 ? '' : 's'}`;

function verb(action: BulkAction): string {
  switch (action.kind) {
    case 'maintenance': return action.on ? 'Maintenance started for' : 'Maintenance ended for';
    case 'enabled': return action.on ? 'Monitoring enabled for' : 'Monitoring disabled for';
    case 'probe': return action.probeId == null ? 'Core now checks' : `${action.probeName ?? 'Probe'} now checks`;
    case 'site': return action.siteId == null ? 'Site set to automatic for' : `Moved to ${action.siteName ?? 'the site'}:`;
    case 'edit': return 'Updated';
    case 'delete': return 'Deleted';
  }
}

export interface BulkReport {
  tone: 'success' | 'warning' | 'error';
  message: string;
  /** Details worth keeping on screen after the toast is gone. */
  details: string[];
}

/** Human summary of a bulk result, naming hosts that vanished and fields the server ignored. */
export function describeBulkResult(action: BulkAction, res: BulkResponse, names?: Map<number, string>): BulkReport {
  const details: string[] = [];
  if (res.missing.length > 0) {
    const shown = res.missing.slice(0, 5).map((id) => names?.get(id) ?? `#${id}`).join(', ');
    const more = res.missing.length > 5 ? ` and ${res.missing.length - 5} more` : '';
    details.push(`${plural(res.missing.length)} no longer exist${res.missing.length === 1 ? 's' : ''} and ${res.missing.length === 1 ? 'was' : 'were'} skipped: ${shown}${more}.`);
  }
  if (res.ignored_fields.length > 0) {
    details.push(`The server ignored ${res.ignored_fields.length === 1 ? 'the field' : 'the fields'} ${res.ignored_fields.join(', ')}.`);
  }
  if (res.updated === 0) {
    return { tone: 'error', message: 'No host was changed.', details };
  }
  return {
    tone: details.length > 0 ? 'warning' : 'success',
    message: `${verb(action)} ${plural(res.updated)}.`,
    details,
  };
}

const SYNCED_SOURCES: Record<string, string> = {
  proxmox: 'Proxmox', unifi: 'UniFi', netbox: 'NetBox', phpipam: 'phpIPAM',
};

export interface DeleteConfirmText {
  title: string;
  description: string;
}

/** Confirm text for deleting one host from its own page: names it and what stays behind. */
export function hostDeleteConfirm(host: { name: string; source?: string | null; agent?: unknown }): DeleteConfirmText {
  const parts = ['Monitoring stops and the host is removed from Nodeglow. This cannot be undone.'];
  const synced = host.source ? SYNCED_SOURCES[host.source] : undefined;
  if (synced) parts.push(`${synced} may add it again on its next sync unless it is removed there too.`);
  if (host.source === 'scanner') {
    parts.push('The subnet scanner may add it again on its next scan unless Auto-add is off for that scan schedule.');
  }
  if (host.agent) parts.push('The agent on it keeps running; uninstall it from the agent page.');
  return { title: `Delete host “${host.name}”?`, description: parts.join(' ') };
}

/** Confirm text for the bulk delete: names up to five hosts, singular for one. */
export function bulkDeleteConfirm(ids: number[], names?: Map<number, string>): DeleteConfirmText {
  const n = ids.length;
  const label = (id: number) => `“${names?.get(id) ?? `#${id}`}”`;
  if (n === 1) {
    return {
      title: `Delete host ${label(ids[0])}?`,
      description: 'Monitoring stops and the host is removed from Nodeglow. This cannot be undone.',
    };
  }
  const listed = n <= 5 ? ` ${ids.slice(0, -1).map(label).join(', ')} and ${label(ids[n - 1])}` : '';
  return {
    title: `Delete ${plural(n)}?`,
    description: `Monitoring stops and the hosts${listed} are removed from Nodeglow. This cannot be undone.`,
  };
}
