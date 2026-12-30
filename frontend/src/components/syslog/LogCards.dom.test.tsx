// @vitest-environment jsdom
/** Phone log lists render cards that wrap the message instead of cutting it off (#271). */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LogCards } from './LogCards';
import { formatLogStamp } from './severity';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const LONG = 'upstream timed out (110: Connection timed out) while reading response header from upstream, client: 203.0.113.7, server: example.org';
const items = [{
  key: 'a',
  msg: {
    timestamp: '2026-12-28T17:01:34Z', severity: 3, hostname: 'web-01', host_id: 4, app_name: 'nginx',
    message: LONG, source_ip: '198.51.100.20', extracted_fields: { session: 'f3a9c0e1d2b4' },
  },
}];

let container: HTMLDivElement;
let root: Root;
beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe('LogCards', () => {
  it('shows time, severity, host and app above the wrapped message', () => {
    act(() => root.render(<LogCards label="Log messages" items={items} />));
    const card = container.querySelector('li')!;
    expect(card.textContent).toContain('ERR');
    expect(card.querySelector('a')?.getAttribute('href')).toBe('/hosts/4');
    expect(card.textContent).toContain('web-01');
    expect(card.textContent).toContain('nginx');
    const message = [...card.querySelectorAll('span')].find((s) => s.textContent === LONG)!;
    // The whole message is in the card, wrapped to three lines, never truncated to one.
    expect(message.className).toContain('line-clamp-3');
    expect(message.className).toContain('whitespace-pre-wrap');
    expect(message.className).not.toContain('truncate');
  });

  it('opens the full message and details inside the card', () => {
    act(() => root.render(<LogCards label="Log messages" items={items} />));
    const toggle = container.querySelector('button[aria-expanded]') as HTMLButtonElement;
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    act(() => toggle.click());
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    const message = [...container.querySelectorAll('span')].find((s) => s.textContent === LONG)!;
    expect(message.className).not.toContain('line-clamp-3');
    const details = document.getElementById(toggle.getAttribute('aria-controls')!)!;
    expect(details.textContent).toContain('198.51.100.20');
    expect(details.textContent).toContain('session');
    for (const dd of details.querySelectorAll('dd')) expect(dd.className).toContain('break-all');
  });

  it('leaves the host out on the host page and filters by app when asked', () => {
    const onSelectApp = vi.fn();
    act(() => root.render(<LogCards label="Syslog messages" items={items} showHost={false} onSelectApp={onSelectApp} />));
    expect(container.querySelector('a')).toBeNull();
    const app = container.querySelector('button[aria-label="Show only messages from nginx"]') as HTMLButtonElement;
    act(() => app.click());
    expect(onSelectApp).toHaveBeenCalledWith('nginx');
  });

  it('follows a controlled open card', () => {
    const onToggle = vi.fn();
    act(() => root.render(<LogCards label="Log messages" items={items} expandedKey="a" onToggle={onToggle} />));
    const toggle = container.querySelector('button[aria-expanded]') as HTMLButtonElement;
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    act(() => toggle.click());
    expect(onToggle).toHaveBeenCalledWith(null);
  });
});

describe('formatLogStamp', () => {
  it('shows only the time for today and adds the short date otherwise', () => {
    const now = new Date('2026-12-28T20:00:00');
    const today = formatLogStamp('2026-12-28T18:01:34', now);
    expect(today).not.toMatch(/2026|Dec/);
    expect(today).toMatch(/01:34/);
    const older = formatLogStamp('2026-12-26T18:01:34', now);
    expect(older).toMatch(/26/);
    expect(older).not.toMatch(/2026/);
    expect(older.length).toBeLessThan('12/26/2026, 6:01:34 PM'.length);
  });

  it('passes an unparseable stamp through', () => {
    expect(formatLogStamp('yesterday-ish')).toBe('yesterday-ish');
  });
});
