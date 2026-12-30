import type { EChartsOption } from 'echarts';
import type { ChartTokens } from '@/lib/chart-theme';

/** Latency history helpers (pure, tested). */

export interface HistoryPoint { timestamp: string; success: boolean; latency_ms: number | null }

export interface Point { t: number; ms: number | null; ok: boolean }

/**
 * Sorted points with explicit gaps: where two checks are further apart than
 * 3× the usual interval, a null is inserted so the line breaks instead of
 * bridging a period without data.
 */
export function withGaps(results: HistoryPoint[]): Point[] {
  const pts = results
    .map((r) => ({ t: Date.parse(r.timestamp), ms: r.latency_ms, ok: r.success }))
    .filter((p) => Number.isFinite(p.t))
    .sort((a, b) => a.t - b.t);
  if (pts.length < 3) return pts;
  const deltas = pts.slice(1).map((p, i) => p.t - pts[i].t).sort((a, b) => a - b);
  const median = deltas[Math.floor(deltas.length / 2)] || 60_000;
  const limit = Math.max(median * 3, 180_000);
  const out: Point[] = [pts[0]];
  for (let i = 1; i < pts.length; i++) {
    if (pts[i].t - pts[i - 1].t > limit) out.push({ t: pts[i - 1].t + 1, ms: null, ok: true });
    out.push(pts[i]);
  }
  return out;
}

/**
 * ECharts option for the host latency chart (axis runs up to `now`).
 * `narrow` (phone width) asks for fewer time ticks so they stay evenly spaced.
 */
export function latencyChartOption(points: Point[], t: ChartTokens, now: number, narrow = false): EChartsOption {
  return {
    grid: { left: 8, right: 12, top: 28, bottom: 8, containLabel: true },
    tooltip: {
      trigger: 'axis',
      formatter(params: unknown) {
        const list = params as Array<{ seriesName: string; value: [number, number | null] }>;
        const first = list[0];
        if (!first) return '';
        const time = new Date(first.value[0]).toLocaleString();
        const lat = list.find((p) => p.seriesName === 'Latency')?.value[1];
        const fail = list.some((p) => p.seriesName === 'Failed check');
        return `${time}<br/>${fail ? 'Check failed' : lat == null ? 'No data' : `Latency ${lat.toFixed(1)} ms`}`;
      },
    },
    // Axis runs to now, so a period without data at the end stays visible.
    // Ticks are at least a minute apart (seconds say nothing on a latency
    // history), and labels that would run into each other on a narrow
    // screen are dropped instead of drawn on top of one another.
    xAxis: {
      type: 'time', max: now, minInterval: 60_000, splitNumber: narrow ? 3 : 5,
      axisLabel: { hideOverlap: true },
    },
    yAxis: { type: 'value', name: 'ms', nameTextStyle: { color: t.text3 }, min: 0 },
    series: [
      {
        name: 'Latency',
        type: 'line',
        showSymbol: false,
        connectNulls: false,
        color: t.accent,
        lineStyle: { width: 1.5, color: t.accent },
        areaStyle: { color: t.accentFill, opacity: 1 },
        data: points.map((p) => [p.t, p.ok ? p.ms : null]),
      },
      {
        name: 'Failed check',
        type: 'line',
        showSymbol: true,
        symbol: 'circle',
        symbolSize: 7,
        color: t.status.down,
        itemStyle: { color: t.status.down },
        lineStyle: { width: 0, opacity: 0 },
        connectNulls: false,
        data: points.filter((p) => !p.ok).map((p) => [p.t, 0]),
        z: 10,
      },
    ],
  };
}
