/** Form state and validation for adding and editing a host (pure, tested). */

import { hasHttpCheck } from '@/lib/httpOptions';

export const CHECK_TYPES: { value: string; label: string }[] = [
  { value: 'icmp', label: 'Ping (ICMP)' },
  { value: 'http', label: 'HTTP' },
  { value: 'https', label: 'HTTPS' },
  { value: 'tcp', label: 'TCP port' },
  { value: 'dns', label: 'DNS' },
];

export interface HostFormValues {
  name: string;
  hostname: string;
  check_type: string;
  port: string;
  latency_threshold_ms: string;
  enabled: boolean;
  /** '' = the core checks the host. */
  probe_id: string;
  /** '' = automatic: the probe's site, else the default (B-14). */
  site_id: string;
}

export const EMPTY_HOST_FORM: HostFormValues = {
  name: '',
  hostname: '',
  check_type: 'icmp',
  port: '',
  latency_threshold_ms: '',
  enabled: true,
  probe_id: '',
  site_id: '',
};

export type HostFormErrors = Partial<Record<keyof HostFormValues, string>>;

const HOSTNAME = /^[A-Za-z0-9._:\-[\]%]+$/;

function intInRange(raw: string, min: number, max: number): boolean {
  if (!/^\d+$/.test(raw.trim())) return false;
  const n = Number(raw);
  return n >= min && n <= max;
}

function isHttpUrl(raw: string): boolean {
  if (/\s/.test(raw)) return false;
  try {
    const u = new URL(raw);
    return (u.protocol === 'http:' || u.protocol === 'https:') && !!u.hostname;
  } catch {
    return false;
  }
}

/**
 * True if every check part is http or https. Only then may the address be a
 * URL: ping, TCP and DNS checks use the address as written and cannot
 * resolve a URL, so a mixed host (e.g. "icmp,https") needs the bare host.
 */
export function onlyHttpChecks(checkType: string | null | undefined): boolean {
  const parts = (checkType ?? '').split(',').map((t) => t.trim().toLowerCase()).filter(Boolean);
  return parts.length > 0 && parts.every((t) => t === 'http' || t === 'https');
}

/** Hint under the address field: hosts with only HTTP(S) checks also take a URL. */
export function hostnameHint(checkType: string): string {
  return onlyHttpChecks(checkType) ? 'Hostname, IP or URL (http:// or https://)' : 'FQDN or IP address, without protocol';
}

/**
 * Placeholder of the empty per-host latency threshold: the global value it
 * falls back to, or that there is none. `undefined` = not known (yet).
 */
export function latencyPlaceholder(globalMs: number | null | undefined): string {
  if (globalMs === undefined) return '';
  return globalMs ? `Global: ${globalMs} ms` : 'No threshold';
}

/**
 * Client-side checks; the backend validates again (SSRF rules, probes).
 * `mode` decides which fields exist: add has check type and port, edit has
 * threshold, enabled and probe.
 */
export function validateHostForm(v: HostFormValues, mode: 'add' | 'edit'): HostFormErrors {
  const e: HostFormErrors = {};
  const name = v.name.trim();
  const host = v.hostname.trim();
  if (!name) e.name = 'Enter a name.';
  else if (name.length > 120) e.name = 'Use at most 120 characters.';
  if (!host) e.hostname = 'Enter a hostname or IP address.';
  else if (host.length > 253) e.hostname = 'Use at most 253 characters.';
  else if (/^[a-z][a-z0-9+.-]*:\/\//i.test(host)) {
    // HTTP(S) checks take a full URL (the backend requests it as written);
    // every other check needs the bare host, also next to an HTTP check.
    if (hasHttpCheck(v.check_type) && !onlyHttpChecks(v.check_type)) {
      e.hostname = 'Ping, TCP and DNS checks need the bare host, without http://; set the path in the HTTP options.';
    } else if (!hasHttpCheck(v.check_type)) e.hostname = 'Enter the host only, without http:// or another protocol.';
    else if (!isHttpUrl(host)) e.hostname = 'Enter a URL starting with http:// or https://, without spaces.';
  } else if (!HOSTNAME.test(host)) e.hostname = 'Only letters, digits, dots, hyphens and colons; no spaces or slashes.';
  if (mode === 'add') {
    if (v.port.trim() && !intInRange(v.port, 1, 65535)) e.port = 'Port must be 1–65535.';
    if (v.check_type === 'tcp' && !v.port.trim()) e.port = 'A TCP check needs a port.';
  }
  if (v.latency_threshold_ms.trim() && !intInRange(v.latency_threshold_ms, 1, 60000)) {
    e.latency_threshold_ms = 'Threshold must be 1–60000 ms.';
  }
  return e;
}

export function hasErrors(e: HostFormErrors): boolean {
  return Object.values(e).some(Boolean);
}
