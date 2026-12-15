# GitHub Actions

`.github/workflows/` に2つのワークフローがあります。

- `ci.yml` — push / pull request ごとに実行: Python 3.12、`requirements.txt`
  （+ `pytest`）をインストールし、`python3 -m pytest -q` を実行します。
- `worker.yml` — 手動またはスケジュールで `scripts/actions_worker.py` 経由で
  `manual_register24.py` を最大約5時間実行し、終了時に `data/` と `logs/` を
  artifact としてアップロードします。

ワーカーは Xvfb 内で実際の（ヘッドレスでない）Chrome ウィンドウを開きます。
公式 Chrome 137+ と Ubuntu の snap 版 `chromium` は
`--load-extension` を無視する場合がある一方、Chrome for Testing は同梱の
NoneCap 拡張のためにこのフラグを尊重するため、ワークフローは
`browser-actions/setup-chrome@v2` で Chrome for Testing を導入します。
`EPIC_NONECAP_BROWSER` はアクションの `chrome-path` 出力から自動設定されます。

## Secrets と Variables

**Settings → Secrets and variables → Actions** で設定します。空の値はランナー側で
無視されるため、`manual_register24.py` のハードコード値（公開共有リポジトリでは
プレースホルダー）がそのまま使われます。

### Secrets

| 名前 | 必須 | 用途 |
| --- | --- | --- |
| `EPIC_PROXY` | はい（実運用時） | Epic / Talon / NoneCap が使う外向きプロキシURL。 |
| `WEBHOOK_URL` | はい（実運用時） | アカウント＋promo通知用のDiscord webhook。 |
| `PROMO_WEBHOOK_URL` | いいえ | promoリンクのみを送る専用webhook。 |
| `NONECAP_USER_KEY` | いいえ | NoneCap APIキー。未設定時は出口IPごとの無料枠。 |
| `URGEN_WORKER_SECRET` | いいえ | `urgen` プロキシWorker用のBearerシークレット（`URGEN_WORKER_URL` 設定時は必須）。 |

### Variables

| 名前 | 必須 | 既定値 / 用途 |
| --- | --- | --- |
| `TEMPMAIL_BASE` | いいえ | 一時メールのベースURL（`manual_register24.py` の `MAIL_BASE`）。 |
| `URGEN_WORKER_URL` | いいえ | URnetworkプロキシ更新用のCloudflare Worker URL。 |
| `EPIC_COUNTRY` | いいえ | 登録国の国コード（`COUNTRY`、既定はスクリプトの値）。 |
| `PARALLEL` | いいえ | 並列アカウント数／ブラウザ数（スクリプト既定: `3`）。 |
| `PROXY_SOURCE` | いいえ | プロキシ生成元: `polandgen`（既定）または `urgen`。 |

## 実行方法

- **手動:** Actions → **Account worker** → **Run workflow**。
- **スケジュール:** `workflow_dispatch` と `schedule`（`0 */6 * * *`、
  6時間ごと・UTC）。
- **重複実行なし:** concurrency グループ `promo-nitro-worker`、
  `cancel-in-progress: false` のため、新しい実行は同時実行されずキューに入ります。
- ジョブは `ubuntu-latest`、`permissions: contents: read`、
  `timeout-minutes: 350` で実行されます。

## 想定実行時間

ワーカーコマンドは次の通りです。

```bash
xvfb-run -a --server-args="-screen 0 1280x900x24" timeout 18000 python3 scripts/actions_worker.py
```

`timeout 18000` により無限ループのワーカーは **5時間（300分）** で停止します。
ジョブのタイムアウトは350分で、後片付けと artifact アップロードの余裕を確保して
います。実行中はタイムアウトまで並列でアカウントを作り続けるため、実行時間は
5時間上限で決まります（早期失敗時はもっと短く終了します）。`timeout` の終了コード
124 により実行は失敗扱いになりますが、artifact はアップロードされます。

## Artifacts

`actions/upload-artifact@v4` が `worker-output-<run_id>-<run_attempt>` という名前の
artifact を `if: always()` でアップロードし、保持期間は3日です。存在しない
フォルダは無視されます。

- `data/` — `accounts.jsonl`、`accounts.txt`、`promo.txt`、存在する場合は
  `proxy_pool.json`。
- `logs/` — ブラウザのスクリーンショットやその他の実行ログ。

ランナーのファイルシステムは一時的なので、結果を残す場合は artifact をダウンロード
してください。artifact にはアカウント情報やpromoリンクが含まれることがあるため、
非公開で扱ってください。
