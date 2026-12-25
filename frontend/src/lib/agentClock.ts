import type { AgentClock } from '@/types';

/** "3 h 2 min", "12 min", "2 d 4 h": a clock offset in words, unsigned. */
export function offsetText(seconds: number): string {
  const total = Math.round(Math.abs(seconds) / 60);
  const days = Math.floor(total / 1440);
  const hours = Math.floor((total % 1440) / 60);
  const minutes = total % 60;
  if (days > 0) return hours > 0 ? `${days} d ${hours} h` : `${days} d`;
  if (hours > 0) return minutes > 0 ? `${hours} h ${minutes} min` : `${hours} h`;
  return `${Math.max(minutes, 1)} min`;
}

/** "Clock is 3 h behind the server" */
export function clockText(c: AgentClock): string {
  return `Clock is ${offsetText(c.offset_seconds)} ${c.offset_seconds < 0 ? 'behind' : 'ahead of'} the server`;
}
