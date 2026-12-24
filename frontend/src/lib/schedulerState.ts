import type { HealthState } from '@/lib/status';

/** `scheduler` in GET /api/system/status (backend `scheduler.scheduler_state()`). */
export interface SchedulerState {
  mode: 'single' | 'leader-election' | 'unknown';
  state: 'running' | 'paused' | 'stopped' | 'leader' | 'standby' | 'waiting' | 'stalled' | 'unknown';
  jobs_running: boolean | null;
  redis_unanswered_seconds?: number;
  error?: string | null;
}

export interface Row {
  state: HealthState;
  detail: string;
  label: string;
}

/**
 * The "Background jobs" row on System status. A scheduler that runs no jobs
 * is never shown as fine: with leader election it waits for Redis, and while
 * it does no checks or alerts run on this instance.
 *
 * `jobCount` is null when the job list is not reported: it is the
 * installation operator's, so everyone else sees the state only.
 */
export function schedulerRow(s: SchedulerState | undefined, jobCount: number | null, pausedJobs: number): Row {
  const counts = `${jobCount} scheduled · ${pausedJobs} paused`;
  if (jobCount === null) {
    if (s?.state === 'running') return { state: 'ok', detail: 'Running', label: 'Running' };
    if (s?.state === 'leader') return { state: 'ok', detail: 'Leader: this instance runs the jobs', label: 'Running' };
  }
  if (!s) {
    return (jobCount ?? 0) > 0
      ? { state: 'ok', detail: counts, label: 'Scheduled' }
      : { state: 'unknown', detail: 'Scheduler reported no jobs', label: 'No data' };
  }
  switch (s.state) {
    case 'stalled':
      return {
        state: 'down',
        // The error text is in the backend log and in `error` of
        // /api/system/status (operators only, not in /readyz); here it would push the row's
        // name out.
        detail: `No jobs run: no answer from Redis for ${s.redis_unanswered_seconds ?? '?'} s`,
        label: 'Stalled',
      };
    case 'waiting':
      return { state: 'warning', detail: 'Waiting for Redis to hand out the scheduler lease', label: 'Waiting' };
    case 'standby':
      return { state: 'ok', detail: 'Standby: another instance runs the jobs', label: 'Standby' };
    case 'leader':
      return { state: 'ok', detail: `Leader · ${counts}`, label: 'Running' };
    case 'running':
      return (jobCount ?? 0) > 0
        ? { state: 'ok', detail: counts, label: 'Scheduled' }
        : { state: 'unknown', detail: 'Scheduler reported no jobs', label: 'No data' };
    case 'paused':
    case 'stopped':
      return { state: 'down', detail: `The scheduler is ${s.state}; no jobs run`, label: s.state === 'paused' ? 'Paused' : 'Stopped' };
    default:
      return { state: 'unknown', detail: s.error ?? 'State not reported', label: 'Unknown' };
  }
}
