/**
 * Links into the Logs page with its filters preset (#276), e.g. from an
 * alert rule's incident to the lines the rule matched.
 */

/** Time ranges the Logs page offers, in minutes (the API accepts up to 30 days). */
export const LOG_RANGE_MINUTES = [15, 60, 360, 1440, 10080, 43200] as const;

/** Filters of the Logs page as its URL carries them. */
export interface LogFilter {
  search?: string;
  app?: string;
  hostname?: string;
  /** Highest severity shown, '0'..'7'. */
  severity?: string;
}

export interface LogPageState extends LogFilter {
  minutes?: number;
}

/** The smallest range of the Logs page reaching back to `since`; the longest if none does. */
export function rangeCovering(since: Date, now: number = Date.now()): number {
  const minutes = Math.max(0, (now - since.getTime()) / 60_000);
  return LOG_RANGE_MINUTES.find((m) => m >= minutes) ?? LOG_RANGE_MINUTES[LOG_RANGE_MINUTES.length - 1];
}

/** `/syslog?...` showing `filter` from `since` (or a bit before) to now. */
export function logsHref(filter: LogFilter, since: Date | null, now: number = Date.now()): string {
  const params = new URLSearchParams();
  if (filter.search) params.set('search', filter.search);
  if (filter.hostname) params.set('hostname', filter.hostname);
  if (filter.app) params.set('app', filter.app);
  if (filter.severity) params.set('severity', filter.severity);
  if (since) params.set('minutes', String(rangeCovering(since, now)));
  const qs = params.toString();
  return qs ? `/syslog?${qs}` : '/syslog';
}

/** Read the Logs filters from a URL; unknown or malformed values are dropped. */
export function logPageStateFromParams(params: Pick<URLSearchParams, 'get'>): LogPageState {
  const out: LogPageState = {};
  const text = (key: string) => (params.get(key) ?? '').trim().slice(0, 500);
  if (text('search')) out.search = text('search');
  if (text('hostname')) out.hostname = text('hostname').slice(0, 255);
  if (text('app')) out.app = text('app').slice(0, 255);
  const sev = text('severity');
  if (/^[0-7]$/.test(sev)) out.severity = sev;
  const minutes = Number(text('minutes'));
  if ((LOG_RANGE_MINUTES as readonly number[]).includes(minutes)) out.minutes = minutes;
  return out;
}
