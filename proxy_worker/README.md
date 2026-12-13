# promo-proxy-api Worker

A dedicated Cloudflare Worker that creates URnetwork accounts and issues their
proxies for `proxy_pool.py` - a trimmed copy of ur.io's `gen-interactions`
Worker with **all Discord / webhook code removed**. It only touches the
accounts it created itself, so nothing in the production ur.io registry is
rotated.

Deployed at `https://promo-proxy-api.bogyupyo643.workers.dev`.

## Endpoints

All require `Authorization: Bearer <REGISTER_SECRET>`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | liveness |
| POST | `/accounts` | list registered accounts (each with `proxy.https_proxy_url`) |
| POST | `/create` | start an account-creation job (async, Durable Object) |
| POST | `/reissue` `{"sid": "..."}` | issue a new proxy for one account |

The account registry lives in the KV namespace bound as `STATE`; creation jobs
run in the `JobRunner` Durable Object (up to 15 minutes for the verification
mail).

## Deploy

```bash
cd proxy_worker
wrangler kv namespace create promo-proxy-api-STATE   # put the id in wrangler.jsonc
wrangler deploy
printf '%s' "$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')" \
  | wrangler secret put REGISTER_SECRET
```

Then set `URGEN_WORKER_URL` / `URGEN_WORKER_SECRET` in `manual_register24.py`
(or export them in the environment).

`MAIL_BASE` (wrangler vars) must point at a temp-mail API compatible with the
project's mail contract; `COUNTRY` selects the URnetwork exit country.
