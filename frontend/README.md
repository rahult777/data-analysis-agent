# Omnalynt: the frontend

The web app of [Omnalynt](../README.md): Next.js 14 (App Router), TypeScript, Tailwind CSS 3 and Base UI.

## Two modes

The mode is fixed at build time by `NEXT_PUBLIC_DATA_SOURCE` (lib/mode.ts):

- **Local**, the default: the app for the local backend at `NEXT_PUBLIC_API_URL` (`http://localhost:8000` when it is unset), with the upload, the live progress, the pause questions, the results and custom questions.
- **Public snapshot** (`npm run build:public`): a static export of the saved run in `snapshot/` into `out/`, which makes no API request. It needs `NEXT_PUBLIC_SITE_URL` and `NEXT_PUBLIC_GITHUB_URL`. This is the build Vercel deploys.

## Setup

Node 24 (the repository's `.nvmrc`). In `frontend/`:

1. For local mode, copy `.env.example` to `.env.local`.
2. Run `npm ci`. `.npmrc` sets `ignore-scripts=true`, so no package's install script runs.

The backend's setup is in [docs/infrastructure.md](../docs/infrastructure.md#run-locally).

## Commands

| Command | What it does |
|---|---|
| `npm run dev` | Local mode under `next dev`, on 127.0.0.1 |
| `npm run build` | The local build |
| `npm start` | Serves the local build, on 127.0.0.1 |
| `npm run build:public` | The public snapshot build: `next build` with `NEXT_PUBLIC_DATA_SOURCE=snapshot`, then the chart files copied into `out/demo/charts/` |
| `npm run lint` | ESLint, through `next lint` |
| `npm run test:unit` | Unit tests, with Node's built-in test runner |
| `npm run test:e2e` | Playwright: the local app with every API call route-mocked (`next dev` on port 3100) |
| `npm run test:e2e:public` | Playwright: the public build of the synthetic fixture in `e2e/fixtures/snapshot/`, served on port 3200 with vercel.json's headers |
| `npm run test:e2e:snapshot` | Playwright: the public build of the committed snapshot, served the same way on port 3201 |
| `npm run test:builds` | Five broken snapshots, each of which must fail the build with its own message |

## End-to-end tests

Run `npx playwright install chromium` once before the first e2e run. No backend is needed: the local suite mocks every API call, and the two public suites build and serve static files. The builds and the three e2e suites share `.next` and `out/`, so run them one after the other. More in [docs/ui-and-frontend.md](../docs/ui-and-frontend.md#end-to-end-tests-playwright).

## The live check

Two commands check the deployed site: [docs/infrastructure.md](../docs/infrastructure.md), "The live check".

## More

- [The project's README](../README.md)
- [docs/ui-and-frontend.md](../docs/ui-and-frontend.md): the UI specification
- [docs/infrastructure.md](../docs/infrastructure.md#run-locally): running it locally
