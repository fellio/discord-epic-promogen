# GitHub Actions

Two workflows live under `.github/workflows/`:

- `ci.yml` — runs on every push and pull request: Python 3.12, installs
  `requirements.txt` (+ `pytest`), and runs `python3 -m pytest -q`.
- `worker.yml` — manual or scheduled run of `manual_register24.py` through
  `scripts/actions_worker.py` for up to about 5 hours, with `data/` and `logs/`
  uploaded as artifacts at the end.

The worker runs a real (headed) Chrome window inside Xvfb. The workflow installs
Chrome for Testing with `browser-actions/setup-chrome@v2`, because official
Chrome 137+ and Ubuntu's snap-based `chromium` package can ignore
`--load-extension`, while Chrome for Testing still honours it for the bundled
NoneCap extension. `EPIC_NONECAP_BROWSER` is set automatically from the action's
`chrome-path` output.

## Secrets and variables

Set these under **Settings → Secrets and variables → Actions**. Empty values are
ignored by the runner, so the hardcoded defaults in `manual_register24.py` (or
the placeholders in the public share repo) remain in effect.

### Secrets

| Name | Required | Purpose |
| --- | --- | --- |
| `EPIC_PROXY` | Yes (for real runs) | Outbound proxy URL used by Epic, Talon and NoneCap. |
| `WEBHOOK_URL` | Yes (for real runs) | Discord webhook for account + promo notifications. |
| `PROMO_WEBHOOK_URL` | No | Separate webhook that receives only the promo link. |
| `NONECAP_USER_KEY` | No | NoneCap API key; omitted = per-exit-IP free tier. |
| `URGEN_WORKER_SECRET` | No | Bearer secret for the `urgen` proxy Worker (required if `URGEN_WORKER_URL` is set). |

### Variables

| Name | Required | Default / purpose |
| --- | --- | --- |
| `TEMPMAIL_BASE` | No | Temporary-mail base URL (`MAIL_BASE` in `manual_register24.py`). |
| `URGEN_WORKER_URL` | No | Cloudflare Worker URL used for URnetwork proxy renewal. |
| `EPIC_COUNTRY` | No | Registration country code (`COUNTRY`, default from script). |
| `PARALLEL` | No | Parallel account workers / browsers (script default: `3`). |
| `PROXY_SOURCE` | No | Proxy generator: `polandgen` (default) or `urgen`. |

## Triggering

- **Manual:** Actions → **Account worker** → **Run workflow**.
- **Scheduled:** `workflow_dispatch` plus `schedule` at `0 */6 * * *`
  (every 6 hours, UTC).
- **No overlap:** concurrency group `promo-nitro-worker` with
  `cancel-in-progress: false` queues a new run instead of running two workers at
  once.
- The job runs on `ubuntu-latest` with `permissions: contents: read` and
  `timeout-minutes: 350`.

## Expected runtime

The worker command is:

```bash
xvfb-run -a --server-args="-screen 0 1280x900x24" timeout 18000 python3 scripts/actions_worker.py
```

`timeout 18000` stops the endless worker after **5 hours (300 minutes)**. The
job timeout is 350 minutes, leaving time for cleanup and artifact upload. A run
keeps creating accounts in parallel until that timeout, so duration is fixed by
the 5-hour cap (early failure can end it sooner). The run is marked failed when
the `timeout` exit code 124 is returned, but artifacts are still uploaded.

## Artifacts

`actions/upload-artifact@v4` uploads the artifact
`worker-output-<run_id>-<run_attempt>` with `if: always()` and 3-day retention.
Missing folders are ignored.

- `data/` — `accounts.jsonl`, `accounts.txt`, `promo.txt`, and
  `proxy_pool.json` when present.
- `logs/` — browser screenshots and other runtime logs.

The runner filesystem is ephemeral, so download the artifacts if you need to
keep results. Artifacts can contain account credentials and promo links; treat
them as private.
