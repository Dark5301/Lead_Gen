# LeadGen operator console (LG-012)

A private, single-operator Next.js front end for the LeadGen API. The browser
talks only to this server (`/api/bff/*`); this server holds the API key.

## Run with Docker Compose

From the repository root:

```sh
cp ui.env.example ui.env      # then set UI_BASIC_AUTH_PASSWORD (24+ characters)
openssl rand -base64 33       # a suitable password
openssl rand -hex 32          # a suitable LEADGEN_API__API_KEY
```

Put `LEADGEN_API__API_KEY=<key>` (32+ characters) in the root `.env`. Compose
passes it to the `ui` service as `LEADGEN_API_KEY`. Because Compose interpolates
the whole file, **every** `docker compose` command now needs that value and a
`ui.env` file.

```sh
docker compose up -d --build
open http://127.0.0.1:3000
```

## Environment

| Variable | Rule | Default |
|---|---|---|
| `LEADGEN_API_URL` | API base URL | `http://api:8000` |
| `LEADGEN_API_KEY` | 32+ characters, server only | none |
| `UI_BASIC_AUTH_USER` | 3 to 64 characters, no `:` | none |
| `UI_BASIC_AUTH_PASSWORD` | 24+ characters | none |
| `UI_ALLOWED_ORIGINS` | comma-separated origins, no paths | `http://127.0.0.1:3000,http://localhost:3000` |

The server exits at startup, naming the bad variables (never their values), if
these rules are not met.

## Remote access

Both published ports are bound to `127.0.0.1`. Keep it that way, and put an
authenticated private path in front instead.

**Tailscale** (private to your tailnet, HTTPS included):

```sh
tailscale serve --bg 3000
```

**Cloudflare Access**: point a Cloudflare Tunnel at `http://127.0.0.1:3000` and
protect the hostname with an Access policy that admits only you. Create the
policy before the hostname goes live.

In both cases add the external origin to `ui.env`, otherwise every launch,
request and delete is refused with 403:

```
UI_ALLOWED_ORIGINS=http://127.0.0.1:3000,https://leadgen.your-tailnet.ts.net
```

Basic auth stays on behind either one. Do not use `tailscale funnel`, which
publishes to the whole internet. The copy buttons need HTTPS or `localhost`.

## Local development

Node 26.13 or later (below 27) with npm.

```sh
npm ci
export LEADGEN_API_URL=http://127.0.0.1:8000
export LEADGEN_API_KEY=... UI_BASIC_AUTH_USER=operator UI_BASIC_AUTH_PASSWORD=...
npm run dev
```

## Checks

```sh
npm run typecheck
npm run lint
npm run test
npm run build
npm run check:bundle   # rebuilds with canary secrets and scans the output
```

When the API changes, refresh the contract snapshot from the repository root and
update `src/lib/api/schemas.ts` until the tests pass:

```sh
uv run python scripts/export_openapi.py
```

## Base image

The `Dockerfile` pins `node:26-alpine` by digest. Check it, and refresh it when
Node publishes security releases:

```sh
docker buildx imagetools inspect node:26-alpine
```

## Security notes

- Never add `NEXT_PUBLIC_*` variables. Lint and `check:bundle` both reject them.
- `process.env` is read only in `src/lib/server`, `src/proxy.ts` and
  `src/instrumentation.ts`.
- Contact details are fetched only while a dossier is open, are dropped from the
  cache when it closes, and never appear in URLs, titles, toasts or logs.
- Model and web text is rendered as plain text. `dangerouslySetInnerHTML` is banned.
