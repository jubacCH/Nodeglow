# Third-party notices

Nodeglow uses the third-party components listed below. Each is licensed under
its own terms; nothing in Nodeglow's licenses changes them. The tables list
the **direct runtime dependencies**; the summaries cover the transitive ones
as well. Transitive dependencies come with their own license files in the
respective package distributions.

Last checked on 2026-12-24 against the pinned/locked versions:

- backend: all packages installed from `backend/requirements.txt`, read with
  `pip-licenses`;
- frontend: the `license` field of every non-dev package in
  `frontend/package-lock.json`;
- agent: `cargo metadata` / `cargo tree` over `agent/Cargo.lock`;
- updater: `go-licenses report` on the pinned tags of docker CLI, compose,
  buildx and cosign that `sidecar/Dockerfile` builds or downloads.

When you add or change a dependency, update this file.

## Compatibility summary

All components are under permissive licenses (MIT, BSD, Apache-2.0, ISC,
Zlib, Unicode, PSF and similar), under weak copyleft licenses (LGPL, MPL-2.0)
or offer a GPL-compatible choice. All of them are compatible with
distributing Nodeglow under the AGPL-3.0-only. Points to watch:

| Component | License | Status |
|---|---|---|
| **Ookla Speedtest CLI** | Proprietary (Ookla EULA) | **Not bundled by default.** The backend image installs it only when built with `BUNDLE_OOKLA=1`; such an image must not be redistributed. Without it, the integration falls back to the Apache-2.0 `speedtest-cli` package. Operators who opt in accept Ookla's terms themselves. |
| **MaxMind GeoLite2 database** | GeoLite2 EULA (MaxMind) | **Not redistributed.** The backend downloads it at runtime with the operator's own MaxMind license key; the operator is bound by MaxMind's terms. Nodeglow ships only the Apache-2.0 `maxminddb` reader. |
| `asyncssh` (backend, agent deployment over SSH) | EPL-2.0 OR GPL-2.0-or-later | Compatible; used under the GPL-2.0-or-later option, which allows combination with the AGPL-3.0. |
| `ldap3` (backend) | LGPL-3.0 | Compatible. Used unmodified as a separate library; if it is modified, the modified version must be provided under the LGPL. |
| `certifi` (transitive, backend) | MPL-2.0 | Compatible. Used unmodified; its source is available from PyPI. |
| `sharp` / `libvips` (transitive, Next.js image optimisation) | Apache-2.0 / LGPL-3.0-or-later | Compatible. Shipped as separate, dynamically loaded prebuilt binaries. |
| `dompurify` (transitive, via `isomorphic-dompurify`) | MPL-2.0 OR Apache-2.0 | Compatible; used under Apache-2.0. |
| `caniuse-lite` (transitive, build-time data) | CC-BY-4.0 | Compatible; attribution via its package. |
| `lru-cache` (transitive, frontend) | BlueOak-1.0.0 | Compatible (permissive). |
| `webpki-roots` (transitive, Rust agent) | CDLA-Permissive-2.0 | Compatible (permissive data license; keep its notice). |
| `icu_*`, `zerovec`, `yoke` and related crates (transitive, Rust agent) | Unicode-3.0 | Compatible (permissive). |
| `ring` (transitive, Rust agent) | Apache-2.0 AND ISC | Compatible. |
| Go modules inside the updater's docker CLI, compose, buildx and cosign (e.g. `hashicorp/hcl`, `hashicorp/vault/api`) | MPL-2.0 for some, the rest permissive | Compatible. These are separate, unmodified programs in the updater image, not linked with Nodeglow. |
| Font Figtree (`@fontsource-variable/figtree` in the frontend build, `site/assets/figtree.woff2` on the website) | SIL Open Font License 1.1 | Compatible. Redistributed unmodified; the OFL travels with the npm package and as `site/assets/figtree-LICENSE.txt`. |
| `anthropic` SDK | Apache-2.0 | Compatible. Using the Anthropic API is subject to Anthropic's own terms, accepted by whoever supplies the API key. |

The prebuilt agent binaries in `backend/static/` statically link all their
Rust crates (215 packages for the Linux build). Their MIT/BSD/Apache/ISC
attribution requirements apply to those binaries.

## Backend (`backend/requirements.txt`)

| Package | Version | License |
|---|---|---|
| fastapi | 0.136.3 | MIT |
| starlette | 1.11.2 | BSD-3-Clause |
| uvicorn[standard] | 0.58.0 | BSD-3-Clause |
| sqlalchemy[asyncio] | 2.1.10 | MIT |
| jinja2 | 3.1.6 | BSD-3-Clause |
| python-multipart | 0.0.37 | Apache-2.0 |
| apscheduler | 3.11.3 | MIT |
| cryptography | 51.0.1 | Apache-2.0 OR BSD-3-Clause |
| asyncssh | 2.25.0 | EPL-2.0 OR GPL-2.0-or-later |
| PyJWT | 2.15.1 | MIT |
| httpx | 0.29.0 | BSD-3-Clause |
| asyncpg | 0.32.0 | Apache-2.0 |
| bcrypt | 5.1.0 | Apache-2.0 |
| aiosmtplib | 5.1.3 | MIT |
| speedtest-cli | 2.1.3 | Apache-2.0 |
| alembic | 1.20.1 | MIT |
| psutil | 7.2.2 | BSD-3-Clause |
| clickhouse-connect | 0.9.1 | Apache-2.0 |
| maxminddb | 3.3.0 | Apache-2.0 |
| anthropic | 2.23.0 | Apache-2.0 |
| ldap3 | 2.9.1 | LGPL-3.0 |
| google-re2 | 1.1.20251105 | BSD-3-Clause (the wheel links Abseil, Apache-2.0) |
| redis | 8.2.1 | MIT (Python client only; no Redis server is shipped) |
| prometheus-client | 0.27.0 | Apache-2.0 AND BSD-2-Clause |
| opentelemetry-api | 1.45.2 | Apache-2.0 |
| opentelemetry-sdk | 1.45.2 | Apache-2.0 |
| opentelemetry-exporter-otlp-proto-http | 1.45.2 | Apache-2.0 |
| opentelemetry-instrumentation-fastapi | 0.66b2 | Apache-2.0 |
| opentelemetry-instrumentation-sqlalchemy | 0.66b2 | Apache-2.0 |
| opentelemetry-instrumentation-httpx | 0.66b2 | Apache-2.0 |

All 80 installed packages: MIT, BSD-2/3-Clause, Apache-2.0 (alone or
combined with BSD/MIT), PSF-2.0 (`typing_extensions`, `greenlet` together with
MIT), MIT-0 (`cffi`), plus the three packages in the summary table
(`asyncssh`, `ldap3`, `certifi`).

The sidecar and the Python agents (`backend/static/*.py`) use the Python
standard library only.

## Frontend (`frontend/package.json` dependencies)

Versions as resolved in `frontend/package-lock.json`.

| Package | Version | License |
|---|---|---|
| @fontsource-variable/figtree | 5.3.1 | OFL-1.1 |
| @tanstack/react-query | 5.108.9 | MIT |
| clsx | 2.1.1 | MIT |
| cmdk | 1.1.1 | MIT |
| echarts | 6.1.0 | Apache-2.0 |
| framer-motion | 15.0.3 | MIT |
| isomorphic-dompurify | 4.10.0 | MIT |
| lucide-react | 1.94.0 | ISC |
| next | 15.5.31 | MIT |
| qrcode-generator | 2.0.4 | MIT |
| react | 19.3.1 | MIT |
| react-dom | 19.3.1 | MIT |
| tailwind-merge | 3.7.3 | MIT |
| zustand | 5.1.0 | MIT |

Across all 127 non-dev packages in the lockfile: MIT 80, Apache-2.0 17,
LGPL-3.0-or-later 10 and mixed Apache/LGPL 4 (all `sharp`/`libvips`
platform binaries), ISC 4, 0BSD 3, BSD-3-Clause 3, BSD-2-Clause 2, and one
each of OFL-1.1, CC-BY-4.0, MPL-2.0 OR Apache-2.0 and BlueOak-1.0.0.

## Agent (`agent/Cargo.toml` dependencies)

Versions as resolved in `agent/Cargo.lock`.

| Crate | Version | License |
|---|---|---|
| tokio | 1.55.0 | MIT |
| reqwest | 0.12.28 | MIT OR Apache-2.0 |
| serde | 1.0.230 | MIT OR Apache-2.0 |
| serde_json | 1.0.157 | MIT OR Apache-2.0 |
| sha2 | 0.11.3 | MIT OR Apache-2.0 |
| tracing | 0.1.45 | MIT |
| tracing-subscriber | 0.3.24 | MIT |
| hostname | 0.4.2 | MIT |
| clap | 4.6.10 | MIT OR Apache-2.0 |
| hex | 0.4.3 | MIT OR Apache-2.0 |
| jiff | 1.1.1 | Unlicense OR MIT |
| anyhow | 1.0.105 | MIT OR Apache-2.0 |
| ed25519-dalek | 3.0.0 | BSD-3-Clause |
| russh | 0.65.1 | Apache-2.0 |
| sysinfo (Windows only) | 0.32.1 | MIT |
| winresource (Windows build only) | 0.1.34 | MIT |

All crates in the lockfile (every platform, including build-only crates) are
under MIT and/or Apache-2.0, Unlicense, ISC, Zlib, BSD-1/3-Clause, BSL-1.0
(as an alternative to Apache-2.0), Unicode-3.0 or CDLA-Permissive-2.0.

## Updater image (`sidecar/Dockerfile`)

The updater bundles these programs next to its standard-library Python code:

| Program | Version | License | Go modules inside |
|---|---|---|---|
| docker CLI (static binary from download.docker.com) | 29.10.2 | Apache-2.0 | Apache-2.0, BSD, MIT |
| docker compose (built from source) | 5.8.1 | Apache-2.0 | Apache-2.0, BSD, MIT, one MPL-2.0 |
| docker buildx (built from source) | 0.39.1 | Apache-2.0 | Apache-2.0, BSD, MIT, ISC, Unicode-DFS-2016, four MPL-2.0 |
| cosign (built from source) | 3.1.7 | Apache-2.0 | Apache-2.0, BSD, MIT, ISC, ten MPL-2.0 |

Modules `go-licenses` could not classify were checked by hand: `in-toto`,
`gotest.tools`, `cyberphone/json-canonicalization`, `bufbuild/protovalidate`
and `alibabacloud-go/cr-20160607` (license stated in its README) are all
Apache-2.0.

## Container images

The Nodeglow images build on `python:3.12-slim` (backend), `python:3.15-slim`
(updater) and `node:22-alpine` (frontend). They contain Debian/Alpine
packages under their own licenses (including GPL components such as `git` in
the updater and `iputils-ping` in the backend); these are separate programs, and anyone redistributing built images must comply
with those package licenses as well.

The compose files pull `postgres:16-alpine` (PostgreSQL License) and
`clickhouse/clickhouse-server` (Apache-2.0) from their publishers. The
offline bundle (`scripts/make-offline-bundle.sh`) contains saved copies of
both, plus the ClickHouse LTS images an upgrade from 24.8 passes through
(25.3, 25.8 and 26.3, Apache-2.0), so whoever hands out a bundle
redistributes them under those licenses.

## AGPL §13

Section 13 of the AGPL-3.0 requires that users who interact with a
**modified** version of Nodeglow over a network are offered the
Corresponding Source of that version. Anyone running a modified Nodeglow for
others must therefore make the exact source of the running version
(including local modifications) available, e.g. as a tag or commit in a
public repository, and point users to it.
