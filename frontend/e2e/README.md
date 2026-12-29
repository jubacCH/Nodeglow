# Playwright suite

End-to-end tests of the main flows against a real stack built from this
checkout: the first-run setup wizard, login, the overview, adding a host and
its check results, the live tail on the Logs page. Every flow runs in four projects: desktop and phone
viewport, each in light and dark. A test fails on any console error, uncaught
exception or failed request (HTTP 4xx/5xx, network error) while it runs.

## Run it

Needs Docker with Compose 2.24 or newer (`compose.e2e.yml` uses `!reset`/`!override`), Node 22 and `npm ci` in `frontend/`. Once:

```sh
cd frontend
npx playwright install chromium
```

Then, one command:

```sh
npm run e2e
```

This builds the images, starts a throwaway stack (compose project
`nodeglow-e2e`, UI on http://127.0.0.1:8100, no fixed container names, no
syslog ports, so it runs next to a real installation), runs the suite and
removes the stack with its data. `E2E_KEEP=1 npm run e2e` keeps the stack;
`bash e2e/stack.sh down` removes it later. Arguments after `npm run e2e --` go
to `playwright test`, e.g. `npm run e2e -- --project desktop-dark`.

| Variable | Default | Meaning |
|---|---|---|
| `E2E_PROJECT` | `nodeglow-e2e` | Compose project name |
| `E2E_PORT` | `8100` | UI port on 127.0.0.1 |
| `E2E_NO_BUILD` | unset | `1`: use the images `<project>-nodeglow` and `<project>-frontend` as they are |
| `E2E_COMPOSE_FILES` | unset | Extra compose override files, space separated |
| `E2E_KEEP` | unset | `1`: leave the stack running after the tests |

Against a stack that is already running: `E2E_BASE_URL=http://127.0.0.1:8100
E2E_SETUP_TOKEN=<token> npm run e2e:run`. The setup test is skipped when the
installation is already set up; the flows then sign in as `admin` with the
password in `helpers.ts`.

## Results

- `e2e/report/`: HTML report with every screenshot attached
  (`npx playwright show-report e2e/report`).
- `e2e/test-results/<test>-<project>/`: the screenshots as PNG, and trace and
  failure screenshot of a failed test (`npx playwright show-trace ...`).

Look at the screenshots, not only at the green tick: the suite catches errors,
not a cut-off label or an unreadable colour.

## Layout

- `stack.sh`, `compose.e2e.yml`: the throwaway stack. `compose.e2e.yml` adds
  `target`, a plain web server that the suite adds as a host and that sends
  a syslog line every two seconds.
- `setup.e2e.ts`: the setup wizard, once per run (project `setup`; the four
  flow projects depend on it).
- `flows.e2e.ts`: the flows, in order, on one signed-in page per project.
- `helpers.ts`: the console/request guard, theme, login, screenshots.

The app keeps its own theme setting instead of following the browser, so the
suite stores light or dark before the page loads (`pinTheme`).
