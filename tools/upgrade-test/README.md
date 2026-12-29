# Upgrade and restore test

Checks that an installation of the last stable release keeps its data when it
is upgraded (both 2.0.0 backend image names, `install.sh` and the UI updater)
and when its backup is restored onto a fresh host. Release evidence for the
"Upgrade … and backup and restore" point of the release checklist.

Every test system is a throwaway Docker-in-Docker container. All of them share
one plain registry on a private network:

```sh
docker network create ut-net
docker run -d --name ut-reg --network ut-net --memory 256m --cpus 0.5 \
  -p 127.0.0.1:21500:5000 registry:2
docker run -d --name ut-a --privileged --network ut-net --memory 4g --cpus 2 \
  -p 127.0.0.1:21080:8000 docker:27-dind --insecure-registry ut-reg:5000
```

## Images

`mirror.py` copies the linux/amd64 image into that registry. Where the test
host has fewer than 65536 subordinate IDs (rootless Docker, and every dind
inside it), it also rewrites uids/gids above 50000 (the frontend image has a
group 65533), or the pull fails with `lchown … invalid argument`:

```sh
R=http://127.0.0.1:21500
for i in nodeglow-backend nodeglow-backend-community nodeglow-frontend nodeglow-updater; do
  python3 -I mirror.py ghcr.io/jubacch/$i:2.0.0 $R/jubacch/$i:2.0.0
done
```

For an unreleased build, push the local images to `$R/raw/...` first and
mirror from there. The copies carry no cosign signatures: `install.sh` needs
`--skip-signature`, and the UI updater (which verifies them and fails closed)
can only be tested against the published images on a host with the full ID
range.

## Steps

1. In the dind: `apk add curl python3`, copy the old release's deploy
   directory in and run its `install.sh --registry ut-reg:5000/jubacch
   --skip-signature -y` (2.0.0: `--edition community` for the second starting
   point).
2. Start a target (`python:3.12-alpine python -m http.server 80`) and a
   Pi-hole (`pihole/pihole`, `FTLCONF_webserver_api_password`) on the
   `nodeglow_default` network, then `seed.py --target <ip> --syslog-source
   <gateway> --pihole http://<ip> --pihole-pw <pw>`. It prints an agent install
   token: run `/install/linux?token=…` in a `debian:12-slim` container on the
   same network (via `http://nodeglow-frontend:3000`) and start
   `/opt/nodeglow/nodeglow-agent` in a restart loop (no systemd there).
3. Wait for incidents (down hosts, syslog error spike), `seed.py --target x
   --resolve-one`, send a second syslog burst for an open one.
4. `CUTOFF=<now> sh counts.sh > before.txt`; upgrade (the new deploy
   directory's `install.sh --registry … --skip-signature -y` without
   `--version`, which would download from GitHub instead); same `CUTOFF` into
   `after.txt`; `diff`. Both runs must exit 0: `counts.sh` stops with an
   error when a query fails or returns nothing.
5. Within 5 minutes the agent downloads the new binary and restarts:
   `sha256sum /opt/nodeglow/nodeglow-agent` against `backend/static/`.
6. Backup as in docs/OPERATIONS.md ("Taking one manually") plus `.env` and
   `data/`; on a fresh dind follow docs/INSTALL.md "Restore onto a fresh host"
   literally; compare `counts.sh` (ClickHouse is not in the backup, by
   design) and the `Encryption key fingerprint` in both backend logs.

Remove every container and the network afterwards.
