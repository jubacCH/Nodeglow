import { execFile } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const require = createRequire(import.meta.url);
const {
  DEFAULT_TRUSTED_PROXIES,
  clientAddress,
  normalize,
  parseTrusted,
  peerAddress,
  setClientAddress,
} = require('./client-address.cjs');

const PRELOAD = fileURLToPath(new URL('./client-address.cjs', import.meta.url));
const defaults = parseTrusted(DEFAULT_TRUSTED_PROXIES);

function request(peer: string, xff?: string | string[]) {
  return {
    socket: { remoteAddress: peer },
    headers: (xff === undefined ? {} : { 'x-forwarded-for': xff }) as Record<string, string | string[]>,
  };
}

/**
 * Start a server in a child node with the preload loaded and TRUSTED_PROXIES
 * set, send it one request (from 127.0.0.1) and answer the X-Forwarded-For
 * the server saw.
 */
function seenByServer(trustedProxies: string, headers: Record<string, string>, upgrade = false) {
  const script = `
    const http = require('node:http');
    const server = http.createServer((req, res) => res.end(req.headers['x-forwarded-for'] ?? ''));
    server.on('upgrade', (req, socket) => {
      socket.end('HTTP/1.1 101 Switching Protocols\\r\\nUpgrade: websocket\\r\\nConnection: Upgrade\\r\\n'
        + 'X-Seen: ' + (req.headers['x-forwarded-for'] ?? '') + '\\r\\n\\r\\n');
    });
    server.listen(0, '127.0.0.1', () => {
      const headers = ${JSON.stringify(headers)};
      if (${upgrade}) Object.assign(headers, { Connection: 'Upgrade', Upgrade: 'websocket' });
      const req = http.request({ host: '127.0.0.1', port: server.address().port, headers });
      const done = (text) => { process.stdout.write(text); server.close(); process.exit(0); };
      req.on('response', (res) => { let d = ''; res.on('data', (c) => (d += c)); res.on('end', () => done(d)); });
      req.on('upgrade', (res) => done(res.headers['x-seen']));
      req.end();
    });`;
  return new Promise<string>((done, fail) =>
    execFile(
      process.execPath,
      ['--require', PRELOAD, '-e', script],
      { env: { ...process.env, TRUSTED_PROXIES: trustedProxies }, timeout: 10_000 },
      (err, stdout) => (err ? fail(err) : done(stdout)),
    ),
  );
}

describe('client address for the backend', () => {
  it('uses the peer when it is not a trusted proxy, whatever the client sent', () => {
    expect(clientAddress(request('203.0.113.50'), defaults)).toBe('203.0.113.50');
    expect(clientAddress(request('203.0.113.50', '1.2.3.4'), defaults)).toBe('203.0.113.50');
    expect(clientAddress(request('203.0.113.50', '1.2.3.4, 10.0.0.1'), defaults)).toBe('203.0.113.50');
  });

  it('takes the client from a reverse proxy on the LAN (trusted by default)', () => {
    expect(clientAddress(request('192.168.1.10', '203.0.113.50'), defaults)).toBe('203.0.113.50');
    expect(clientAddress(request('192.168.1.10', '198.51.100.7'), defaults)).toBe('198.51.100.7');
    // A spoofed value left of what the proxy appended does not count.
    expect(clientAddress(request('192.168.1.10', '6.6.6.6, 203.0.113.50'), defaults)).toBe('203.0.113.50');
  });

  it('trusts a proxy on a Tailscale or CGNAT address (100.64.0.0/10) by default', () => {
    expect(clientAddress(request('100.101.102.103', '203.0.113.50'), defaults)).toBe('203.0.113.50');
    expect(clientAddress(request('100.64.0.1', '203.0.113.50'), defaults)).toBe('203.0.113.50');
    // Just outside the range: a public peer, taken as the client itself.
    expect(clientAddress(request('100.128.0.1', '1.2.3.4'), defaults)).toBe('100.128.0.1');
    expect(clientAddress(request('100.63.255.255', '1.2.3.4'), defaults)).toBe('100.63.255.255');
  });

  it('walks a chain of trusted proxies and stops at the first untrusted address', () => {
    expect(clientAddress(request('10.0.0.2', '203.0.113.50, 10.0.0.9'), defaults)).toBe('203.0.113.50');
    // Duplicate headers arrive as an array.
    expect(clientAddress(request('10.0.0.2', ['203.0.113.50', '10.0.0.9']), defaults)).toBe('203.0.113.50');
  });

  it('with a narrowed list, a LAN client talking directly cannot pick its address', () => {
    const proxyOnly = parseTrusted('192.168.1.10');
    expect(clientAddress(request('192.168.1.10', '203.0.113.50'), proxyOnly)).toBe('203.0.113.50');
    expect(clientAddress(request('192.168.1.77', '1.2.3.4'), proxyOnly)).toBe('192.168.1.77');
  });

  it('by default, a LAN or tailnet client names its address through the proxy too', () => {
    // The proxy appends its real peer; that peer is trusted by default, so the
    // walk takes the value the client sent itself. Firewalling the UI port to
    // the proxy does not change this; only a narrowed list does.
    expect(clientAddress(request('192.168.1.10', '6.6.6.6, 192.168.1.77'), defaults)).toBe('6.6.6.6');
    expect(clientAddress(request('192.168.1.10', '6.6.6.6, 100.101.1.2'), defaults)).toBe('6.6.6.6');
    const proxyOnly = parseTrusted('192.168.1.10');
    expect(clientAddress(request('192.168.1.10', '6.6.6.6, 192.168.1.77'), proxyOnly)).toBe('192.168.1.77');
    expect(clientAddress(request('192.168.1.10', '6.6.6.6, 100.101.1.2'), proxyOnly)).toBe('100.101.1.2');
  });

  it('keeps the last real address when a trusted hop forwarded garbage', () => {
    expect(clientAddress(request('192.168.1.10', 'not-an-ip'), defaults)).toBe('192.168.1.10');
    expect(clientAddress(request('192.168.1.10', 'x, 203.0.113.50'), defaults)).toBe('203.0.113.50');
  });

  it('accepts IPv6 peers, ranges and IPv4-mapped addresses', () => {
    expect(peerAddress({ remoteAddress: '::ffff:172.18.0.3' })).toBe('172.18.0.3');
    expect(peerAddress({ remoteAddress: '2001:db8::1' })).toBe('2001:db8::1');
    expect(peerAddress({})).toBeNull();
    expect(clientAddress(request('fd00::5', '2001:db8::7'), defaults)).toBe('2001:db8::7');
    expect(clientAddress(request('2001:db8::1', '1.2.3.4'), defaults)).toBe('2001:db8::1');
    expect(clientAddress(request('::ffff:192.168.1.10', '[2001:db8::7]'), defaults)).toBe('2001:db8::7');
    // Hex IPv4-mapped form stays as it is, but BlockList matches it against
    // the IPv4 ranges all the same: trusted inside them, untrusted outside.
    expect(normalize('::ffff:c0a8:10a')).toBe('::ffff:c0a8:10a');
    expect(clientAddress(request('::ffff:c0a8:10a', '203.0.113.50'), defaults)).toBe('203.0.113.50');
    expect(clientAddress(request('::ffff:cb00:7101', '1.2.3.4'), defaults)).toBe('::ffff:cb00:7101');
  });

  it('refuses IPv6 zone IDs from a hop, so the forwarded value stays short', () => {
    expect(normalize('fe80::1%eth0')).toBeNull();
    expect(clientAddress(request('192.168.1.10', `fe80::1%${'a'.repeat(200)}`), defaults)).toBe('192.168.1.10');
    // A link-local peer keeps its address, without the zone.
    expect(peerAddress({ remoteAddress: 'fe80::1%eth0' })).toBe('fe80::1');
  });

  it('refuses an unusable TRUSTED_PROXIES entry', () => {
    expect(() => parseTrusted('192.168.1.0/33')).toThrow(/TRUSTED_PROXIES/);
    expect(() => parseTrusted('proxy.lan')).toThrow(/TRUSTED_PROXIES/);
    // An empty or non-decimal prefix must not turn into /0 (trust everyone).
    for (const entry of ['192.168.1.10/', '10.0.0.0/ ', '::1/', '10.0.0.0/08x', '10.0.0.0/0x8', '10.0.0.0/1e1', '10.0.0.0/+8']) {
      expect(() => parseTrusted(entry)).toThrow(/TRUSTED_PROXIES/);
    }
    expect(() => parseTrusted(' 10.0.0.0/8 , ,2001:db8::/32')).not.toThrow();
  });

  it('rewrites the raw header list too, with a single X-Forwarded-For', () => {
    const req = {
      socket: { remoteAddress: '10.0.0.7' },
      headers: { 'x-forwarded-for': '203.0.113.9' } as Record<string, string>,
      rawHeaders: ['Host', 'x', 'x-forwarded-for', '203.0.113.9', 'X-Forwarded-For', '10.0.0.8'],
    };
    setClientAddress(req, defaults);
    expect(req.headers['x-forwarded-for']).toBe('203.0.113.9');
    expect(req.rawHeaders).toEqual(['Host', 'x', 'X-Forwarded-For', '203.0.113.9']);
  });

  it('drops a client-sent value when the peer address is unknown', () => {
    const req = {
      socket: {},
      headers: { host: 'x', 'x-forwarded-for': '6.6.6.6' } as Record<string, string>,
      rawHeaders: ['Host', 'x', 'X-Forwarded-For', '6.6.6.6'],
    };
    setClientAddress(req, defaults);
    expect(req.headers).not.toHaveProperty('x-forwarded-for');
    expect(req.headers.host).toBe('x');
    expect(req.rawHeaders).toEqual(['Host', 'x']);
  });
});

describe('preload in a running server', () => {
  it('ignores a client-sent value from a peer that is not trusted', async () => {
    expect(await seenByServer('192.0.2.1', { 'X-Forwarded-For': '1.2.3.4' })).toBe('127.0.0.1');
    expect(await seenByServer('192.0.2.1', {})).toBe('127.0.0.1');
  });

  it('takes the client from a trusted proxy (the default trusts loopback)', async () => {
    expect(await seenByServer('', { 'X-Forwarded-For': '203.0.113.50' })).toBe('203.0.113.50');
  });

  it('covers WebSocket upgrades too', async () => {
    expect(await seenByServer('192.0.2.1', { 'X-Forwarded-For': '1.2.3.4' }, true)).toBe('127.0.0.1');
  });
});

describe('frontend image', () => {
  it('loads the client address preload before the Next.js server', () => {
    const dockerfile = readFileSync(new URL('../Dockerfile', import.meta.url), 'utf8');
    const cmd = dockerfile.split('\n').find((line) => line.startsWith('CMD '));
    expect(cmd).toBe('CMD ["node", "--require", "./client-address.cjs", "server.js"]');
    expect(dockerfile).toMatch(/^COPY .*\/app\/server\/client-address\.cjs \.\/client-address\.cjs$/m);
  });
});
