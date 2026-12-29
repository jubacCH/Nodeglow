import { describe, expect, it } from 'vitest';
import * as echarts from 'echarts/core';
import { LineChart } from 'echarts/charts';
import { GridComponent, TooltipComponent } from 'echarts/components';
import { SVGRenderer } from 'echarts/renderers';
import { buildEChartsTheme, type ChartTokens } from '@/lib/chart-theme';
import { latencyChartOption, withGaps } from './latency';

echarts.use([LineChart, GridComponent, TooltipComponent, SVGRenderer]);

const tokens = {
  theme: 'light', text: '#000', text2: '#333', text3: '#666', surface: '#fff', border: '#ccc', line: '#ccc',
  grid: '#eee', accent: '#36c', accentFill: '#cdf', tipBg: '#000', tipText: '#fff', fontFamily: 'sans-serif',
  monoFamily: 'monospace', series: ['#36c'],
  status: { ok: '#0a0', degraded: '#aa0', warning: '#a60', down: '#c00', maint: '#66c', unknown: '#888' },
} as ChartTokens;

const NOW = Date.UTC(2026, 11, 30, 17, 34, 0);

function history(spanMs: number, stepMs: number) {
  const out = [];
  for (let t = NOW - spanMs; t <= NOW; t += stepMs) {
    out.push({ timestamp: new Date(t).toISOString(), success: true, latency_ms: 10 + (t % 7) });
  }
  return out;
}

type Rect = { x: number; y: number; width: number; height: number; text: string };

/** Lays the chart out at the given width and returns the visible x-axis labels. */
function xAxisLabels(width: number, spanMs: number, stepMs: number): Rect[] {
  const chart = echarts.init(null, buildEChartsTheme(tokens), { renderer: 'svg', ssr: true, width, height: 220 });
  chart.setOption(latencyChartOption(withGaps(history(spanMs, stepMs)), tokens, NOW, width < 640));
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const list = (chart.getZr() as any).storage.getDisplayList(true) as any[];
  const labels: Rect[] = [];
  for (const el of list) {
    const text = el.style?.text;
    if (el.type !== 'tspan' && el.type !== 'text') continue;
    if (typeof text !== 'string' || el.ignore || el.invisible) continue;
    const r = el.getBoundingRect().clone();
    r.applyTransform(el.getComputedTransform());
    labels.push({ x: r.x, y: r.y, width: r.width, height: r.height, text });
  }
  chart.dispose();
  // x-axis labels sit at the bottom of the chart.
  const maxY = Math.max(...labels.map((l) => l.y));
  return labels.filter((l) => Math.abs(l.y - maxY) < 2).sort((a, b) => a.x - b.x);
}

const MIN = 60_000;
const cases: Array<[string, number, number]> = [
  ['two minutes of data', 2 * MIN, 30_000],
  ['a few minutes of data', 4 * MIN, 30_000],
  ['one hour', 60 * MIN, MIN],
  ['six hours', 360 * MIN, MIN],
  ['a full day', 1440 * MIN, 5 * MIN],
];

describe('latency chart x-axis', () => {
  for (const width of [360, 390, 1100]) {
    for (const [name, span, step] of cases) {
      it(`labels do not overlap at ${width}px with ${name}`, () => {
        const labels = xAxisLabels(width, span, step);
        expect(labels.length).toBeGreaterThanOrEqual(2);
        // No seconds on the axis, however short the history.
        for (const l of labels) expect(l.text).not.toMatch(/\d:\d\d:\d\d/);
        for (let i = 1; i < labels.length; i++) {
          const gap = labels[i].x - (labels[i - 1].x + labels[i - 1].width);
          expect(gap, `${labels[i - 1].text} / ${labels[i].text}`).toBeGreaterThanOrEqual(4);
        }
      });
    }
  }
});
