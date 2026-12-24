'use strict';
/**
 * Tell the backend which client connected, in X-Forwarded-For.
 *
 * Loaded before the standalone Next.js server (`node --require`). Every
 * request the frontend proxies to the backend used to carry X-Forwarded-For
 * exactly as the client sent it — Next.js neither adds nor checks it. The
 * backend trusts that header from the frontend (FORWARDED_ALLOW_IPS), so any
 * client could name its own address: the per-address sign-in throttle was
 * bypassed by a new value per request, and the audit log recorded whatever
 * the client claimed.
 *
 * Now the frontend works out the client itself, the way uvicorn and nginx's
 * realip module do: it starts at the connecting peer and, while that address
 * is a trusted proxy (TRUSTED_PROXIES), steps one entry to the left in the
 * X-Forwarded-For the peer sent. The first address that is not trusted is the
 * client, and the header is replaced by that single address. A client-sent
 * value only counts when it reached us through a trusted proxy.
 *
 * TRUSTED_PROXIES is a comma-separated list of addresses and CIDR ranges. By
 * default it is loopback and the private ranges, so a reverse proxy on the
 * LAN or on the Docker host keeps working without configuration. Set it to the
 * proxy's own address to stop LAN clients that connect directly from naming
 * their address.
 */
// eslint-disable-next-line @typescript-eslint/no-require-imports -- a CommonJS preload (node --require)
const http = require('node:http');
// eslint-disable-next-line @typescript-eslint/no-require-imports -- a CommonJS preload (node --require)
const net = require('node:net');

// Loopback, the private ranges and shared address space (100.64.0.0/10, used
// by carrier-grade NAT and by Tailscale/Headscale): none is routable on the
// internet, so a peer from one of them is a hop the operator runs or chose.
const DEFAULT_TRUSTED_PROXIES =
  '127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,fc00::/7';

/**
 * Plain address: strip brackets and the IPv4-mapped IPv6 prefix. A zone ID
 * (`fe80::1%eth0`) is refused: net.isIP accepts any text after the `%`, and
 * the value ends up in the audit log.
 */
function normalize(address) {
  if (typeof address !== 'string') return null;
  let value = address.trim();
  if (value.includes('%')) return null;
  if (value.startsWith('[') && value.endsWith(']')) value = value.slice(1, -1);
  if (value.toLowerCase().startsWith('::ffff:') && net.isIPv4(value.slice(7))) value = value.slice(7);
  return net.isIP(value) ? value : null;
}

/** Parse a TRUSTED_PROXIES value; an unusable entry fails loudly at startup. */
function parseTrusted(spec) {
  const list = new net.BlockList();
  for (const raw of String(spec).split(',')) {
    const entry = raw.trim();
    if (!entry) continue;
    const [base, bits, extra] = entry.split('/');
    const address = normalize(base);
    const family = address && net.isIPv6(address) ? 'ipv6' : 'ipv4';
    // Decimal digits only: Number('') is 0, and a /0 range would trust everyone.
    let prefix = family === 'ipv6' ? 128 : 32;
    if (bits !== undefined) prefix = /^\d{1,3}$/.test(bits) ? Number(bits) : NaN;
    const max = family === 'ipv6' ? 128 : 32;
    if (!address || extra !== undefined || !Number.isInteger(prefix) || prefix < 0 || prefix > max) {
      throw new Error(`TRUSTED_PROXIES: not an address or CIDR range: ${entry}`);
    }
    list.addSubnet(address, prefix, family);
  }
  return list;
}

function isTrusted(list, address) {
  return list.check(address, net.isIPv6(address) ? 'ipv6' : 'ipv4');
}

function peerAddress(socket) {
  const address = socket && socket.remoteAddress;
  // The socket's own link-local address may carry a zone; drop it.
  return normalize(typeof address === 'string' ? address.split('%')[0] : address);
}

/**
 * The client address for a request: the peer, or — while the hop is a
 * trusted proxy — the next entry to the left in its X-Forwarded-For.
 */
function clientAddress(req, trusted) {
  let client = peerAddress(req.socket);
  if (!client) return null;
  const sent = req.headers['x-forwarded-for'];
  const chain = (Array.isArray(sent) ? sent.join(',') : sent || '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
  for (let i = chain.length - 1; i >= 0 && isTrusted(trusted, client); i -= 1) {
    const hop = normalize(chain[i]);
    if (!hop) break; // garbage from the hop before: keep the last real address
    client = hop;
  }
  return client;
}

/**
 * Replace the request's X-Forwarded-For with the client address (in place).
 * When no client can be resolved (the socket has no peer address), the header
 * is removed instead, so the backend falls back to the frontend's own address
 * rather than believing a value the client sent.
 */
function setClientAddress(req, trusted) {
  const client = clientAddress(req, trusted);
  if (client) req.headers['x-forwarded-for'] = client;
  else delete req.headers['x-forwarded-for'];
  // Kept in sync for code that reads the raw header list.
  if (Array.isArray(req.rawHeaders)) {
    const raw = [];
    for (let i = 0; i < req.rawHeaders.length; i += 2) {
      if (req.rawHeaders[i].toLowerCase() !== 'x-forwarded-for') {
        raw.push(req.rawHeaders[i], req.rawHeaders[i + 1]);
      }
    }
    if (client) raw.push('X-Forwarded-For', client);
    req.rawHeaders.splice(0, req.rawHeaders.length, ...raw);
  }
}

const marker = Symbol.for('nodeglow.clientAddress');
if (!http.Server.prototype[marker]) {
  const spec = process.env.TRUSTED_PROXIES;
  const trusted = parseTrusted(spec && spec.trim() ? spec : DEFAULT_TRUSTED_PROXIES);
  const emit = http.Server.prototype.emit;
  http.Server.prototype.emit = function emitWithClientAddress(event, req, ...rest) {
    if ((event === 'request' || event === 'upgrade') && req && req.headers) {
      setClientAddress(req, trusted);
    }
    return emit.call(this, event, req, ...rest);
  };
  http.Server.prototype[marker] = true;
}

module.exports = {
  DEFAULT_TRUSTED_PROXIES,
  clientAddress,
  normalize,
  parseTrusted,
  peerAddress,
  setClientAddress,
};
