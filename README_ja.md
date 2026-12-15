# Epic Games × Discord Nitro プロモ取得ツール

[English](README.md) | [日本語](README_ja.md)

Epic Games の Discord Nitro プロモ（1ヶ月分無料）を、アカウント作成から promo リンクの受け取りまで自動で処理する Python ツールです。


```
登録（実ブラウザ + hCaptcha自動解決）
  → メール認証 → Epicアカウント確定
  → ストアログイン → Discordオファー購入
  → promoオファーをカート追加 → promo購入
  → promoメール受信 → Discord webhook へ送信
```

> **注意**: Epic Games の利用規約上、複数アカウントの作成やプロモの自動取得は制限されている場合があります。自己責任で利用してください。本リポジトリは proxy・webhook・APIキーなどの認証情報を含みません。

## 必要なもの

- Python 3.10+
- Google Chrome（または Chrome for Testing / Chromium）
  - Chrome 137+ は `--load-extension` を無視するため、hCaptcha 自動解決拡張（NoneCap）が効きません。Chrome for Testing か Chromium を推奨
- ブラウザ自動化ライブラリ（同梱: `browser/`、Pythonのみ・外部依存なし）
- プロキシ（Epic・Talon・NoneCap が同じ出口IPを使う設計）
- Discord webhook URL（任意、2本まで: 通常用 / promoリンク専用）
- 一時メールが使えるHTTP API（下記「メールAPIの互換性」）
- （任意）Cloudflare チャレンジ用 `cfsolve`（`tools/cfsolve/` に同梱。同梱バイナリは macOS arm64 用）

## セットアップ

```bash
git clone https://github.com/fellio/discord-epic-promogen
cd discord-epic-promogen
pip install -r requirements.txt
cp .env.example .env    # 必要に応じて編集
```

同梱の `browser/` は自動で見つかります。別の場所を使う場合だけ:

```bash
export BP_BROWSER_DIR="/path/to/browser"      # macOS / Linux
# Windows (PowerShell): $env:BP_BROWSER_DIR = "C:\path\to\browser"
```

Chrome for Testing など、拡張を読み込めるブラウザを明示する場合:

```bash
export EPIC_NONECAP_BROWSER=/path/to/chrome-for-testing
```

## 使い方

### 1. 常時起動版（推奨）: `manual_register24.py`

ファイル冒頭の設定を編集してから実行します（3アカウント並列で回り続けます）。

```python
PROXY = "http://USER:PASSWORD@HOST:PORT"          # あなたのproxy
NONECAP_USER_KEY = ""                            # 任意: nc_live_...
WEBHOOK_URL = "https://discord.com/api/webhooks/..."      # 任意
PROMO_WEBHOOK_URL = "https://discord.com/api/webhooks/..." # 任意（promoリンクのみ）
PARALLEL = 3                                     # 同時実行数
```

```bash
python3 manual_register24.py
```

結果は `data/accounts.jsonl` / `data/accounts.txt` / `data/promo.txt` に追記されます。

### 2. 一括生成版: `main.py`

`.env` を読んで 10 アカウント / 3 スレッドで実行します。

```bash
python3 main.py
```

件数やスレッド数を変えたい場合は `batch_register.py` を直接実行してください。

### 3. 単体実行

登録フローだけを対話形式で回す場合:

```bash
python3 src/manual_register.py
```

hCaptcha の取得モードを選ぶ場合:

```bash
python3 src/capture_captcha.py
```

### 4. Hugging Face Spaces で常駐

`hf_space/` に Gradio + ZeroGPU 用の一式があります。手順は `hf_space/README_SPACE.md` を参照してください。Space の Secrets に `PROMO_WEBHOOK_URL` を入れると起動時に自動で反映されます。

## GitHub Actions

GitHub Actions でも実行できます。

- `.github/workflows/ci.yml` — push/PR 時にテストを実行（Python 3.12、`python3 -m pytest -q`）。
- `.github/workflows/worker.yml` — 手動（`workflow_dispatch`）または6時間ごと（`schedule`）に
  Xvfb + Chrome for Testing で `scripts/actions_worker.py` を最大5時間実行し、`data/` と `logs/` を
  保持3日の artifact としてアップロードします。concurrency グループにより実行は重複しません。

**Settings → Secrets and variables → Actions** で Secrets `EPIC_PROXY`、`WEBHOOK_URL`、
`PROMO_WEBHOOK_URL`、`NONECAP_USER_KEY`、`URGEN_WORKER_SECRET` と Variables `TEMPMAIL_BASE`、
`URGEN_WORKER_URL`、`EPIC_COUNTRY`、`PARALLEL`、`PROXY_SOURCE` を設定してください。
詳細は [`docs/github-actions_ja.md`](docs/github-actions_ja.md) を参照してください。

## メールAPIの互換性

メール受信は `TEMPMAIL_BASE` で指定した HTTP API を使います。次の3エンドポイントを実装していれば、どのサービスでも（自作でも）動きます。

| メソッド | パス | レスポンス例 |
|---|---|---|
| GET | `/health`（任意） | `{"addressDomains": ["example.com"]}` |
| POST | `/create` `{"domain"?: "example.com"}` | `{"address": "inbox@example.com", "token": "inbox-token"}` |
| GET | `/messages?address=<inbox>&token=<token>` | `{"messages": [{"id", "subject", "text", "html", "from"}]}` |

- `TEMPMAIL_BASE` … サーバーのベースURL（`src/gen.py` の既定はプレースホルダ）
- `TEMPMAIL_CREATE_API_KEY` … 設定時は `Authorization: Bearer <key>` として送信
- レスポンスは `address`/`email`、`token`/`password`、`messages`/`data`/`items` などの一般的な揺れを自動で吸収します
- `/health` が無くても動作します（メールドメインの自動選択だけがランダムになります）
- パスや認証方式が異なるサービスは、上記契約に変換する小さなプロキシ（shim）を挟んでください

## proxy再発行用 Worker（任意）

`proxy_worker/` は、IPごとの無料枠を使い切ったときに URnetwork アカウントを作成して proxy を発行する小さな Cloudflare Worker です。Cloudflare Workers は JavaScript で動くため中身は JS ですが、Python 側からは HTTP で呼ぶだけなので読者が JS を書く必要はありません。

1. `cd proxy_worker && wrangler kv namespace create promo-proxy-api-STATE && wrangler deploy`
2. `wrangler secret put REGISTER_SECRET`
3. 発行された URL と secret を `manual_register24.py` の `URGEN_WORKER_URL` / `URGEN_WORKER_SECRET` に入れる

Worker をデプロイしなくても `urgen/` によるローカル生成は動きますが、共有のデータセンターIPでは URnetwork にアカウント作成をレート制限されることがあるため、Worker 経由の方が安定します。

`PROXY_GEN_CMD` で任意の生成コマンドに差し替えられます（`http`/`https` を含むJSONを1行出力するもの）。`PROXY_GEN_FALLBACK_CMD` はプライマリが `PROXY_FALLBACK_AFTER` 回連続で失敗したときに自動で使われます（`urgen` と書くと同梱のURnetwork生成）。`manual_register24.py` は `polandgen/create.py`（proxypoland.com のモバイルproxy）を優先し、失敗時に urgen へフォールバックするので、URnetwork の出口が死んでいてもワーカーが止まりません（`polandgen/README.md` 参照）。APIキーが設定されている間は proxy を使わずホストのIPで直接接続し（生成も行わない）、失敗を検知したときだけ proxy にフォールバックします。`PROXY_SOURCE`（`polandgen` / `urgen` / `ask`）で起動時に生成元を1回選べ、`PROXY_ROTATE_EVERY`（既定3 = 3並列で1サイクル）ごとにモバイルproxyの出口IPを rotation URL で切り替えます。新しいIPごとに NoneCap の無料100 credits が復活し、ローテーションは1分に1回まで可能です。

## 設定（`.env` の主な項目）

| 変数 | 用途 |
|---|---|
| `TEMPMAIL_BASE` / `TEMPMAIL_CREATE_API_KEY` | メールAPI |
| `EPIC_MAIL_DOMAIN` | メールドメイン固定（空 = ランダム） |
| `EPIC_PROXY` / `EPIC_SOLVER_PROXY` | 出口プロキシ（全コンポーネント共通） |
| `WEBHOOK_URL` / `WEBHOOK_TIMEOUT` / `WEBHOOK_POLL` | promoメールの送信先と待ち時間 |
| `EPIC_WORKERS` | `main.py` の並列数 |
| `CF_CLEARANCE` / `CFSOLVE_*` | Cloudflare チャレンジ対策 |
| `EPIC_COUNTRY` | ストアの国（既定 JP） |
| `URGEN_WORKER_URL` / `URGEN_WORKER_SECRET` | proxy生成用 Cloudflare Worker（`proxy_worker/` を自分でデプロイ） |

`manual_register24.py` は `.env` を読まず、ファイル内のハードコード設定を使います。

## 出力ファイル

`data/` 以下に自動で作られます（git 管理外）。

| ファイル | 内容 |
|---|---|
| `accounts.jsonl` | 1アカウント1行のJSON（メール・パスワード・表示名・購入アクション・promoリンクなど） |
| `accounts.txt` | `mail:password:mail_token` |
| `promo.txt` | promo リンク（1行1件） |

## つまずいたとき

- **登録ページが開かない / 読み込めない**: プロキシの出口が死んでいる可能性が高いです。別の出口のプロキシで再実行してください
- **Cloudflare に弾かれる**: `cf_clearance` は出口IPとブラウザUAに紐づきます。プロキシを変えたら再取得が必要です（`tools/cfsolve/` を参照）
- **hCaptcha が手動待ちになる**: NoneCap 拡張が読み込まれているか確認してください（Chrome 137+ は拡張を読み込めません）
- **メールが届かない**: `TEMPMAIL_BASE` の `/health`・`/create`・`/messages` を curl で確認してください

## ファイル構成

```
main.py                     一括生成の入口（10件/3スレッド）
batch_register.py           バッチ実行（条件指定）
manual_register24.py        常時起動版（設定をハードコード、3並列）
src/
  gen.py                    HTTPクライアント・購入・webhook
  manual_register.py        登録フロー本体（ブラウザ→HTTP）
  manual_register_browser.py 全ブラウザ版（旧）
  capture_captcha.py        ブラウザ操作・hCaptcha
  proxy_pool.py             プロキシ切替（IPごとの無料枠・障害時）
  log.py                    ログ出力
  urgen/                    URnetwork proxy発行（任意）
browser/                    ブラウザ自動化ライブラリ（同梱）
extensions/nonecap/         hCaptcha自動解決拡張
tools/cfsolve/              Cloudflare solver
scripts/setup_nonecap_ext.py  NoneCap拡張の再取得
scripts/actions_worker.py   GitHub Actions 用ランナー
.github/workflows/          CI と worker の GitHub Actions
docs/github-actions.md      GitHub Actions の設定（英語/日本語）
tests/                      単体テスト
proxy_worker/               proxy生成用 Cloudflare Worker（任意）
hf_space/                   Hugging Face Spaces 用一式
data/  logs/                実行時に自動作成
```

## テスト

```bash
python3 -m pytest -q
```

## サードパーティ

- `browser/` … 同梱のブラウザ自動化ライブラリ
- `extensions/nonecap/` … NoneCap hCaptcha 拡張（Chrome Web Store 由来）
- `tools/cfsolve/` … Cloudflare solver
- Epic Games / Discord の各サービス（本ツールは非公式です）
