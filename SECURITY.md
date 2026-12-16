# Security policy

## Supported versions

The main branch is the only supported version. The project has no releases.

## What is online and what is not

- **The public site,** https://omnalynt.vercel.app, is static files built from one saved run. It has no backend, database or key online, and it cannot take a file or start a run.
- **The backend is not deployed.** It runs only on a developer's own computer, started on 127.0.0.1, and its agent work stays off unless it is turned on for one session ([docs/infrastructure.md](docs/infrastructure.md#run-locally)).

## Reporting a vulnerability

Please report it privately, through GitHub's private vulnerability reporting:

1. Open the repository's **Security and quality** tab. If it is not shown, open the dropdown menu and click it there.
2. Click **Report a vulnerability**.

The repository's security page: https://github.com/rahult777/data-analysis-agent/security

Please do not open a public issue for a vulnerability.

## Known and accepted: no need to report

- npm audit's findings for Next.js 14.2.35 and for development-only packages. The public site serves static files with no server code online, and the development packages are not shipped. The upgrades are planned in [tasks.md](tasks.md), under "Next.js upgrade".
- The backend's web-stack advisories (starlette 0.37.2), while the backend runs only locally. The upgrade is planned in [tasks.md](tasks.md).
- Custom-question code execution is not isolated from the server's files or network and has no enforced time or resource limit (errors.md, 2026-10-05). It is reachable only on a local backend with agent work turned on, and public interactive use needs both fixed first.
- The backend's other open findings are logged in [errors.md](errors.md), its deferred dependency advisories in decisions.md (2026-11-14), and the backend is not deployed.
