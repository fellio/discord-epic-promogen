# HF Space セットアップ（Gradio SDK + ZeroGPU）

[English](README_SPACE.md) | [日本語](README_SPACE_ja.md)

`manual_register24.py` を Space 内で常駐実行するための一式です。

## 1. Space リポジトリのレイアウト

```
app.py                 # Space entry (Gradio UI + worker control)
worker.py              # env bootstrap -> manual_register24.py
README.md              # Space metadata (sdk: gradio)
requirements.txt       # pip deps
packages.txt           # apt deps (xvfb)
manual_register24.py   # 本体（ハードコード設定）
manual_register.py     # ↓ プロジェクトからコピー
capture_captcha.py
gen.py
log.py
proxy_pool.py
urgen/
extensions/nonecap/
tools/cfsolve/profiles/
browser/               # browser パッケージ
```

コピー例（プロジェクトルートで）:

```bash
cd /path/to/discord-epic-promogen
cp manual_register24.py manual_register.py capture_captcha.py gen.py log.py proxy_pool.py hf_space/
cp -r urgen hf_space/urgen
cp -r extensions hf_space/
mkdir -p hf_space/tools/cfsolve && cp -r tools/cfsolve/profiles hf_space/tools/cfsolve/
cp -r browser hf_space/browser
cd hf_space && git init && git lfs install
```

## 2. Space の作成

1. https://huggingface.co/new-space → **SDK: Gradio** → **Hardware: ZeroGPU** → **Private**
2. `app_file: app.py`（README.md の front matter に設定済み）
3. 上記レイアウトを push

## 3. Space の Variables / Secrets

| 名前 | 種別 | 用途 |
|---|---|---|
| `BP_BROWSER_DIR` | Variable | `/home/user/app/browser` |
| `EPIC_NONECAP_BROWSER` | Variable | Chrome for Testing のパス（拡張をロードできるビルド） |
| `EPIC_NONECAP_EXT` | Variable | `/home/user/app/extensions/nonecap` |
| `CFSOLVE_BIN` / `CFSOLVE_PROFILE` | Variable | Linux 用 cfsolve（任意） |
| `PROMO_WEBHOOK_URL` | Secret | promoリンク専用webhook（worker が 24 に注入） |
| `HF_BACKUP_REPO` | Variable | `data/` バックアップ先 dataset（例 `you/promo-data`） |
| `NONECAP_USER_KEY` | Secret | NoneCap APIキー（任意。未設定時はIP単位の無料枠） |
| `HF_TOKEN` | Secret | 上記 dataset への書き込みトークン |
| `WORKER_AUTOSTART` | Variable | `0` で起動時にワーカーを止めたまま |

## 4. Chrome / Xvfb

- `packages.txt` は **パッケージ名のみ**（コメント不可）。Space のビルドは
  `xargs apt-get install` で全トークンをパッケージ名として渡すため、`#` 行を書くと
  ビルドが失敗します。現在は `xvfb` / `chromium` / `fonts-liberation`。
- `chromium`（Debian bookworm）は無印のChromiumなので `--load-extension` を尊重し、
  NoneCap拡張がロードできます（Chrome 137+ の制限はブランド版Chromeのみ）。
  `worker.py` が `chromium` を検出して `EPIC_NONECAP_BROWSER` に設定します。
- Chrome for Testing を使う場合は `EPIC_NONECAP_BROWSER` で明示指定。
- Space コンテナが root の場合は `--no-sandbox` 相当の対応が必要になることがあります
- NoneCap拡張が無いと hCaptcha は手動解決待ちになります

## 5. データの永続化

Space のディスクは再起動で消えます。`HF_BACKUP_REPO` と `HF_TOKEN` を設定すると、
ワーカー終了時に `data/`（accounts.jsonl / accounts.txt / promo.txt）を
private dataset にバックアップします。promoリンクは webhook でも送信済みです。

## 6. 常時起動について

- ZeroGPU は GPU を使う関数だけに枠を割り当てるので、CPU 常駐ループは GPU を消費しません。
- Space は一定時間でスリープします（Settings → Sleep time）。完全な常時稼働は保証されません。
- 再起動後は `WORKER_AUTOSTART` に従って自動でワーカーが起動します。

## 7. 並列数とproxyローテーション（manual_register24.py）

| 設定 | 既定 | 用途 |
|---|---|---|
| `PARALLEL` | `3` | 同時に作るアカウント数（各ワーカーがブラウザを1つ起動） |
| `PROXY_MAX_USES` | `9` | 同じ出口IPで何アカウントまで使うか（NoneCap無料枠はIPごとに100 credits / 1 solve = 10） |
| `NONECAP_FALLBACK_KEYS` | `[]` | プライマリキーのクレジット切れ時に順に使うキー |
| `URGEN_WORKER_URL` / `URGEN_WORKER_SECRET` | `""` | ur.io Worker（Cloudflare経由でproxy生成） |
| `PROXY_GEN_CMD` / `PROXY_GEN_FALLBACK_CMD` | `polandgen/create.py` / `urgen` | 生成元の優先順（`PROXY_FALLBACK_AFTER=2`） |
| `PROXY_SOURCE` | `polandgen` | `polandgen` / `urgen` / `ask`（起動時の選択） |
| `PROXY_ROTATE_EVERY` | `3` | 出口IPを切り替えるまでのアカウント数 |

- APIキーのクレジットがある間は指定proxyを使い続けます。
- キーが尽きたら無料枠モードになり、`PROXY_MAX_USES` ごとに新IPを取得します
  （ur.io Worker があればそれ経由、無ければ `urgen/` の URnetwork proxy発行）。
- 429 / CloudflareのIPブロック / proxyの読み込み失敗時も新IPへ切り替わります。bootstrap失敗は同一アカウント内で1回だけ新proxyで再試行します。
- 現在のproxyと使用回数は `data/proxy_pool.json` に保存されます（Spaceの再起動でリセット）。
