# Epic Games × Discord Nitro Promo Tool

[English](README.md) | [日本語](README_ja.md)

A Python tool that automates the whole Epic Games Discord Nitro promo (one free month) flow: account registration, email verification, store purchase, and promo-link delivery.

```
register (real browser + automatic hCaptcha solving)
  → verify email → finalize Epic account
  → store login → buy the Discord offer
  → add the promo offer to the cart → buy the promo offer
  → receive the promo email → send it to a Discord webhook
```

> **Note**: Epic Games' Terms of Service may restrict creating multiple accounts or automating promo claims. Use at your own risk. This repository contains no credentials (proxies, webhooks, API keys).

## Requirements

- Python 3.10+
- Google Chrome (or Chrome for Testing / Chromium)
  - Chrome 137+ ignores `--load-extension`, so the hCaptcha solver extension (NoneCap) will not work there. Chrome for Testing or Chromium is recommended.
- The browser automation library bundled in `browser/` (pure Python, no external dependencies)
- A proxy (Epic, Talon and NoneCap are meant to share one exit IP)
- Discord webhook URLs (optional, up to two: normal / promo-link only)
- A temp-mail HTTP API (see "Mail API compatibility")
- (Optional) `cfsolve` for Cloudflare challenges (bundled under `tools/cfsolve/`; the included binary is macOS arm64)

## Setup

```bash
git clone https://github.com/fellio/discord-epic-promogen
cd discord-epic-promogen
pip install -r requirements.txt
cp .env.example .env    # edit as needed
```

The bundled `browser/` is found automatically. Only set this if you use another copy:

```bash
export BP_BROWSER_DIR="/path/to/browser"      # macOS / Linux
# Windows (PowerShell): $env:BP_BROWSER_DIR = "C:\path\to\browser"
```

To force a browser that can load extensions (e.g. Chrome for Testing):

```bash
export EPIC_NONECAP_BROWSER=/path/to/chrome-for-testing
```

## Usage

### 1. Continuous runner (recommended): `manual_register24.py`

Edit the settings at the top of the file, then run it (3 accounts in parallel, forever):

```python
PROXY = "http://USER:PASSWORD@HOST:PORT"          # your proxy
NONECAP_USER_KEY = ""                            # optional: nc_live_...
WEBHOOK_URL = "https://discord.com/api/webhooks/..."      # optional
PROMO_WEBHOOK_URL = "https://discord.com/api/webhooks/..." # optional (promo link only)
PARALLEL = 3                                     # concurrent accounts
```

```bash
python3 manual_register24.py
```

Results are appended to `data/accounts.jsonl`, `data/accounts.txt` and `data/promo.txt`.

### 2. Batch entry point: `main.py`

Reads `.env` and runs 10 accounts with 3 threads.

```bash
python3 main.py
```

For custom counts/threads run `batch_register.py` directly.

### 3. Single run

Interactive registration flow only:

```bash
python3 src/manual_register.py
```

Choose an hCaptcha capture mode:

```bash
python3 src/capture_captcha.py
```

### 4. Run continuously on Hugging Face Spaces

`hf_space/` contains a Gradio + ZeroGPU bundle. See `hf_space/README_SPACE.md`. Setting `PROMO_WEBHOOK_URL` as a Space secret is applied automatically at startup.

## GitHub Actions

The project can also run on GitHub Actions:

- `.github/workflows/ci.yml` — runs the test suite on push/PR (Python 3.12, `python3 -m pytest -q`).
- `.github/workflows/worker.yml` — manually (`workflow_dispatch`) or every 6 hours (`schedule`)
  runs `scripts/actions_worker.py` under Xvfb with Chrome for Testing for up to 5 hours and
  uploads `data/` and `logs/` as a 3-day artifact. The concurrency group prevents overlapping runs.

Configure secrets `EPIC_PROXY`, `WEBHOOK_URL`, `PROMO_WEBHOOK_URL`, `NONECAP_USER_KEY`,
`URGEN_WORKER_SECRET` and variables `TEMPMAIL_BASE`, `URGEN_WORKER_URL`, `EPIC_COUNTRY`,
`PARALLEL`, `PROXY_SOURCE` under **Settings → Secrets and variables → Actions**.
See [`docs/github-actions.md`](docs/github-actions.md) for details.

## Mail API compatibility

Mail is received through the HTTP API configured by `TEMPMAIL_BASE`. Any service (including your own) implementing these three endpoints works:

| Method | Path | Response example |
|---|---|---|
| GET | `/health` (optional) | `{"addressDomains": ["example.com"]}` |
| POST | `/create` `{"domain"?: "example.com"}` | `{"address": "inbox@example.com", "token": "inbox-token"}` |
| GET | `/messages?address=<inbox>&token=<token>` | `{"messages": [{"id", "subject", "text", "html", "from"}]}` |

- `TEMPMAIL_BASE` … base URL of the server (the default in `src/gen.py` is a placeholder)
- `TEMPMAIL_CREATE_API_KEY` … when set, sent as `Authorization: Bearer <key>`
- Common response variations (`address`/`email`, `token`/`password`, `messages`/`data`/`items`, ...) are normalized automatically
- `/health` is optional (without it only the automatic mail-domain choice becomes random)
- If a service uses different paths or auth, put a small shim in front that speaks the contract above

## Proxy renewal Worker (optional)

`proxy_worker/` is a small Cloudflare Worker that creates URnetwork accounts and issues proxies when the per-IP free quota is used up. It is written in JavaScript because Cloudflare Workers run JS - you only talk to it from Python over HTTP.

1. `cd proxy_worker && wrangler kv namespace create promo-proxy-api-STATE && wrangler deploy`
2. `wrangler secret put REGISTER_SECRET`
3. Put its URL and secret into `URGEN_WORKER_URL` / `URGEN_WORKER_SECRET` in `manual_register24.py`

Without it, `proxy_pool.py` still rotates proxies locally via `urgen/`, but URnetwork rate-limits account creation from shared datacenter IPs, so the Worker path is more reliable.

`PROXY_GEN_CMD` lets you plug any other generator that prints one JSON line with `http`/`https`, and `PROXY_GEN_FALLBACK_CMD` is tried automatically after `PROXY_FALLBACK_AFTER` consecutive primary failures (the literal `urgen` selects the bundled URnetwork generator). `manual_register24.py` prefers `polandgen/create.py` (proxypoland.com mobile proxies) and falls back to `urgen`, so dead or rate-limited URnetwork exits no longer stall the worker (see `polandgen/README.md`). While an API key is configured the worker connects directly from the host IP - no proxy and no generation - and only falls back to a proxy after a reported failure. `PROXY_SOURCE` (`polandgen` / `urgen` / `ask`) picks the generator once at startup, and `PROXY_ROTATE_EVERY` (default 3 = one cycle with 3 workers) rotates the mobile proxy's exit IP through its rotation URL - every fresh IP brings NoneCap's free 100 credits back, and the service allows one rotation per minute.

## Configuration (main `.env` keys)

| Variable | Purpose |
|---|---|
| `TEMPMAIL_BASE` / `TEMPMAIL_CREATE_API_KEY` | Mail API |
| `EPIC_MAIL_DOMAIN` | Pin a mail domain (empty = random) |
| `EPIC_PROXY` / `EPIC_SOLVER_PROXY` | Egress proxy (shared by all components) |
| `WEBHOOK_URL` / `WEBHOOK_TIMEOUT` / `WEBHOOK_POLL` | Promo-mail delivery target and wait times |
| `EPIC_WORKERS` | Parallelism for `main.py` |
| `CF_CLEARANCE` / `CFSOLVE_*` | Cloudflare challenge handling |
| `EPIC_COUNTRY` | Store country (default JP) |
| `URGEN_WORKER_URL` / `URGEN_WORKER_SECRET` | Cloudflare Worker for proxy generation (deploy `proxy_worker/` yourself) |

`manual_register24.py` does not read `.env`; it uses the hardcoded settings in the file.

## Output files

Created automatically under `data/` (not tracked by git).

| File | Contents |
|---|---|
| `accounts.jsonl` | One JSON per account (mail, password, display name, purchase actions, promo link, ...) |
| `accounts.txt` | `mail:password:mail_token` |
| `promo.txt` | Promo links (one per line) |

## Troubleshooting

- **The register page does not open / load**: the proxy exit is probably dead. Retry with a different exit.
- **Cloudflare blocks you**: `cf_clearance` is bound to the exit IP and browser UA. Re-obtain it after changing proxies (see `tools/cfsolve/`).
- **hCaptcha waits for a human**: check that the NoneCap extension is loaded (Chrome 137+ cannot load it).
- **No mail arrives**: check `/health`, `/create` and `/messages` on `TEMPMAIL_BASE` with curl.

## Layout

```
main.py                     batch entry point (10 accounts / 3 threads)
batch_register.py           batch runner (configurable)
manual_register24.py        continuous runner (hardcoded settings, 3 in parallel)
src/
  gen.py                    HTTP client, purchase, webhook
  manual_register.py        registration flow (browser → HTTP)
  manual_register_browser.py  all-browser variant (legacy)
  capture_captcha.py        browser control, hCaptcha
  proxy_pool.py             proxy rotation (per-IP quota, failures)
  log.py                    logging
  urgen/                    URnetwork proxy generation (optional)
browser/                    bundled browser automation library
extensions/nonecap/         hCaptcha solver extension
tools/cfsolve/              Cloudflare solver
scripts/setup_nonecap_ext.py  re-download the NoneCap extension
tests/                      unit tests
proxy_worker/               Cloudflare Worker for proxy generation (optional)
hf_space/                   Hugging Face Spaces bundle
data/  logs/                created at runtime
```

## Tests

```bash
python3 -m pytest -q
```

## Third-party

- `browser/` … the bundled browser automation library
- `extensions/nonecap/` … the NoneCap hCaptcha extension (from the Chrome Web Store)
- `tools/cfsolve/` … Cloudflare solver
- Epic Games / Discord services (this tool is unofficial)
