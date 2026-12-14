# CYO Adventure Frontend

React + TypeScript frontend for CYO Adventure.

## Tech Stack

- **React 19** - UI framework
- **TypeScript** - Type safety
- **Vite** - Build tool and dev server
- **Vitest** - Testing framework
- **Axios** - HTTP client
- **ESLint + Prettier** - Code quality

## Quick Start

```bash
# Install dependencies
npm install

# Start development server (http://localhost:3000)
npm run dev

# Run tests
npm run test

# Build for production
npm run build
```

## Development

### Prerequisites

- Node.js 22+
- Backend API running on port 8000

### Available Scripts

| Command                   | Description                      |
| ------------------------- | -------------------------------- |
| `npm run dev`             | Start dev server with HMR        |
| `npm run build`           | Build for production             |
| `npm run preview`         | Preview production build         |
| `npm run test`            | Run tests in watch mode          |
| `npm run test:run`        | Run tests once                   |
| `npm run test:coverage`   | Run tests with coverage          |
| `npm run lint`            | Lint code                        |
| `npm run lint:fix`        | Fix lint issues                  |
| `npm run format`          | Format code with Prettier        |
| `npm run typecheck`       | Run TypeScript type checking     |
| `npm run generate-client` | Generate API client from OpenAPI |

### API Integration

The frontend connects to the backend API. In development, Vite proxies `/api` requests to `http://localhost:8000`.

#### Generate TypeScript API Client

Generate a type-safe API client from the FastAPI OpenAPI schema:

```bash
# Make sure backend is running first
cd .. && uv run uvicorn cyo_adventure.app:app &

# Generate client
npm run generate-client
```

This creates typed API functions in `src/client/`.

### Project Structure

```
frontend/
├── public/              # Static assets
├── src/
│   ├── assets/          # Images, fonts, etc.
│   ├── client/          # Auto-generated API client
│   ├── components/      # React components
│   ├── hooks/           # Custom React hooks
│   ├── test/            # Test setup and utilities
│   ├── App.tsx          # Root component
│   ├── App.css          # Root styles
│   ├── main.tsx         # Entry point
│   └── index.css        # Global styles
├── Dockerfile           # Production Docker image
├── nginx.conf           # Production nginx config
└── vite.config.ts       # Vite configuration
```

## Docker

### Development

```bash
# From project root
docker-compose up frontend
```

### Production

```bash
# Build production image
docker build -t cyo_adventure-frontend .

# Run with custom API URL
docker run -p 80:80 \
  --build-arg VITE_API_URL=https://api.example.com \
  cyo_adventure-frontend
```

## Environment Variables

| Variable                 | Description                              | Default                 |
| ------------------------ | ---------------------------------------- | ----------------------- |
| `VITE_SUPABASE_URL`      | Supabase project URL (required)          | none                    |
| `VITE_SUPABASE_ANON_KEY` | Supabase publishable anon key (required) | none                    |
| `VITE_API_URL`           | Backend API URL, production builds only  | `http://localhost:8000` |
| `VITE_DEBUG`             | Enable debug mode                        | `false`                 |

`VITE_API_URL` is a production build arg: `src/hooks/apiBaseUrl.ts` reads it
only when `import.meta.env.PROD` is true, and dev always goes through Vite's
`/api` proxy. The proxy's own target is a separate compose-level variable,
`DEV_API_PROXY_TARGET` (see the root `.env.example`); the two names are kept
apart so a dev value can never be baked into a production bundle.

**Required before `docker compose up`:** copy the tracked template to the
gitignored real file and fill in the two Supabase values.

```bash
cp frontend/.env.local.example frontend/.env.local
```

This is a prerequisite, not an optional override. `docker-compose.yml` loads
`frontend/.env.local` via `env_file:`, and the frontend service refuses to start
until `VITE_SUPABASE_URL` and `VITE_SUPABASE_ANON_KEY` are set, naming both in
the error. Without them, `src/auth/supabaseClient.ts` throws and the guardian
sign-in chunk dies while the kid surface keeps working, which reads as a broken
console rather than a missing setting.

The entry is marked `required: false` on purpose. Compose resolves `env_file`
when it parses the project rather than when it starts a service, so a hard
requirement would break every `docker compose` command in the repo, including
backend-only ones on a machine that has no reason to own a frontend env file.
The startup check, not the file's presence, is what fails loudly. The same file
also serves as local overrides for a bare `npm run dev`.

## Testing

```bash
# Run tests in watch mode
npm run test

# Run tests once with coverage
npm run test:coverage
```

Tests use Vitest with React Testing Library.

## Real-backend e2e (smoke tier)

Two e2e tiers exist: `chromium` (`e2e/`) mocks the API per test and needs no backend running;
`real-backend` (`e2e-real/`) makes zero mocks and requires the local stack below.

The mocked tier (`npm run test:e2e`, no backend needed) runs in CI on every PR. The
real-backend smoke tier is local-only (it needs Postgres and a seeded uvicorn). Run the
smoke tier below when touching guardian/real-backend flows before opening a PR; you can run
the mocked tier locally too for a fast pre-push check.

```bash
# 1. Postgres (default port 5432 is often taken; pick a free port, 5442+)
DB_PORT=5442 docker compose up -d db

# 2. Seed (schema + family + stories + admin + in-review story)
CYO_ADVENTURE_DATABASE_URL='postgresql+asyncpg://cyo_adventure:password@localhost:5442/cyo_adventure' \
  uv run python scripts/seed_dev_data.py

# 3. Backend (ENVIRONMENT defaults to local)
CYO_ADVENTURE_DATABASE_URL='postgresql+asyncpg://cyo_adventure:password@localhost:5442/cyo_adventure' \
  uv run uvicorn cyo_adventure.app:app --port 8000 &

# 4. Wait for readiness, then run the smoke tier
curl --retry 15 --retry-delay 2 --retry-all-errors -fsS http://localhost:8000/api/v1/health/ready
cd frontend && npm run test:e2e:real
```

If 8000 or the chosen Postgres port are already taken, pick different ones and set
`E2E_BACKEND_URL` so `requireBackend()` checks the right host. Never set `VITE_API_URL` when
building for this tier: Vite bakes it into the client bundle at build time, so the browser
calls the backend directly and bypasses the same-origin preview proxy. For a non-default
backend port, build with `VITE_API_URL` unset, then run `vite preview` separately with
`VITE_API_URL` set only for that process; Playwright reuses the already-running preview server.
When building manually like this, also set the dummy Supabase vars the Playwright webServer
normally provides (`VITE_SUPABASE_URL=https://example.supabase.co`
`VITE_SUPABASE_ANON_KEY=dummy-anon-key-for-e2e-build`); without them the guardian chunk throws
its missing-env guard at load and every guardian smoke test fails on the app error boundary.

Reset between runs (the approve test mutates the database), then repeat steps 2 to 4:

```bash
docker compose down -v db
DB_PORT=5442 docker compose up -d db
```

`test:e2e:real` runs with `--workers=1`: the backend's per-IP rate limiter (100 rpm, burst 10)
trips when two workers share the loopback IP, producing spurious 429s.

## Staging smoke e2e (scheduled + manual)

A third tier, `e2e-staging/`, signs in through the real login form against the already-deployed
staging frontend, backed by the shared staging Supabase project (this repo has no frontend
deploy workflow of its own; homelab-infra builds and ships that image on its own cadence, see
`.github/workflows/trigger-image-build.yml`). It uses the two accounts `scripts/seed_staging.py`
creates (a guardian and an admin) and, in `kid-library-smoke.spec.ts`, mints and revokes a real
device grant to reach the seeded "Test Reader" profile's populated library. Unlike the prod
tier, this one does run unattended in CI (`.github/workflows/e2e-staging.yml`, daily schedule +
manual dispatch): the staging project holds only disposable, idempotent seed fixtures, never
real family data.

```bash
# Local manual run: copy .env.e2e-staging.example to .env.e2e-staging and fill in
# E2E_STAGING_BASE_URL / E2E_STAGING_GUARDIAN_PASSWORD / E2E_STAGING_ADMIN_PASSWORD
# (the passwords must match whatever scripts/seed_staging.py was run with)
# Only when running from OUTSIDE the LAN (the public Cloudflare/Pangolin path, behind Platform
# SSO), also set E2E_STAGING_GATE_TOKEN_ID / E2E_STAGING_GATE_TOKEN (a Pangolin resource access
# token; set both or neither). CI does NOT set them: the self-hosted runner pins the staging
# hostname to Traefik, so the gate is not on its path. While they are set, the KWS
# service-worker spec (kws-public-urls.spec.ts) is skipped, because the token request route
# hides service-worker answers; run that spec from the LAN with them unset. Get the pair in the Pangolin
# dashboard: left sidebar "Shareable Links", create a link for the `cyo-staging` resource
# with "Never expire". The Token ID is 8 characters; the Token is a separate 26-character
# value shown once. They are sent as the P-Access-Token-Id / P-Access-Token headers to the
# staging origin only, so the app's own Authorization: Bearer calls are untouched.
cd frontend && npm run test:e2e:staging
```

See `docs/testing/README.md` for the shared-staging-project environment model and
`docs/testing/coverage-matrix.md` for what this tier does and doesn't cover per journey.

## Production smoke e2e (manual, plus one scheduled workflow)

A third tier, `e2e-prod/`, signs in through the real login form against LIVE production
(`https://cyo.williamshome.family` by default) with a dedicated test account, rather than
mocking or running a local stack. It has its own Playwright config
(`playwright.e2e-prod.config.ts`, no `webServer`, since it targets an already-running
external site).

Because every run authenticates a real account against a live system, CI execution is
default-deny: `requireProdCredentials()` throws whenever `CI` is set. Exactly one audited
exception exists, `.github/workflows/e2e-prod.yml`, which runs the tier daily on cron and
clears `CI` to an empty string for its test-run step. That is an owner-directed decision
recorded in `docs/planning/test-traceability-matrix.md`, not a workaround: any _other_
workflow that clears or unsets `CI` is an unreviewed second override.

```bash
# Preferred: nothing touches disk
infisical run --env=prod -- npm run test:e2e:prod

# Fallback if Infisical is unavailable: copy .env.e2e-prod.example to
# .env.e2e-prod (gitignored) and fill in E2E_PROD_TEST_EMAIL / E2E_PROD_TEST_PASSWORD
npm run test:e2e:prod
```

The current suite (`guardian-admin-smoke.spec.ts`) is a regression guard for the
admin-only-account crash fixed by PR #236: it walks `/guardian`, `/guardian/intake`,
`/guardian/requests`, and `/guardian/profiles` and asserts each renders its real heading
instead of the app's generic error boundary.
