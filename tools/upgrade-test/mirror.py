#!/usr/bin/env python3
"""Copy a container image between registries, remapping high uids/gids.

Test systems with a small user namespace (rootless Docker with fewer than
65536 subordinate IDs, Docker-in-Docker inside such a host) cannot unpack
layers that own files with IDs above their range: the frontend image has a
group 65533. This copies the linux/amd64 image of SRC to DST and rewrites
every uid/gid above --max-id to --to-id in the layers that need it (and in
/etc/passwd and /etc/group, so the image's users stay consistent). Layers
without such IDs are copied unchanged. Several IDs can end up as the same
one (with the defaults, nogroup 65533 becomes 1001, which the image may
already use); that is fine for a test installation.

The copy carries no signatures: the UI updater (which verifies them) cannot
be tested against it. install.sh with --registry can.

    mirror.py ghcr.io/jubacch/nodeglow-frontend:2.0.0 \
        http://127.0.0.1:21500/jubacch/nodeglow-frontend:2.0.0

Sources: https://ghcr.io/... (anonymous pull token) or http://host:port/...
(plain registry, e.g. one you pushed a local build to). Standard library only.
"""
import argparse
import gzip
import hashlib
import io
import json
import re
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request

MANIFEST_TYPES = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


def parse_ref(ref):
    if "://" not in ref:
        ref = "https://" + ref
    u = urllib.parse.urlsplit(ref)
    path = u.path.lstrip("/")
    m = re.match(r"^(.+?)(?::([\w.-]+))?$", path)
    return f"{u.scheme}://{u.netloc}", m.group(1), m.group(2) or "latest"


class Registry:
    def __init__(self, base, repo):
        self.base, self.repo, self.token = base, repo, None

    def _req(self, method, url, data=None, headers=None, tries=2):
        req = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}))
        if self.token:
            # Unredirected: urllib would otherwise send the token on to the
            # host a blob redirect points at (GHCR's CDN).
            req.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            return urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            if tries > 0 and self.token and e.code in (401, 403):
                # The token expired during a long copy (GHCR answers 403):
                # drop it, the retry gets a fresh challenge.
                self.token = None
                return self._req(method, url, data, headers, tries - 1)
            if tries > 0 and e.code == 401 and "Bearer" in e.headers.get("WWW-Authenticate", ""):
                self._login(e.headers["WWW-Authenticate"])
                return self._req(method, url, data, headers, tries - 1)
            raise

    def _login(self, challenge):
        params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        q = urllib.parse.urlencode({k: v for k, v in params.items() if k != "realm"})
        with urllib.request.urlopen(f"{params['realm']}?{q}", timeout=60) as r:
            body = json.load(r)
        self.token = body.get("token") or body.get("access_token")

    def manifest(self, ref):
        with self._req("GET", f"{self.base}/v2/{self.repo}/manifests/{ref}",
                       headers={"Accept": MANIFEST_TYPES}) as r:
            return r.headers.get("Content-Type"), r.read()

    def blob(self, digest):
        with self._req("GET", f"{self.base}/v2/{self.repo}/blobs/{digest}") as r:
            data = r.read()
        if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
            raise SystemExit(f"digest mismatch for {digest}")
        return data

    def has_blob(self, digest):
        try:
            self._req("HEAD", f"{self.base}/v2/{self.repo}/blobs/{digest}").close()
            return True
        except urllib.error.HTTPError:
            return False

    def put_blob(self, data):
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        if self.has_blob(digest):
            return digest
        with self._req("POST", f"{self.base}/v2/{self.repo}/blobs/uploads/", data=b"") as r:
            loc = r.headers["Location"]
        loc = urllib.parse.urljoin(self.base + "/", loc)
        sep = "&" if "?" in loc else "?"
        self._req("PUT", f"{loc}{sep}digest={digest}", data=data,
                  headers={"Content-Type": "application/octet-stream"}).close()
        return digest

    def put_manifest(self, tag, media_type, data):
        self._req("PUT", f"{self.base}/v2/{self.repo}/manifests/{tag}", data=data,
                  headers={"Content-Type": media_type}).close()


def remap_ids_text(text, max_id, to_id):
    """Rewrite numeric uid/gid fields in /etc/passwd or /etc/group."""
    out = []
    for line in text.splitlines(keepends=True):
        parts = line.split(":")
        for i in (2, 3):
            if len(parts) > i and parts[i].isdigit() and int(parts[i]) > max_id:
                parts[i] = str(to_id)
        out.append(":".join(parts))
    return "".join(out)


def remap_layer(raw, max_id, to_id):
    """Return (new gzip blob, new diff_id) or None if the layer needs no change."""
    plain = gzip.decompress(raw)
    with tarfile.open(fileobj=io.BytesIO(plain), mode="r:") as tf:
        members = tf.getmembers()
        if not any(m.uid > max_id or m.gid > max_id or
                   m.name.lstrip("./") in ("etc/passwd", "etc/group") for m in members):
            return None
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:", format=tarfile.PAX_FORMAT) as out:
            for m in members:
                f = tf.extractfile(m) if m.isfile() else None
                data = f.read() if f else None
                if m.uid > max_id:
                    m.uid = to_id
                if m.gid > max_id:
                    m.gid = to_id
                if data is not None and m.name.lstrip("./") in ("etc/passwd", "etc/group"):
                    data = remap_ids_text(data.decode(), max_id, to_id).encode()
                    m.size = len(data)
                out.addfile(m, io.BytesIO(data) if data is not None else None)
    new_plain = buf.getvalue()
    diff_id = "sha256:" + hashlib.sha256(new_plain).hexdigest()
    return gzip.compress(new_plain, compresslevel=1, mtime=0), diff_id


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src")
    ap.add_argument("dst", nargs="+", help="one or more destinations (e.g. an alias name)")
    ap.add_argument("--max-id", type=int, default=50000)
    ap.add_argument("--to-id", type=int, default=1001)
    a = ap.parse_args()

    sbase, srepo, stag = parse_ref(a.src)
    src = Registry(sbase, srepo)
    mtype, body = src.manifest(stag)
    man = json.loads(body)
    if "manifests" in man:
        pick = [m for m in man["manifests"]
                if m.get("platform", {}).get("os") == "linux"
                and m.get("platform", {}).get("architecture") == "amd64"]
        if not pick:
            raise SystemExit("no linux/amd64 image in the index")
        mtype, body = src.manifest(pick[0]["digest"])
        man = json.loads(body)

    config = json.loads(src.blob(man["config"]["digest"]))
    layers, changed = [], 0
    blobs = {}
    for i, layer in enumerate(man["layers"]):
        raw = src.blob(layer["digest"])
        if "gzip" not in layer["mediaType"]:
            raise SystemExit(f"unsupported layer type {layer['mediaType']}")
        res = remap_layer(raw, a.max_id, a.to_id)
        if res:
            raw, config["rootfs"]["diff_ids"][i] = res
            changed += 1
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        blobs[digest] = raw
        layers.append({**layer, "digest": digest, "size": len(raw)})
    cfg = json.dumps(config, separators=(",", ":")).encode()
    new_man = {**man, "layers": layers,
               "config": {**man["config"], "digest": "sha256:" + hashlib.sha256(cfg).hexdigest(),
                          "size": len(cfg)}}
    new_man.pop("annotations", None)
    new_body = json.dumps(new_man, separators=(",", ":")).encode()

    for d in a.dst:
        dbase, drepo, dtag = parse_ref(d)
        dst = Registry(dbase, drepo)
        for raw in blobs.values():
            dst.put_blob(raw)
        dst.put_blob(cfg)
        dst.put_manifest(dtag, man.get("mediaType") or mtype, new_body)
        print(f"{a.src} -> {d}: {len(layers)} layers, {changed} remapped")


if __name__ == "__main__":
    sys.exit(main())
