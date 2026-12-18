# DAClaw Agent — Web UI

Browser-based dashboard for managing DAClaw Agent configuration, API keys, and monitoring active sessions.

DaraOS chat opens at `/`. Use Feishu sign-in when enabled for the deployment, or connect with a deployment-issued Harness token. The permanent Dara conversation at `/chat/dara`, projects, and message history are read from Harness. Personal model API keys are stored on the server.

Select **数据专家** and use **＋** to choose tables from local files or project sources. The composer uses the table limit reported by the deployment. The local overview adapter accepts one table.

In a connected workspace, **科研 → 评测** opens `/research/evaluations`. Bookmarks to `/research/evaluations/formal` open the same page. The managed desktop app can select a dataset, choose a range, confirm usage and open the local result folder. Browsers only show the current account's available scores. The old tabs are limited to the disconnected demo. See the [workbench contract](../src/harness/README.md#research-evaluation-api) and [score import instructions](../docker/harness/README.md#score-import).

Set `VITE_DARA_HARNESS=0` before dev or build to use the standalone browser demo with IndexedDB, demo accounts, and the synthetic order table. [Connected Web configuration and verification](../docs/plans/2026-12-09-dara-web-integration.md)

## Stack

- **Vite** + **React 19** + **TypeScript**
- **Tailwind CSS v4** with custom dark theme
- **shadcn/ui**-style components (hand-rolled, no CLI dependency)

## Development

```bash
# From the repository root, after configuring PostgreSQL, policy and storage
export PYTHONPATH=src
python -m harness.storage.migrate upgrade
python -m harness.api --with-worker --with-scheduler --port 8190

# In another terminal, start the Vite dev server (with HMR + API proxy)
cd web/
npm ci
DARA_HARNESS_API_TARGET=http://127.0.0.1:8190 npm run dev -- --host 127.0.0.1 --port 5187 --strictPort
```

The Vite dev server proxies `/api/harness` to `DARA_HARNESS_API_TARGET` (default `http://127.0.0.1:8090`). The separate legacy dashboard uses port 9119. See the [PowerShell setup](../docs/plans/2026-12-09-dara-web-integration.md), [Feishu login and Harness configuration](../src/harness/README.md) and [current feature checklist](../docs/plans/2026-12-10-web-coverage-handoff.md).

In the default Web build, old `/data-agent` and `/etl` bookmarks open the Data Expert composer. The developer demo launcher `scripts/demo/start.sh` sets `VITE_LEGACY_DATA_WORKSPACES=1` for its Vite process to keep the original experiment pages accessible. The separate Harness entry and build are independent of these redirects.

With the dev server running, verify browser persistence, account switching, and narrow toolbar controls with `node --test tests/dara-persistence.mjs`. The test resolves an existing `playwright-core` installation from the Web project or the absolute `package.json` path in `DARA_PLAYWRIGHT_RESOLVE_FROM`. Set `DARA_CHROMIUM` to use an installed Chromium executable, and `DARA_WEB_ORIGIN` to test a different local port.

### Authentication

A manually entered Harness token is kept in the current tab's same-origin `sessionStorage` so it can be revalidated on reload. A conversation opened by the app in a new window receives its own copy. Any script executing on the same origin, including code introduced by XSS or a compromised third-party script, can read the token. Signing out clears the current tab's copy. Deployment-side rotation or removal revokes the token itself.

Feishu OAuth and the optional loopback pairing use separate `HttpOnly` session cookies. Scripts cannot read those cookie values but can still make authenticated same-origin requests. See [session lifetimes, revocation, and deployment boundaries](../docs/plans/2026-12-09-dara-web-integration.md#网页认证与信任边界).

## Build

```bash
npm run build
```

This outputs to `../daclaw_cli/web_dist/`, which the FastAPI server serves as a static SPA. The built assets are included in the Python package via `pyproject.toml` package-data.

## Structure

```
src/
├── components/ui/   # Reusable UI primitives (Card, Badge, Button, Input, etc.)
├── lib/
│   ├── api.ts       # API client — typed fetch wrappers for all backend endpoints
│   └── utils.ts     # cn() helper for Tailwind class merging
├── pages/
│   ├── StatusPage   # Agent status, active/recent sessions
│   ├── ConfigPage   # Dynamic config editor (reads schema from backend)
│   └── EnvPage      # API key management with save/clear
├── workspace/       # DaraOS chat and its local sample reply boundary (chatState.ts)
├── App.tsx          # Routes and legacy dashboard layout
├── main.tsx         # React entry point
└── index.css        # Tailwind imports and theme variables
```
