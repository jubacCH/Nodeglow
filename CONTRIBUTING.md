# Contributing to Nodeglow

Thanks for helping. Bug reports, fixes, integrations and docs are all welcome.

## Before you start

- **Bug reports and feature wishes:** use the issue forms under
  [New issue](https://github.com/jubacCH/Nodeglow/issues/new/choose). The bug
  form asks for the version, install type, OS and Docker version, steps and
  logs — remove passwords, tokens and addresses from logs before posting.
  Questions about setup are often answered in the [docs](docs/README.md).
- **Bugs and small fixes:** open a pull request directly, or an issue first if
  you're unsure it's a bug.
- **Larger changes** (new integrations, schema changes, new pages): open an
  issue describing the idea first, so we can agree on the approach before you
  invest the time.
- **Security issues:** do not open a public issue. Use GitHub's private
  vulnerability reporting ("Security" tab → "Report a vulnerability"); see
  [SECURITY.md](SECURITY.md).

## Licensing of contributions

Nodeglow is licensed under the AGPL-3.0-only (see
[`LICENSING.md`](LICENSING.md)), and so is every contribution: you keep your
copyright, and your change is licensed to everyone under the same terms as
the rest of the project. There is no contributor license agreement to sign.

What every commit needs is a **sign-off**, the `Signed-off-by:` line of the
[Developer Certificate of Origin](https://developercertificate.org/) (DCO).
With it you certify that you wrote the change, or otherwise have the right to
submit it under the project's license:

```bash
git commit -s -m "fix: …"
# adds: Signed-off-by: Your Name <you@example.com>
```

The e-mail address in it must be the commit author's (`git config
user.email`). A CI check ("DCO") looks at every commit of a
pull request. It runs `scripts/check-dco.sh` as it is on the target branch, so
a change to that script takes effect once it is merged; changes to the
checker or to `.github/workflows/dco.yml` get a careful review. Commits made in
the GitHub web interface (for example an accepted review suggestion) need a
sign-off too. A merge commit needs one only if it carries changes of its own
(a resolved conflict or extra edits); a plain `git merge main` or GitHub's
"Update branch" merge passes without. Forgot the sign-off?
Add it to the commits of your branch and push again:

```bash
git rebase --signoff origin/main   # or: git commit --amend -s --no-edit
git push --force-with-lease
```

Don't submit code you copied from elsewhere unless its license is compatible
with the AGPL-3.0 (MIT, BSD, Apache-2.0, ISC and similar), and say where it
came from in the pull request. New dependencies need the same check — add
them to [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

## Development setup

See the [README](README.md#run-from-source) for running the stack from a
checkout with Docker Compose, and [docs/README.md](docs/README.md) for the
documentation index.

| Part | Location | Stack |
|---|---|---|
| Backend | `backend/` | Python 3.12, FastAPI, SQLAlchemy 2, Alembic (migrations in `backend/alembic/versions/`) |
| HA, AI, multi-tenancy, SSO | `backend/features/` | Python, plugged into the core through `backend/extensions.py` |
| Frontend | `frontend/` | Next.js 15, React 19, TypeScript, Tailwind, Node 22 — see [frontend/README.md](frontend/README.md) |
| Agent | `agent/` | Rust (stable, MSRV in `Cargo.toml`) |
| Sidecar | `sidecar/` | Python update orchestrator (git and image mode) |

UI changes follow the design system in
[docs/design/04-design-system.md](docs/design/04-design-system.md); new pages
are registered in `frontend/src/lib/navigation.ts`. Changed environment
variables belong in the
[configuration reference](docs/OPERATIONS.md#configuration-reference), changed
API behaviour in [docs/API.md](docs/API.md), user-visible changes in the
`[Unreleased]` section of [CHANGELOG.md](CHANGELOG.md).

## Tests and checks

Run the checks for the part you changed before opening a pull request; CI
runs the same ones.

```bash
# Backend
cd backend
pip install -r requirements-dev.txt
pytest -q
NG_SHIFT_DAYS=30 python -m pytest -p tests.clockshift -q   # the suite, 30 days from now
ruff check .                                   # CI pins ruff==0.17.0

# Sidecar (from the repo root)
ruff check --config backend/ruff.toml sidecar
cd sidecar && python -m pytest tests -q

# Frontend
cd frontend
npm ci
npx tsc --noEmit
npm run lint
npm run test
npm run build

# Agent
cd agent
cargo build --release
cargo test --release
cargo fmt --check && cargo clippy               # recommended, not yet in CI
```

CI also runs the backend tests that need a real database: the ClickHouse
tests (`tests/test_live_clickhouse.py`) against the ClickHouse version of
`docker-compose.yml`, and the PostgreSQL migration and row-level security
tests; locally they are skipped unless `NODEGLOW_TEST_CLICKHOUSE_URL` or
`NODEGLOW_PG_TEST_URL` points at a server (see the
`clickhouse-live` and PostgreSQL jobs in
[`.github/workflows/ci.yml`](.github/workflows/ci.yml) for how they are
started). It renders both compose files (`docker compose config`) and runs
`shellcheck -s sh scripts/*.sh` and `sh scripts/test-check-dco.sh`.

The main flows (setup, login, overview, adding a host, the Logs live tail)
have a Playwright suite in `frontend/e2e/` that builds and starts a
throwaway stack, desktop and phone, light and dark. It is not part of CI;
run it for UI changes:

```bash
cd frontend
npx playwright install chromium   # once
npm run e2e
```

Details and variables: [frontend/e2e/README.md](frontend/e2e/README.md).

Add or update tests with your change — a bug fix should come with a test
that fails without it. Database changes need an Alembic migration.

## Commit style

Commits follow [Conventional Commits](https://www.conventionalcommits.org/):

```
<type>(<optional scope>): <summary in imperative mood, lowercase>

Why the change is needed and what it does, wrapped at ~72 columns.
Mention measurable effects where relevant (e.g. "~670 ms -> ~140 ms").

Signed-off-by: Your Name <you@example.com>
```

Common types: `feat`, `fix`, `perf`, `refactor`, `docs`, `test`, `ci`,
`chore` (e.g. `chore(deps): …`). Keep one logical change per commit, and keep
pull requests focused — unrelated cleanups go in a separate pull request.

## Pull requests

- Describe what changed and why, and how you tested it.
- Include screenshots for UI changes — with demo data, never real hostnames,
  IP addresses or credentials.
- Keep the PR up to date with `main`; the maintainer may squash on merge.
