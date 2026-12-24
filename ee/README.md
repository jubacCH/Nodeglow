# Nodeglow Enterprise (`ee/`)

This directory holds Nodeglow's commercial features. Its contents are licensed
under the [Nodeglow Enterprise License](LICENSE) (draft, pending legal review),
**not** under the AGPL-3.0 that covers the rest of the repository. See
[`../LICENSING.md`](../LICENSING.md) for the overview.

In short: the code is visible, you may modify it for your own use and run it
for development and testing; production use needs a valid subscription /
license key; redistribution is not permitted.

## What is here

| Feature | Package | Hooks into the core via |
|---|---|---|
| **HA: scheduler leader election** — with `REDIS_URL` set, all backend processes contend for one Redis lease; only the holder runs scheduled jobs | `nodeglow_ee.ha` | scheduler coordinator |
| **Glow** — the AI assistant chat, `POST /api/v1/glow/chat` | `nodeglow_ee.ai.glow` | router |
| **AI postmortems** — drafted when an incident is resolved (manually or by correlation), regenerated via `POST /api/v1/incidents/{id}/postmortem` | `nodeglow_ee.ai.postmortem`, `.postmortem_api` | incident-resolved hook, router |
| **AI daily summary** — daily job and `POST /settings/ai/test-summary` | `nodeglow_ee.ai.daily_summary` | scheduler hook, router |
| **Multi-tenancy** — more than one tenant: lifecycle (create, suspend, resume, delete = 30 days suspended then purge), retention plans, the tenant switcher's data, support access for operators (`/api/tenants`, `/api/support-access`) | `nodeglow_ee.tenancy` | tenancy backend, retention policy, router, scheduler hook |
| **Single sign-on (OIDC) per tenant** — so far the administration only: a tenant admin prepares and checks the tenant's providers (`/api/identity-providers`); nobody can sign in through them until the sign-in flow is released (`nodeglow_ee.sso.SIGN_IN_RELEASED`). See [`docs/specs/2026-11-14-sso-per-tenant-design.md`](../docs/specs/2026-11-14-sso-per-tenant-design.md) | `nodeglow_ee.sso` | router |

Planned: the MSP portal (cross-tenant overview, provider roles; see
[`docs/specs/2026-10-10-multi-tenancy-design.md`](../docs/specs/2026-10-10-multi-tenancy-design.md)),
signing in through SSO (OIDC; SAML later) + SCIM, custom RBAC, on-call escalation, SLA reports per
customer, audit export / SIEM and long audit retention.

Everything else — including the building blocks these features use (data
model, collectors, alerting, the extension points themselves) — belongs in the
AGPL core. If a change is useful to every self-hoster, it goes into the core.
These stay in the core on purpose:

- **AI plumbing**: provider abstraction (`services/ai_client.py`), opt-in and
  provider settings (`services/ai_config.py`, `routers/settings/ai.py`),
  redaction (`services/ai_redaction.py`), the token-usage log and
  `/api/v1/ai/status`. The daily-summary *settings* keys are stored by the
  core settings endpoints as well, so the settings tab keeps one save path.
- **The Redis rate limiter** (`ratelimit.py` on `services/shared_state.py`): a
  security control, not a scale-out feature, and fully separable from the
  leader lock. The lock moved here and reuses the core's Redis client through
  `shared_state.redis_client()`.
- **The frontend.** All UI code stays in `frontend/` under the AGPL. Splitting
  React components across licences and build trees would cost more than it
  protects: the value is the backend logic, and a UI without its endpoints
  does nothing. The UI asks `GET /api/v2/features` and renders enterprise
  pieces only when their flag is true; where a user would look for them
  (Settings → AI, the postmortem card of an incident) it shows one calm
  sentence instead.

## Structure

```
ee/
├── LICENSE                  Nodeglow Enterprise License (draft)
├── README.md                this file
├── .dockerignore            keeps tests and caches out of the image
└── backend/
    ├── pyproject.toml       package "nodeglow-ee"; entry point nodeglow.plugins → nodeglow_ee:plugin
    ├── nodeglow_ee/
    │   ├── __init__.py      EnterprisePlugin.register(registry), the single entry point
    │   ├── ha/              leader_lock.py (Redis / in-memory lease), coordinator.py
    │   ├── ai/              glow.py, postmortem.py, postmortem_api.py, daily_summary.py,
    │   │                    context.py (prompt context), common.py
    │   ├── tenancy/         backend.py (MultiTenancy), lifecycle.py, purge.py, plans.py,
    │   │                    support.py, api.py, jobs.py
    │   └── sso/             config.py, discovery.py, cleanup.py, api.py (OIDC providers)
    └── tests/               collected through backend/pytest.ini (testpaths)
```

`nodeglow_ee` imports core modules (`services.*`, `routers.*`, `models.*`,
`extensions`) the way the core imports them: it runs inside the backend
process with `backend/` on `sys.path`.

## The boundary

The rule is one-way: **`ee/` may depend on the core; the core never depends on
`ee/`.**

- The core must build, start and pass its tests with `ee/` deleted, and
  `backend/tests/test_ee_boundary.py` fails if any core module imports
  `nodeglow_ee`.
- The only core module that knows about `ee/` is the loader
  (`backend/ee_loader.py`), and it treats "nothing found" as normal.
- Core code that `ee/` hooks into exposes a documented extension point in
  `backend/extensions.py`; `ee/` never monkey-patches core internals.
- Database tables owned by `ee/` get their own migrations under `ee/`, so a
  core-only installation never creates them. (The features here today need
  no tables of their own: postmortems use the core `incidents.postmortem`
  column, usage goes to the core `ai_usage_log`.)
- Copying code from `ee/` into the core relicenses it under the AGPL, so it
  needs the owner's decision; copying core code into `ee/` is fine (it stays
  available under the AGPL in the core).

## How the core finds `ee/` (`backend/ee_loader.py`)

When `main.py` is imported it calls `ee_loader.load_plugins()` and then mounts
the routers the plugins registered, after the core routers. Discovery:

1. Python entry points in the group `nodeglow.plugins` (an installed
   package, e.g. `pip install ./ee/backend`).
2. The source tree: `NODEGLOW_EE_PATH` if set, else `../ee/backend` next to
   `backend/`. If it contains `nodeglow_ee/`, that directory goes on
   `sys.path` and `nodeglow_ee.plugin` is registered.

A plugin that fails to import or register is logged and skipped; the core
always starts. The startup log line `Nodeglow edition: community|enterprise`
says which one is running.

**Docker.** `docker-compose.yml` passes `./ee` as the named build context `ee`
(`additional_contexts`, Docker Compose 2.17 or newer). The Dockerfile copies
`ee/backend` to `/opt/nodeglow-ee` and sets `NODEGLOW_EE_PATH`, so the image
built by `docker compose build` or the update sidecar contains every feature.
A plain `docker build backend/` (no `ee` context) falls back to an empty stage
and produces an image without it. The release workflow builds one image,
`nodeglow-backend`, with `ee/`
([docs/INSTALL.md](../docs/INSTALL.md#images)).

## Extension points (`backend/extensions.py`)

`register(registry)` receives `extensions.registry` and may call:

| Call | Effect in the core |
|---|---|
| `add_router(router)` | `app.include_router(router)` after the core routers |
| `add_scheduler_hook(async fn(scheduler))` | awaited in `start_scheduler()` to add jobs |
| `set_scheduler_coordinator(obj)` | if `obj.wants_control()`, `await obj.start(scheduler)` replaces `scheduler.start()`; `obj.stop()` runs on shutdown |
| `on_incident_resolved(async fn(incident_id))` | spawned after a manual or automatic resolve has committed |
| `enable_feature(name)` | flag reported by `GET /api/v2/features` |

`GET /api/v2/features` (session or API key) returns
`{"edition": "community" | "enterprise", "features": {"ha_scheduler": bool,
"ai_assistant": bool, "ai_postmortem": bool, "ai_daily_summary": bool,
"multi_tenancy": bool, "sso": bool}, "installed": {...}}`. A flag in
`features` means the feature is part of this build; no feature needs a key.
`installed` repeats `features` for clients of 2.0. Whether a feature is switched on (e.g. the AI
opt-in) is reported by its own status endpoint.

## Adding an enterprise feature

1. If the core has no extension point where the feature plugs in, add one to
   `backend/extensions.py` first (AGPL, generic, a no-op without plugins) and
   call it from the core. Add the feature's community default to
   `DEFAULT_FEATURES` if the UI needs a flag.
2. Put the logic in a subpackage of `nodeglow_ee` with a
   `register(registry)` function and call it from `EnterprisePlugin.register`
   in `nodeglow_ee/__init__.py`. Keep it off until an operator configures
   it; it needs no key.
3. Tests go in `ee/backend/tests/`; they may use the core fixtures (`db`,
   `tests.test_routers.conftest.make_client`).
4. UI: build it in `frontend/` and gate it with `useFeatures()` /
   `hasFeature(...)` (`frontend/src/lib/features.ts`).
5. Run the backend suite: `python -m pytest -q`.

## Agent

The Rust agent stays entirely in the core; it has no enterprise
variant.

## Contributing

Contributions to `ee/` are welcome under the same [CLA](../CLA.md) as the core.
See [`../CONTRIBUTING.md`](../CONTRIBUTING.md).
