import { readFileSync } from 'node:fs';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import { createRequire } from 'node:module';
import { afterEach, describe, expect, it } from 'vitest';

const require = createRequire(import.meta.url);
const { appendPeer, peerAddress } = require('./client-address.cjs');

let server: http.Server | null = null;

afterEach(async () => {
  await new Promise<void>((done) => (server ? server.close(() => done()) : done()));
  server = null;
});

/** Start a server, send one request with `headers`, answer the X-Forwarded-For it saw. */
async function seenForwardedFor(headers: Record<string, string>): Promise<string | undefined> {
  server = http.createServer((req, res) => {
    res.end(JSON.stringify({ xff: req.headers['x-forwarded-for'] ?? null }));
  });
  await new Promise<void>((done) => server!.listen(0, '127.0.0.1', done));
  const { port } = server.address() as AddressInfo;
  const body = await new Promise<string>((done, fail) => {
    http
      .get({ host: '127.0.0.1', port, path: '/api/auth/login', headers }, (res) => {
        let data = '';
        res.on('data', (chunk) => (data += chunk));
        res.on('end', () => done(data));
      })
      .on('error', fail);
  });
  return JSON.parse(body).xff ?? undefined;
}

describe('client address for the backend', () => {
  it('names the connecting peer when the client sent no X-Forwarded-For', async () => {
    expect(await seenForwardedFor({})).toBe('127.0.0.1');
  });

  it('puts the peer after a client-sent value, so that value is not the client address', async () => {
    expect(await seenForwardedFor({ 'X-Forwarded-For': '203.0.113.9' })).toBe('203.0.113.9, 127.0.0.1');
  });

  it('keeps the chain of a reverse proxy in front and adds the proxy itself', async () => {
    expect(await seenForwardedFor({ 'X-Forwarded-For': '198.51.100.4, 192.0.2.1' })).toBe(
      '198.51.100.4, 192.0.2.1, 127.0.0.1',
    );
  });

  it('reports IPv4 peers on a dual-stack socket as plain IPv4', () => {
    expect(peerAddress({ remoteAddress: '::ffff:172.18.0.3' })).toBe('172.18.0.3');
    expect(peerAddress({ remoteAddress: '2001:db8::1' })).toBe('2001:db8::1');
    expect(peerAddress({})).toBeNull();
  });

  it('rewrites the raw header list too, with a single X-Forwarded-For', () => {
    const req = {
      socket: { remoteAddress: '10.0.0.7' },
      headers: { 'x-forwarded-for': '203.0.113.9' } as Record<string, string>,
      rawHeaders: ['Host', 'x', 'x-forwarded-for', '203.0.113.9'],
    };
    appendPeer(req);
    expect(req.rawHeaders).toEqual(['Host', 'x', 'X-Forwarded-For', '203.0.113.9, 10.0.0.7']);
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
