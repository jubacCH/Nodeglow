'use client';

import { DatabaseZap } from 'lucide-react';
import { useSummary } from '@/hooks/queries/useDashboard';

/**
 * One line under the top bar while ClickHouse cannot be read
 * (`metrics_unavailable` in GET /api/v2/summary). The pages keep working on
 * the Postgres data; host states read "unknown" and live values are empty,
 * and this says why instead of leaving every host looking unobserved.
 */
export function MetricsStoreBanner() {
  const { data } = useSummary();
  if (!data?.metrics_unavailable) return null;
  return (
    <div
      role="status"
      data-testid="metrics-store-banner"
      className="flex items-center gap-2 border-b border-warning/30 bg-warning-soft px-gutter py-1.5 text-meta text-warning max-[759px]:px-4"
    >
      <DatabaseZap size={14} aria-hidden="true" className="shrink-0" />
      <span className="min-w-0 flex-1">
        ClickHouse is unreachable: live values are missing, host states show as unknown until it answers again.
      </span>
    </div>
  );
}
