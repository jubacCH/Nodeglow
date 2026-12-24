'use strict';
/**
 * Append the connecting peer's address to X-Forwarded-For.
 *
 * Loaded before the standalone Next.js server (`node --require`). Every
 * request the frontend proxies to the backend used to carry X-Forwarded-For
 * exactly as the client sent it — Next.js neither adds nor checks it. The
 * backend trusts that header from the frontend (FORWARDED_ALLOW_IPS), so any
 * client could name its own address: the per-address sign-in throttle was
 * bypassed by a new value per request, and the audit log recorded whatever
 * the client claimed.
 *
 * Now the address of whoever connected to this server is appended, as a
 * reverse proxy does (nginx `$proxy_add_x_forwarded_for`). The backend takes
 * the rightmost address it does not trust, so a client-sent value no longer
 * counts, while a reverse proxy in front of the frontend (whose own address
 * the backend trusts) still passes the real client through.
 */
// eslint-disable-next-line @typescript-eslint/no-require-imports -- a CommonJS preload (node --require)
const http = require('node:http');

function peerAddress(socket) {
  const address = socket && socket.remoteAddress;
  if (!address) return null;
  // An IPv4 client on a dual-stack socket: the backend compares plain IPv4.
  return address.startsWith('::ffff:') && address.includes('.') ? address.slice(7) : address;
}

/** Add the peer to the request's X-Forwarded-For header (in place). */
function appendPeer(req) {
  const peer = peerAddress(req.socket);
  if (!peer) return;
  const sent = req.headers['x-forwarded-for'];
  const previous = Array.isArray(sent) ? sent.join(', ') : sent;
  req.headers['x-forwarded-for'] = previous && previous.trim() ? `${previous}, ${peer}` : peer;
  // Kept in sync for code that reads the raw header list.
  if (Array.isArray(req.rawHeaders)) {
    const raw = [];
    for (let i = 0; i < req.rawHeaders.length; i += 2) {
      if (req.rawHeaders[i].toLowerCase() !== 'x-forwarded-for') {
        raw.push(req.rawHeaders[i], req.rawHeaders[i + 1]);
      }
    }
    raw.push('X-Forwarded-For', req.headers['x-forwarded-for']);
    req.rawHeaders.splice(0, req.rawHeaders.length, ...raw);
  }
}

const marker = Symbol.for('nodeglow.clientAddress');
if (!http.Server.prototype[marker]) {
  const emit = http.Server.prototype.emit;
  http.Server.prototype.emit = function emitWithClientAddress(event, req, ...rest) {
    if ((event === 'request' || event === 'upgrade') && req && req.headers) {
      appendPeer(req);
    }
    return emit.call(this, event, req, ...rest);
  };
  http.Server.prototype[marker] = true;
}

module.exports = { appendPeer, peerAddress };
