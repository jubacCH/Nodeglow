/** Interfaces on the firewall detail view: a disabled one is not shown as down. */
import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { FirewallDetail } from './FirewallDetail';

// As the pfSense collector reports them: OPT1 is assigned but disabled.
const data = {
  fw_type: 'pfsense', api: 'v2', version: '2.7.2-RELEASE', hostname: 'pfSense.home.arpa',
  cpu_pct: 4, mem_pct: 16, uptime_s: 542, gateways: [], unreadable: [],
  interfaces: [
    { name: 'WAN (em0)', status: 'up', enabled: true, ipaddr: '10.0.2.15', media: '1000baseT <full-duplex>' },
    { name: 'LAN (em1)', status: 'no carrier', enabled: true, ipaddr: '192.168.1.1', media: '' },
    { name: 'OPT1 (em2)', status: 'down', enabled: false, ipaddr: '', media: '' },
  ],
};

function rows(): string[] {
  const html = renderToStaticMarkup(<FirewallDetail data={data as never} />);
  return Array.from(html.matchAll(/<tr[^>]*>(.*?)<\/tr>/g), (m) =>
    m[1].replace(/<[^>]+>/g, ' ').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/\s+/g, ' ').trim());
}

describe('firewall interfaces', () => {
  it('shows a disabled interface as Disabled, not with its link status', () => {
    const r = rows();
    expect(r).toContain('Disabled OPT1 (em2) — —');
    expect(r.some((t) => t.startsWith('down OPT1'))).toBe(false);
  });

  it('keeps the link status of enabled interfaces', () => {
    const r = rows();
    expect(r).toContain('up WAN (em0) 10.0.2.15 1000baseT <full-duplex>');
    expect(r).toContain('no carrier LAN (em1) 192.168.1.1 —');
  });
});
