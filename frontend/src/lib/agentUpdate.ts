import type { AgentUpdateError } from '@/types';

/** "Self-update failing since 24 Dec 2026, 10:00: Hash verification failed" */
export function updateErrorText(u: AgentUpdateError, locale?: string): string {
  const since = u.failed_since ? new Date(u.failed_since) : null;
  const when = since && !Number.isNaN(since.getTime())
    ? ` since ${since.toLocaleString(locale, { dateStyle: 'medium', timeStyle: 'short' })}`
    : '';
  return `Self-update failing${when}: ${u.error}`;
}
