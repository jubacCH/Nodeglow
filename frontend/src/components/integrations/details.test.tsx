/**
 * The integration detail views rendered with real snapshot shapes.
 *
 * The fixtures are trimmed and anonymised copies of production snapshots
 * (`__fixtures__/*.json`). Each test pins key figures to where the view shows
 * them, so a renamed field or a wrong aggregation fails here instead of
 * rendering "—" or a wrong number in production. The E3 migration broke
 * several views exactly that way without any test noticing.
 */
import { describe, expect, it } from 'vitest';
import type { ComponentType } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { CloudflareDetail } from './CloudflareDetail';
import { ExoscaleDetail } from './ExoscaleDetail';
import { FortigateDetail } from './FortigateDetail';
import { HassDetail } from './HassDetail';
import { HetznerDetail } from './HetznerDetail';
import { KubernetesDetail } from './KubernetesDetail';
import { NetboxDetail } from './NetboxDetail';
import { NpmDetail } from './NpmDetail';
import { PhpipamDetail } from './PhpipamDetail';
import { PortainerDetail } from './PortainerDetail';
import { ProxmoxDetail } from './ProxmoxDetail';
import { SpeedtestDetail } from './SpeedtestDetail';
import { SwisscomDetail } from './SwisscomDetail';
import { TechnitiumDetail } from './TechnitiumDetail';
import { UnasDetail } from './UnasDetail';
import { UnifiDetail } from './UnifiDetail';
import { UpsDetail } from './UpsDetail';
import cloudflare from './__fixtures__/cloudflare.json';
import hass from './__fixtures__/hass.json';
import netbox from './__fixtures__/netbox.json';
import npm from './__fixtures__/npm.json';
import phpipam from './__fixtures__/phpipam.json';
import portainer from './__fixtures__/portainer.json';
import proxmox from './__fixtures__/proxmox.json';
import speedtest from './__fixtures__/speedtest.json';
import swisscom from './__fixtures__/swisscom.json';
import technitium from './__fixtures__/technitium.json';
import unas from './__fixtures__/unas.json';
import unifi from './__fixtures__/unifi.json';
import ups from './__fixtures__/ups.json';

/* eslint-disable @typescript-eslint/no-explicit-any */
function text(Detail: ComponentType<{ data: any; configId?: number }>, data: unknown): string {
  const html = renderToStaticMarkup(
    <QueryClientProvider client={new QueryClient()}>
      <Detail data={data} configId={1} />
    </QueryClientProvider>,
  );
  return html
    .replace(/<[^>]+>/g, '\n')
    .replace(/&#x27;/g, "'")
    .replace(/&amp;/g, '&')
    .split('\n')
    .map((s) => s.trim())
    .filter(Boolean)
    .join(' | ');
}
/* eslint-enable @typescript-eslint/no-explicit-any */

const views: [string, ComponentType<{ data: any; configId?: number }>, unknown][] = [ // eslint-disable-line @typescript-eslint/no-explicit-any
  ['cloudflare', CloudflareDetail, cloudflare],
  ['hass', HassDetail, hass],
  ['netbox', NetboxDetail, netbox],
  ['npm', NpmDetail, npm],
  ['phpipam', PhpipamDetail, phpipam],
  ['portainer', PortainerDetail, portainer],
  ['proxmox', ProxmoxDetail, proxmox],
  ['speedtest', SpeedtestDetail, speedtest],
  ['swisscom', SwisscomDetail, swisscom],
  ['technitium', TechnitiumDetail, technitium],
  ['unas', UnasDetail, unas],
  ['unifi', UnifiDetail, unifi],
  ['ups', UpsDetail, ups],
];

describe('integration detail views', () => {
  it.each(views)('%s renders without broken values', (_name, Detail, data) => {
    const t = text(Detail, data);
    expect(t).not.toMatch(/NaN|undefined|Invalid Date|\[object Object\]/);
  });

  it.each(views)('%s renders an empty snapshot without crashing', (_name, Detail) => {
    expect(() => text(Detail, {})).not.toThrow();
  });

  it('portainer shows the environments, containers and stacks the backend sends', () => {
    const t = text(PortainerDetail, portainer);
    expect(t).toContain('3 | Environments');
    expect(t).toContain('1 | Unreachable');
    expect(t).toContain('7 | Containers');
    expect(t).toContain('2 | Unhealthy or restarting');
    expect(t).toContain('5 of 7 running');
    expect(t).toContain('shop-app-1 | alpine:3 | Up About a minute | shop | 8080→80/tcp');
    expect(t).toContain('unhealthy | sick');
    expect(t).toContain('Portainer cannot reach this environment: HTTP 502: Dial tcp: lookup dind2');
    expect(t).toContain('Containers are read from Docker environments only.');
    expect(t).toContain('shop | dind1 | Compose | active');
    expect(t).toContain('old | dind2 | Compose | inactive');
  });

  it('ups shows every status flag and the measured values', () => {
    const t = text(UpsDetail, ups);
    expect(t).toContain('On Battery + Low Battery + Discharging');
    expect(t).toContain('OB LB DISCHRG');
    expect(t).toContain('231.0 V');
    expect(t).toContain('59m');
  });

  it('ups colours the banner for an overload on mains power', () => {
    const html = renderToStaticMarkup(<UpsDetail data={{ ...ups, status: 'OL RB OVER', on_battery: false, battery_pct: 64 }} />);
    expect(html).toContain('ng-glow-crit');
    const ok = renderToStaticMarkup(<UpsDetail data={{ ...ups, status: 'OL', on_battery: false, battery_pct: 100 }} />);
    expect(ok).not.toMatch(/ng-glow-(crit|warn)/);
  });

  it('ups does not show 0 V or 0 % for values the UPS does not report', () => {
    const small = { status: 'OL CHRG', status_label: 'On Line + Charging', on_battery: false, battery_pct: 64,
      runtime_s: null, load_pct: null, input_voltage: null, output_voltage: null, battery_voltage: null,
      temp: null, power_w: null, manufacturer: 'Eaton', model: '5E 850i', serial: '', firmware: '' };
    const t = text(UpsDetail, small);
    expect(t).not.toMatch(/\b0\.0 V|\| 0\.0 \| %/);
    expect(t).toContain('64');
  });

  it('proxmox shows the cluster totals', () => {
    const t = text(ProxmoxDetail, proxmox);
    const { totals } = proxmox;
    expect(t).toContain(`${totals.nodes_online}/${totals.nodes_total} | Nodes online`);
    expect(t).toContain(`${totals.vms_running}/${totals.vms_total} | VMs running`);
    expect(t).toContain(`${totals.lxc_running}/${totals.lxc_total} | LXCs running`);
  });

  it('proxmox tells a node without status from an offline one', () => {
    const [node] = proxmox.nodes;
    const nodes = [
      { ...node, name: 'pve-quiet', online: false, status: 'unknown' },
      { ...node, name: 'pve-down', online: false, status: 'offline' },
    ];
    const t = text(ProxmoxDetail, { ...proxmox, nodes });
    expect(t).toMatch(/pve-quiet\W+No status/);
    expect(t).toMatch(/pve-down\W+Offline/);
  });

  it('proxmox does not claim "No backup" when the backups could not be read', () => {
    expect(text(ProxmoxDetail, { ...proxmox, backups: null })).not.toContain('No backup');
  });

  it('proxmox shows backups known only from the task logs', () => {
    const guests = [...proxmox.vms, ...proxmox.containers];
    const backup_runs = guests.map((g) => ({ vmid: g.id, start: '2026-01-01 20:00:00', status: 'ok', size_bytes: 1024 }));
    expect(text(ProxmoxDetail, { ...proxmox, backups: {}, backup_runs })).not.toContain('No backup');
    expect(text(ProxmoxDetail, { ...proxmox, backups: {}, backups_unread: true })).not.toContain('No backup');
    expect(text(ProxmoxDetail, { ...proxmox, backups: {} })).toContain('No backup');
  });

  it('proxmox shows a failed newest backup run as failed, not as "No backup"', () => {
    const utc = (d: Date) => d.toISOString().slice(0, 19).replace('T', ' ');
    const [vm] = proxmox.vms;
    const onlyVm = { ...proxmox, vms: [vm], containers: [] };
    const failed = { vmid: vm.id, start: utc(new Date(Date.now() - 2 * 3_600_000)), status: 'failed',
      error: 'start failed: QEMU exited with code 1' };
    // Never backed up successfully: the failure is all there is.
    const never = text(ProxmoxDetail, { ...onlyVm, backups: {}, backup_runs: [failed] });
    expect(never).not.toContain('No backup');
    expect(never).toContain('Failed 2h ago');
    // An older good file and a newer failed run: the failure is the news.
    const files = { local: [{ vmid: vm.id, ctime: Date.now() / 1000 - 5 * 86_400, size: 2e9 }] };
    expect(text(ProxmoxDetail, { ...onlyVm, backups: files, backup_runs: [failed] })).toContain('Failed 2h ago');
    // A good file after the failed run: the guest is backed up again.
    const newer = { local: [{ vmid: vm.id, ctime: Date.now() / 1000 - 600, size: 2e9 }] };
    expect(text(ProxmoxDetail, { ...onlyVm, backups: newer, backup_runs: [failed] })).not.toContain('Failed');
  });

  it('unifi takes client totals from the controller, not from summing devices', () => {
    const t = text(UnifiDetail, unifi);
    expect(t).toContain(`${unifi.totals.clients_wifi} | WiFi clients`);
    expect(t).toContain(`${unifi.totals.clients_wired} | Wired clients`);
    expect(t).toContain(`${unifi.totals.clients_wifi + unifi.totals.clients_wired} | Total clients`);
  });

  it('unifi says when the newest speedtest is days old', () => {
    const utc = (d: Date) => d.toISOString().slice(0, 16).replace('T', ' ');
    const old = { ...unifi, speedtest_latest: { ...unifi.speedtest_latest, timestamp: utc(new Date(Date.now() - 6 * 86_400_000)) } };
    const fresh = { ...unifi, speedtest_latest: { ...unifi.speedtest_latest, timestamp: utc(new Date(Date.now() - 3_600_000)) } };
    expect(text(UnifiDetail, old)).toContain('no newer result');
    expect(text(UnifiDetail, fresh)).not.toContain('no newer result');
    expect(text(UnifiDetail, fresh)).toContain('1h ago');
  });

  it('unas counts disks and shows an empty bay as no data', () => {
    const t = text(UnasDetail, unas);
    expect(t).toContain(`${unas.totals.disks_ok}/${unas.totals.disks_total} OK`);
    expect(t).not.toMatch(/\d+ error/);
  });

  it('speedtest says why speedtest-cli has no ping and how to pin a close server', () => {
    const legacy = { ...speedtest, ping_ms: null, tool: 'speedtest-cli', server_id: '12345', server_distance_km: 852 };
    const t = text(SpeedtestDetail, legacy);
    expect(t).toContain('Not measured: speedtest-cli could not test latency');
    expect(t).toContain('BUNDLE_OOKLA=1');
    expect(t).toContain('Server ID | 12345');
    expect(t).toContain('Distance | 852 km');
    expect(t).toContain('docker compose exec nodeglow speedtest-cli --secure --list');
  });

  it('speedtest with a measured ping shows no explanation', () => {
    const t = text(SpeedtestDetail, { ...speedtest, tool: 'speedtest-cli' });
    expect(t).toContain(`${speedtest.ping_ms.toFixed(1)} | ms | Ping`);
    expect(t).not.toContain('Not measured');
    expect(t).not.toContain('--list');
  });

  it('speedtest from the Ookla CLI or an older reading does not blame speedtest-cli', () => {
    for (const data of [{ ...speedtest, ping_ms: null, tool: 'ookla' }, { ...speedtest, ping_ms: null }]) {
      const t = text(SpeedtestDetail, data);
      expect(t).toContain('Not measured: the speedtest tool returned no usable latency.');
      expect(t).not.toContain('speedtest-cli');
    }
  });

  it('speedtest names the server operator and its location correctly', () => {
    const t = text(SpeedtestDetail, speedtest);
    expect(t).toContain(`Server | ${speedtest.server_name}`);
    expect(t).toContain(`Location | ${speedtest.server_location}`);
    expect(t).toContain(`${speedtest.download_mbps.toFixed(1)} | Mbps | Download`);
  });

  it('speedtest shows an unmeasured direction as not measured, not as 0', () => {
    // null from current readings, 0 from readings stored before that.
    for (const download_mbps of [null, 0]) {
      const t = text(SpeedtestDetail, { ...speedtest, download_mbps });
      expect(t).toContain('— | Download | Not measured');
      expect(t).not.toContain('0.0 | Mbps | Download');
      expect(t).toContain('Not measured: the speedtest tool reported no transfer in this direction');
      expect(t).toContain(`${speedtest.upload_mbps.toFixed(1)} | Mbps | Upload`);
    }
  });

  it('phpipam shows the address counts', () => {
    const t = text(PhpipamDetail, phpipam);
    expect(t).toContain(`${phpipam.addresses_total} | Total addresses`);
    expect(t).toContain(`${phpipam.addresses_active} | Active`);
  });

  it('phpipam lists subnets with their usage and threshold', () => {
    const t = text(PhpipamDetail, phpipam);
    expect(t).toContain('192.0.2.0/24 | Lab servers | Lab | 210 used | 82.7 % | 80 %');
    expect(t).toContain('198.51.100.0/26 | — | Lab | 5 used | 8.1 % | —');
  });

  it('swisscom shows active and total devices', () => {
    const t = text(SwisscomDetail, swisscom);
    expect(t).toContain(`${swisscom.hosts_total} total`);
  });

  it('npm shows proxy hosts and certificates', () => {
    const t = text(NpmDetail, npm);
    expect(t).toContain(`${npm.proxy_count} | Proxy hosts`);
    expect(t).toContain(`${npm.cert_count} | SSL certificates`);
  });

  it('npm shows hosts whose nginx config failed as offline, and expiry under a day', () => {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const data: any = structuredClone(npm);
    data.proxy_hosts[0] = { ...data.proxy_hosts[0], enabled: true, online: false,
      config_error: 'nginx: [emerg] unknown directive "x" in /data/nginx/proxy_host/4.conf:40' };
    data.error_count = 1;
    data.certificates = [
      { ...data.certificates[0], nice_name: 'tonight', days_left: 0, expired: false },
      { ...data.certificates[0], id: 99, nice_name: 'gone', days_left: 0, expired: true },
    ];
    const t = text(NpmDetail, data);
    expect(t).toContain('1 | Offline (config error)');
    expect(t).toContain('Offline');
    expect(t).toContain('nginx: [emerg] unknown directive');
    expect(t).toMatch(/tonight .*Less than 1d left/);
    expect(t).toMatch(/gone .*Expired/);
  });

  it('technitium shows the query volume', () => {
    const t = text(TechnitiumDetail, technitium);
    expect(t).toContain('Queries (24h)');
    expect(t).toContain(`${technitium.clients}`);
  });

  it('cloudflare shows missing analytics as no value, never as 0', () => {
    const t = text(CloudflareDetail, cloudflare);
    expect(t).toContain('— | Requests 24h');
    expect(t).not.toContain('0 B | Bandwidth');
  });

  it('hass shows unavailable entities, updates and the mode', () => {
    // A Home Assistant 2026.12.3 snapshot with one unavailable entity.
    const t = text(HassDetail, hass);
    expect(t).toContain(`${hass.entities.total} | Total entities`);
    expect(t).toContain('1 | Unavailable');
    expect(t).toContain(`${hass.updates.length} | Updates available`);
    expect(t).toContain('sensor.garage_door_sensor');
    expect(t).toContain('Demo Living Room Bulb Update | 1.93.3 | 1.94.2');
    expect(t).toContain('Mode | Normal');
    expect(text(HassDetail, { ...hass, recovery_mode: true })).toContain('Recovery mode');
  });

  it('hass shows an older snapshot without the new fields', () => {
    const { unavailable, unavailable_count, updates, recovery_mode, safe_mode, ...old } = hass; // eslint-disable-line @typescript-eslint/no-unused-vars
    const t = text(HassDetail, old);
    expect(t).not.toContain('Mode');
    expect(t).not.toContain('Unavailable entities');
  });

  it('netbox shows the totals and the devices marked failed', () => {
    const t = text(NetboxDetail, netbox);
    expect(t).toContain(`${netbox.totals.devices} | Devices`);
    expect(t).toContain(`${netbox.failed_devices.length} | Failed devices`);
    expect(t).toContain('core-fw-1');
  });

  it('netbox shows the utilisation column only when NetBox sent a value', () => {
    // The fixture is a NetBox 4.7.8 snapshot: its prefix API has no utilisation.
    expect(text(NetboxDetail, netbox)).not.toContain('Utilisation');
    const prefixes = netbox.prefixes.map((p, i) => ({ ...p, utilization: i === 0 ? 42.5 : null }));
    const t = text(NetboxDetail, { ...netbox, prefixes });
    expect(t).toContain('Utilisation');
    expect(t).toContain('42.5 %');
  });

  // The detail page above the view already lists what could not be read.
  it.each([
    ['netbox', NetboxDetail],
    ['fortigate', FortigateDetail],
    ['kubernetes', KubernetesDetail],
    ['hetzner', HetznerDetail],
    ['exoscale', ExoscaleDetail],
  ] as const)('%s leaves the "could not read" notice to the page', (_name, Detail) => {
    expect(text(Detail, { unavailable: ['volumes (HTTP 403)'] })).not.toContain('volumes (HTTP 403)');
  });
});
