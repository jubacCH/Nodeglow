/** Wording of the "Discovered ports" card (#260): an empty list only means
 * "no open ports" once a scan has actually run. */

export interface PortScanState {
  /** End of the last scan, ISO UTC; null until the first one. */
  scanned_at: string | null;
  /** Next scheduled scan, ISO UTC; null when the host is skipped or no
   * scheduler runs on this node. */
  next_scan_at: string | null;
}

/** "in 3h 20m", "in 12m", "within a minute". */
export function timeUntil(iso: string, now: number = Date.now()): string {
  const m = Math.floor((new Date(iso).getTime() - now) / 60_000);
  if (m < 1) return 'within a minute';
  if (m < 60) return `in ${m}m`;
  const h = Math.floor(m / 60);
  return m % 60 ? `in ${h}h ${m % 60}m` : `in ${h}h`;
}

function nextScan(state: PortScanState, now: number): string {
  if (state.next_scan_at) return `The next automatic scan runs ${timeUntil(state.next_scan_at, now)}.`;
  return 'Automatic scans run every 6 hours for enabled hosts outside maintenance.';
}

export function portScanEmpty(state: PortScanState, now: number = Date.now()): { title: string; description: string } {
  if (!state.scanned_at) {
    return { title: 'Not scanned yet', description: `${nextScan(state, now)} Use “Scan now” to look for open ports right away.` };
  }
  return { title: 'No open ports found', description: `None of the common ports answered in the last scan. ${nextScan(state, now)}` };
}
