# polandgen - proxypoland.com アカウント + proxy 生成

`proxypoland.com.har`（実ブラウザのセッション）から逆解析した、トライアル用モバイルproxyを発行するジェネレータです。

## フロー（HARから判明したAPI）

```
POST /api/turnstile/cdata?action=signup   -> {"cdata", "expiresAt"}
POST /api/auth/register {email, password, name, locale, website,
     marketingConsent, fingerprint, legacyFingerprint, clientSignals,
     turnstileToken}                     -> 201 {"message":"Account created"}
GET  /api/auth/csrf                       -> {"csrfToken"}
POST /api/auth/callback/credentials       -> NextAuth セッションcookie（自動ログイン）
POST /api/auth/verify-code {"code"}       -> {"verified":true}   （メールの4桁コード）
GET  /api/trial                          -> {"allowed":bool, "queue", ...}
POST /api/trial {fingerprint, clientSignals, turnstileToken}
                                         -> {trialId, proxyId, expiresAt, status,
                                             host, port, socksPort, login,
                                             password, rotateUrl}
GET  /api/proxies                        -> [{id, host, httpPort, socksPort, login,
                                             password, rotationUrl, expiresAt,
                                             quotaBytes, ...}]
POST /api/proxies/<id>/rotate             -> modem IP を再割当（最短60秒間隔）
```

## トライアルの仕組み

- メール認証後、`/api/trial` が `allowed:true` を返すとトライアルを開始できます。
- 発行されるのは**実機モデム経由のモバイルproxy**（例: T-Mobile.pl）。HTTP と SOCKS5 の両方が使え、`rotationUrl` でIPを切り替えられます。
- 有効期限は開始から約24時間（`expiresAt`）。開始後はクールダウン（約1時間）が入り、次のトライアルは `{"allowed":false,"reason":"cooldown","secondsRemaining":...}` になります。
- 帯域は `quotaBytes`（100MB）で切られます。
- 出口IPは `rotate` で変えられるので、クリアランス（Cloudflare等）がIPに紐づく用途でも同一proxyのまま更新できます。

## 使い方

```bash
pip install -r requirements.txt
export TEMPMAIL_BASE=https://your-temp-mail.example   # 一時メールAPI（gen.TempMail と同じ契約）

python3 polandgen/create.py
# -> {"http": "http://user:pass@s1.proxyapi.eu:10001", ...}
```

`polandgen/config.json` で `mail_base` / `mail_domain` / `browser_executable` / `proxy` / `password` などを上書きできます（git管理外）。
`POLAND_OUTBOUND_PROXY`（`proxy_pool.py` が自動で設定）を使うと、作成済みの proxy 経由で次のアカウントを作るので、同一IPの登録レート制限を避けられます。

## 仕組み

- Turnstile（Cloudflare）があるため、登録・メール認証・トライアル開始は **実ブラウザ**（`browser.py` → 同梱の `browser/` パッケージ）で操作
- proxy情報の取得はブラウザのセッションcookieを使った HTTP API（`api.py`）
- 一時メールは `mail.py`（`/health`・`/create`・`/messages` の互換契約）

## 注意

- サービス側の利用規約を確認してください。トライアルの無限取得は規約違反になり得ます。
- Turnstile は実ブラウザで自動通過する想定です。チャレンジが出た場合は失敗します。
- `create.py` のDOMセレクタはHAR内のフロントエンドコードから特定したものです。サイトのUI変更で壊れる可能性があります。
- HARに含まれる実アカウント・cookie・tokenは一切コードに含めていません。
