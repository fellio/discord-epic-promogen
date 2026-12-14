# HF Space setup (Gradio SDK + ZeroGPU)

[English](README_SPACE.md) | [日本語](README_SPACE_ja.md)

Everything needed to run `manual_register24.py` continuously inside a Space.

## 1. Space repository layout

```
app.py                 # Space entry (Gradio UI + worker control)
worker.py              # env bootstrap -> manual_register24.py
README.md              # Space metadata (sdk: gradio)
requirements.txt       # pip deps
packages.txt           # apt deps (xvfb)
manual_register24.py   # runner (hardcoded settings)
manual_register.py     # ↓ copied from the project
capture_captcha.py
gen.py
log.py
proxy_pool.py
urgen/
extensions/nonecap/
tools/cfsolve/profiles/
browser/               # browser package
```

Copy example (from the project root):

```bash
cd /path/to/discord-epic-promogen
cp manual_register24.py manual_register.py capture_captcha.py gen.py log.py proxy_pool.py hf_space/
cp -r urgen hf_space/urgen
cp -r extensions hf_space/
mkdir -p hf_space/tools/cfsolve && cp -r tools/cfsolve/profiles hf_space/tools/cfsolve/
cp -r browser hf_space/browser
cd hf_space && git init && git lfs install
```

## 2. Create the Space

1. https://huggingface.co/new-space → **SDK: Gradio** → **Hardware: ZeroGPU** → **Private**
2. `app_file: app.py` (already set in the README.md front matter)
3. Push the layout above

## 3. Space Variables / Secrets

| Name | Kind | Purpose |
|---|---|---|
| `BP_BROWSER_DIR` | Variable | `/home/user/app/browser` |
| `EPIC_NONECAP_BROWSER` | Variable | Path to Chrome for Testing (a build that can load extensions) |
| `EPIC_NONECAP_EXT` | Variable | `/home/user/app/extensions/nonecap` |
| `CFSOLVE_BIN` / `CFSOLVE_PROFILE` | Variable | cfsolve for Linux (optional) |
| `PROMO_WEBHOOK_URL` | Secret | Promo-link-only webhook (injected into 24 by the worker) |
| `HF_BACKUP_REPO` | Variable | Dataset to back `data/` up to (e.g. `you/promo-data`) |
| `NONECAP_USER_KEY` | Secret | NoneCap API key (optional; otherwise the per-IP free tier) |
| `HF_TOKEN` | Secret | Write token for the dataset above |
| `WORKER_AUTOSTART` | Variable | `0` keeps the worker stopped at boot |

## 4. Chrome / Xvfb

- `packages.txt` must contain **package names only** (no comments): the Space build
  passes every token to `xargs apt-get install`, so a `#` line breaks the build.
  Currently `xvfb` / `chromium` / `fonts-liberation`.
- `chromium` (Debian bookworm) is unbranded Chromium, so it honours
  `--load-extension` and can load the NoneCap extension (the Chrome 137+
  restriction only applies to branded Chrome). `worker.py` detects `chromium`
  and sets `EPIC_NONECAP_BROWSER`.
- To use Chrome for Testing instead, set `EPIC_NONECAP_BROWSER` explicitly.
- If the Space container runs as root, `--no-sandbox` handling may be needed.
- Without the NoneCap extension, hCaptcha waits for a manual solve.

## 5. Data persistence

Space disks are wiped on restart. With `HF_BACKUP_REPO` and `HF_TOKEN` set, the
worker backs up `data/` (accounts.jsonl / accounts.txt / promo.txt) to a private
dataset when it stops. Promo links are also delivered via webhook.

## 6. Always-on notes

- ZeroGPU only allocates a GPU to functions that use it, so a CPU-resident loop
  does not consume GPU quota.
- Spaces sleep after a while (Settings → Sleep time); fully always-on is not
  guaranteed.
- After a restart the worker starts automatically according to `WORKER_AUTOSTART`.

## 7. Parallelism and proxy rotation (`manual_register24.py`)

| Setting | Default | Purpose |
|---|---|---|
| `PARALLEL` | `3` | Accounts created at the same time (each worker opens its own browser) |
| `PROXY_MAX_USES` | `9` | Accounts per exit IP (NoneCap free tier: 100 credits per IP, 10 per solve) |
| `NONECAP_FALLBACK_KEYS` | `[]` | Keys tried in order when the primary key runs out of credits |
| `URGEN_WORKER_URL` / `URGEN_WORKER_SECRET` | `""` | ur.io Worker used to create proxies from Cloudflare's addresses |
| `PROXY_GEN_CMD` / `PROXY_GEN_FALLBACK_CMD` | `polandgen/create.py` / `urgen` | generator order (`PROXY_FALLBACK_AFTER=2`) |
| `PROXY_SOURCE` | `polandgen` | `polandgen` / `urgen` / `ask` (startup choice) |
| `PROXY_ROTATE_EVERY` | `3` | accounts per exit IP before rotating the mobile proxy

- While API-key credits remain, the configured proxy is used.
- When the keys are exhausted, the free tier takes over and a new IP is obtained every
  `PROXY_MAX_USES` accounts: via the ur.io Worker if configured, else `urgen/`
  (URnetwork proxy generation).
- 429 / Cloudflare IP blocks / proxy load failures also trigger a new IP. A failed
  bootstrap is retried once inside the same account with a fresh proxy.
- The current proxy and use counts live in `data/proxy_pool.json` (reset when the
  Space restarts).
