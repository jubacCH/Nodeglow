#!/usr/bin/env python3
"""Seed a fresh Nodeglow 2.0.x installation with realistic data through its
API, the way an operator would create it: first-run setup, an admin, an extra
user, hosts (some down), a webhook channel, an alert rule, an integration,
syslog lines from a known host and an agent install token.

    seed.py --url http://localhost:8000 --target 172.18.0.5 \
        --syslog-source 172.18.0.1 --pihole http://172.18.0.9 --pihole-pw pw

Prints the install token for the agent on the last line. Standard library
only; runs on the test system next to the stack. Incidents follow by
themselves from the down hosts; resolve one afterwards with
`seed.py --resolve-one`.
"""
import argparse
import http.cookiejar
import json
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ADMIN = ("admin", "Upgrade-Test-Admin-1!")
EXTRA = ("operator2", "Upgrade-Test-User-2!")


class Client:
    def __init__(self, base):
        self.base = base.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar),
                                              NoRedirect())

    def csrf(self):
        return next((c.value for c in self.jar if c.name == "ng_csrf"), "")

    def req(self, method, path, json_body=None, form=None, ok=(200, 201, 303)):
        headers = {"x-csrf-token": self.csrf()}
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode()
            headers["content-type"] = "application/json"
        elif form is not None:
            data = urllib.parse.urlencode(form, doseq=True).encode()
            headers["content-type"] = "application/x-www-form-urlencoded"
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            resp = self.op.open(r, timeout=60)
            code, body = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read()
        if code not in ok:
            raise SystemExit(f"{method} {path}: HTTP {code} {body[:300]!r}")
        try:
            return json.loads(body)
        except ValueError:
            return body.decode(errors="replace")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None

    def http_error_303(self, req, fp, code, msg, headers):
        return fp
    http_error_302 = http_error_301 = http_error_307 = http_error_303


def setup(c):
    page = c.req("GET", "/setup", ok=(200, 303, 307))
    m = re.search(r'name="csrf_token" value="([^"]*)"', page if isinstance(page, str) else "")
    if m:
        c.req("POST", "/setup/complete", form={
            "csrf_token": m.group(1), "site_name": "Upgrade test",
            "username": ADMIN[0], "password": ADMIN[1]})
    c.req("POST", "/api/auth/login", json_body={"username": ADMIN[0], "password": ADMIN[1]})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--target", required=True, help="address that answers ICMP and HTTP on 80")
    ap.add_argument("--syslog-source", help="address the syslog lines arrive from")
    ap.add_argument("--syslog-port", type=int, default=514,
                    help="UDP port on 127.0.0.1: run this next to the stack")
    ap.add_argument("--pihole")
    ap.add_argument("--pihole-pw")
    ap.add_argument("--webhook", default="http://webhook.invalid/nodeglow")
    ap.add_argument("--hosts", type=int, default=36)
    ap.add_argument("--resolve-one", action="store_true")
    ap.add_argument("--skip-hosts", action="store_true", help="hosts exist already (re-run)")
    a = ap.parse_args()

    c = Client(a.url)
    setup(c)

    if a.resolve_one:
        inc = c.req("GET", "/api/v1/incidents?status=open")
        items = inc.get("incidents", inc) if isinstance(inc, dict) else inc
        if not items:
            raise SystemExit("no open incident to resolve")
        c.req("POST", f"/api/v1/incidents/{items[0]['id']}/resolve", json_body={})
        print(f"resolved incident {items[0]['id']}")
        return

    # Hosts: every sixth one points at TEST-NET-1, which never answers (down).
    for i in range(1, 0 if a.skip_hosts else a.hosts + 1):
        down = i % 6 == 0
        kind = ["icmp", "icmp,http", "http", "icmp,tcp"][i % 4]
        c.req("POST", "/hosts/api/create", json_body={
            "name": f"{'down' if down else 'up'}-host-{i:02d}", "hostname": f"192.0.2.{i}" if down else a.target,
            "check_type": kind, "port": 80 if "tcp" in kind else None})
    if a.syslog_source and not a.skip_hosts:
        c.req("POST", "/hosts/api/create", json_body={
            "name": "syslog-source", "hostname": a.syslog_source, "check_type": "icmp"})

    c.req("POST", "/api/users", json_body={"username": EXTRA[0], "password": EXTRA[1], "role": "editor"})

    c.req("POST", "/settings/notifications/save", form={
        "notify_enabled": "on", "notify_grace_minutes": "1", "webhook_url": a.webhook})

    c.req("POST", "/rules/add", form={
        "name": "Latency above 500 ms", "source_type": "ping", "field_path": "latency_ms",
        "operator": "gt", "threshold": "500", "severity": "warning", "notify_channels": "webhook"})

    if a.pihole:
        c.req("POST", "/api/integration/pihole/create", json_body={
            "name": "Pi-hole", "host": a.pihole, "api_key": a.pihole_pw, "verify_ssl": False})

    if a.syslog_source:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for i in range(500):
            sev = [3, 4, 6, 6, 6][i % 5]
            msg = f"<{8 + sev}>{time.strftime('%b %d %H:%M:%S')} edge-fw kernel: upgrade-test line {i}"
            s.sendto(msg.encode(), ("127.0.0.1", a.syslog_port))
            time.sleep(0.005)

    tok = c.req("POST", "/api/agents/install-tokens", json_body={"note": "upgrade test", "ttl_hours": 48})
    print(tok["token"])


if __name__ == "__main__":
    sys.exit(main())
