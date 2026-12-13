/**
 * gen — Discord Interactions worker (pure HTTP, no gateway).
 *
 * Two surfaces:
 *   1. Proxy cards (posted by the CLI or by this worker): a Reissue button
 *      that refreshes JWT → frees the plan slot → issues a new proxy →
 *      posts a fresh card and deletes the old one.
 *   2. The panel: a Components V2 control message in PANEL_CHANNEL.
 *      Create account, account list, proxy list, and per-account details
 *      (password included — every answer is ephemeral).
 *
 * Every account gets a unique session id (sid). Accounts live in KV:
 *   acct:<sid>   full record (jwt, proxy, password, mail...)
 *   acct:index   ordered list of sids (newest first)
 *
 * Account creation waits for a verification mail, which can outlive the
 * 30s waitUntil budget — so it runs in a Durable Object alarm (15 min).
 */

// ------------------------------------------------------------------ utils
const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json" },
  });

const log = (...a) => console.log(...a);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const nowIso = () => new Date().toISOString();

const V2 = 32768;
const EPHEMERAL = 64;

function b64urlDecode(s) {
  const t = s.replace(/-/g, "+").replace(/_/g, "/");
  const bin = atob(t);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

// The application public key is the raw 32-byte Ed25519 key as hex (as
// shown in the Discord portal); WebCrypto wants SPKI DER, so wrap it.
function ed25519Spki(pubkey) {
  const s = String(pubkey || "").trim();
  let bytes;
  if (/^[0-9a-fA-F]{64}$/.test(s)) {
    bytes = new Uint8Array(32);
    for (let i = 0; i < 32; i++) bytes[i] = parseInt(s.substr(i * 2, 2), 16);
  } else {
    bytes = b64urlDecode(s);
  }
  if (bytes.length === 32) {
    const prefix = [
      0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x03, 0x21, 0x00,
    ];
    const der = new Uint8Array(prefix.length + 32);
    der.set(prefix, 0);
    der.set(bytes, prefix.length);
    bytes = der;
  }
  return bytes;
}

async function verifySig(rawBody, sigHeader, tsHeader, pubkeyB64) {
  try {
    // Discord sends base64url; accept raw hex too (test harness).
    let sig;
    const s = String(sigHeader || "").trim();
    if (/^[0-9a-fA-F]{128}$/.test(s)) {
      sig = new Uint8Array(64);
      for (let i = 0; i < 64; i++) sig[i] = parseInt(s.substr(i * 2, 2), 16);
    } else {
      sig = b64urlDecode(s);
    }
    const ts = new TextEncoder().encode(tsHeader);
    const pub = await crypto.subtle.importKey(
      "spki",
      ed25519Spki(pubkeyB64),
      { name: "Ed25519" },
      false,
      ["verify"],
    );
    const enc = new TextEncoder();
    const bodyBytes = enc.encode(rawBody);
    const signed = new Uint8Array(ts.length + bodyBytes.length);
    signed.set(ts, 0);
    signed.set(bodyBytes, ts.length);
    return await crypto.subtle.verify({ name: "Ed25519" }, pub, sig, signed);
  } catch (e) {
    log("verify failed:", String(e));
    return false;
  }
}

function randomChars(n) {
  const abc = "abcdefghijklmnopqrstuvwxyz0123456789";
  const buf = new Uint8Array(n);
  crypto.getRandomValues(buf);
  let s = "";
  for (let i = 0; i < n; i++) s += abc[buf[i] % abc.length];
  return s;
}

const genName = () => "gen" + randomChars(9);
const genSid = () => randomChars(8);

function genPassword() {
  const buf = crypto.getRandomValues(new Uint8Array(16));
  let s = "";
  for (const b of buf) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// Components V2 — proxy card, the original layout.
function buttonsRow(interactive) {
  const buttons = [];
  if (interactive) {
    buttons.push({ type: 2, style: 2, label: "Reissue", custom_id: "reissue" });
  }
  buttons.push({
    type: 2,
    style: 5,
    label: "プロキシ設定",
    url: "https://ur.io/app/proxies",
  });
  buttons.push({ type: 2, style: 5, label: "URnetwork", url: "https://ur.io/" });
  return { type: 1, components: buttons };
}

function components(body, interactive = true) {
  const p = (body && body.proxy) || {};
  const created =
    (body && body.reissued_at) || (body && body.created_at) || "";
  const sid = body && body.sid ? " · session `" + body.sid + "`" : "";
  const proxyText =
    "**HTTP**\n`" +
    (p.http_proxy_url || "-") +
    "`\n**HTTPS**\n`" +
    (p.https_proxy_url || "-") +
    "`\n**auth_token**\n`" +
    (p.auth_token || "-") +
    "`";
  const meta =
    "host `" +
    (p.proxy_host || "-") +
    "` · http:" +
    (p.http_proxy_port || "-") +
    " https:" +
    (p.https_proxy_port || "-") +
    sid +
    " · " +
    created;

  return [
    {
      type: 17,
      accent_color: 0x57f287,
      components: [
        { type: 10, content: "# " + ((body && body.network_name) || "-") },
        { type: 14, divider: true, spacing: 1 },
        {
          type: 9,
          components: [
            {
              type: 10,
              content:
                "**作成に使ったメール**\n`" +
                ((body && body.user_auth) || "-") +
                "`",
            },
          ],
          accessory: {
            type: 2,
            style: 5,
            label: "ur.io/app",
            url: "https://ur.io/app",
          },
        },
        { type: 14, divider: true, spacing: 1 },
        { type: 10, content: proxyText },
        { type: 14, divider: true, spacing: 1 },
        { type: 10, content: meta },
        buttonsRow(interactive),
      ],
    },
  ];
}

function payload(body, interactive = true) {
  return {
    flags: V2,
    username: "gen",
    allowed_mentions: { parse: [] },
    components: components(body, interactive),
  };
}

function v2(body, color, text, interactive) {
  return {
    flags: V2,
    username: "gen",
    allowed_mentions: { parse: [] },
    components: [
      {
        type: 17,
        accent_color: color,
        components: [
          { type: 10, content: "# " + ((body && body.network_name) || "-") },
          { type: 14, divider: true, spacing: 1 },
          { type: 10, content: text },
          buttonsRow(interactive),
        ],
      },
    ],
  };
}

const errorPayload = (body, msg) =>
  v2(body, 0xed4245, "reissue failed — " + String(msg || "unknown"), true);

// ------------------------------------------------------------------ ur.io
// Mirrors the CLI (api/client.py + api/network.py).
const API = "https://api.bringyour.com";
const CLIENT_VERSION = "1.0.0-ur";
const DEFAULT_TZ = "Asia/Tokyo";
const DEFAULT_LOCALES = ["en-US", "en"];

const authHeaders = (jwt) => {
  const h = {
    accept: "application/json",
    "user-agent": "gen/1.0",
    "x-client-version": CLIENT_VERSION,
  };
  if (jwt) h.authorization = "Bearer " + jwt;
  return h;
};

/** JSON call with retries on network errors and 5xx (incl. Cloudflare 530). */
async function apiCall(jwt, method, path, body) {
  let last = { ok: false, status: 0, body: null };
  for (let attempt = 0; attempt < 3; attempt++) {
    if (attempt) await sleep(700 * attempt);
    let res;
    try {
      res = await fetch(API + path, {
        method,
        headers: {
          ...authHeaders(jwt),
          ...(body === undefined ? {} : { "content-type": "application/json" }),
        },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch (e) {
      last = { ok: false, status: 0, body: { error: { message: String(e) } } };
      continue;
    }
    let j = null;
    try {
      j = await res.json();
    } catch (e) {
      /* not json */
    }
    last = { ok: res.ok, status: res.status, body: j };
    if (res.status < 500) return last;
    log("[api]", method, path, "→", res.status, "retrying...");
  }
  return last;
}

function apiError(step, r) {
  const err = r.body && r.body.error;
  const msg =
    typeof err === "string"
      ? err
      : (err && err.message) ||
        (r.body && r.body.message) ||
        (r.body ? JSON.stringify(r.body) : "");
  return new Error(
    step + " failed: HTTP " + r.status + (msg ? " — " + msg : ""),
  );
}

function authClientBody(state, location) {
  return {
    description: "gen cli",
    device_spec: "gen/cli",
    proxy_config: {
      enable_wg: false,
      initial_device_state: {
        location: { connect_location_id: location },
      },
    },
    time_zone: (state && state.time_zone) || DEFAULT_TZ,
    locale: "en-US",
    locales: (state && state.locales) || DEFAULT_LOCALES,
  };
}

async function removeClient(jwt, clientId) {
  const r = await apiCall(jwt, "POST", "/network/remove-client", {
    client_id: clientId,
  });
  if (!r.ok) log("[reissue] remove-client failed (continuing):", r.status);
  return r;
}

async function listClients(jwt) {
  const r = await apiCall(jwt, "GET", "/network/proxies");
  if (!r.ok) return null;
  return (r.body && r.body.clients) || [];
}

function limitExceeded(r) {
  const e = r.body && r.body.error;
  return !!(e && e.client_limit_exceeded);
}

async function sweepClients(jwt) {
  const clients = (await listClients(jwt)) || [];
  for (const c of clients) {
    if (c && c.client_id) await removeClient(jwt, c.client_id);
  }
  return clients.length;
}

async function reissue(state) {
  let jwt = state.by_jwt;
  if (!jwt) throw new Error("state has no by_jwt — recreate the account");

  // 1. refresh the JWT (keeps a rotated token if the server hands one out)
  const rr = await apiCall(jwt, "POST", "/auth/network-refresh");
  const rotated = rr.body && rr.body.by_jwt;
  if (!rr.ok && !rotated) throw apiError("network-refresh", rr);
  jwt = rotated || jwt;

  // 2. the plan allows 1 active proxy: free the known one, then sweep
  //    leftovers from older reissues that still hold the slot.
  if (state.client_id) await removeClient(jwt, state.client_id);
  const leftovers = await sweepClients(jwt);
  if (leftovers) log("[reissue] cleared", leftovers, "leftover client(s)");

  // 3. issue the new proxy; if the stored location fails, fall back
  let location = state.location || { best_available: true };
  let ac = await apiCall(
    jwt,
    "POST",
    "/network/auth-client",
    authClientBody(state, location),
  );
  if (!ac.ok && limitExceeded(ac)) {
    log("[reissue] plan slot still busy — sweeping again");
    await sweepClients(jwt);
    await sleep(800);
    ac = await apiCall(
      jwt,
      "POST",
      "/network/auth-client",
      authClientBody(state, location),
    );
  }
  if (!ac.ok && !(location && location.best_available === true)) {
    log("[reissue] location failed, retrying best_available");
    location = { best_available: true };
    ac = await apiCall(
      jwt,
      "POST",
      "/network/auth-client",
      authClientBody(state, location),
    );
  }
  if (!ac.ok) throw apiError("auth-client", ac);
  const pc = (ac.body && ac.body.proxy_config_result) || {};
  if (!pc.proxy_host) throw apiError("auth-client", ac);

  return {
    by_jwt: jwt,
    by_client_jwt: (ac.body && ac.body.by_client_jwt) || state.by_client_jwt,
    network_id: (ac.body && ac.body.network_id) || state.network_id,
    client_id: ac.body && ac.body.client_id,
    location,
    proxy: pc,
    reissued_at: nowIso(),
  };
}

// ------------------------------------------------------------ temp-mail
// Our own Cloudflare Email Routing worker.
const mailBase = (env) =>
  (env.MAIL_BASE || "https://temp-mail.bogyupyo643.workers.dev").replace(
    /\/+$/,
    "",
  );

async function mailCall(env, path, init) {
  try {
    const res = await fetch(mailBase(env) + path, {
      ...init,
      headers: {
        accept: "application/json",
        "user-agent": "gen/1.0",
        ...(init && init.body ? { "content-type": "application/json" } : {}),
        ...((init && init.headers) || {}),
      },
    });
    let j = null;
    try {
      j = await res.json();
    } catch (e) {
      /* not json */
    }
    return { ok: res.ok, status: res.status, body: j };
  } catch (e) {
    return { ok: false, status: 0, body: { error: { message: String(e) } } };
  }
}

async function mailCreate(env) {
  const r = await mailCall(env, "/create", { method: "POST", body: "{}" });
  if (!r.ok || !r.body || !r.body.address) {
    throw new Error("temp-mail /create failed: HTTP " + r.status);
  }
  return { address: r.body.address, token: r.body.token };
}

async function mailMessages(env, address, token) {
  const q =
    "/messages?address=" +
    encodeURIComponent(address) +
    "&token=" +
    encodeURIComponent(token) +
    "&limit=20";
  const r = await mailCall(env, q, {});
  if (!r.ok) return [];
  return (r.body && r.body.messages) || [];
}

function messageText(msg) {
  const text = (msg && msg.text) || "";
  if (text) return text;
  let html = (msg && msg.html) || "";
  if (Array.isArray(html)) html = html.join("\n");
  html = html
    .replace(/<br\s*\/?>|<\/p>|<\/div>|<\/h[1-6]>|<\/li>/gi, "\n")
    .replace(/<[^>]+>/g, " ");
  return html
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&nbsp;/g, " ");
}

function extractCode(text) {
  if (!text) return null;
  for (const line of text.split("\n")) {
    if (/\b(code|pin)\b/i.test(line)) {
      for (const tok of line.match(/[A-Za-z0-9]{4,16}/g) || []) {
        if (/[0-9]/.test(tok) && /[A-Za-z]/.test(tok)) return tok;
        if (/^\d{6,10}$/.test(tok)) return tok;
      }
    }
  }
  let m = text.match(/\b(?=[0-9a-f]*\d)[0-9a-f]{8}\b/i);
  if (m) return m[0];
  m = text.match(/\b(\d{6,10})\b/);
  return m ? m[1] : null;
}

async function waitCode(env, address, token, timeoutSec) {
  const deadline = Date.now() + timeoutSec * 1000;
  while (Date.now() < deadline) {
    const msgs = await mailMessages(env, address, token);
    for (const m of msgs) {
      const code = extractCode(messageText(m));
      if (code) return code;
    }
    await sleep(3000);
  }
  return null;
}

// ------------------------------------------------------------ discord api
async function discord(method, path, token, body) {
  const res = await fetch("https://discord.com/api/v10" + path, {
    method,
    headers: {
      authorization: "Bot " + token,
      "content-type": "application/json",
      "user-agent": "gen/1.0",
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let j = null;
  try {
    j = await res.json();
  } catch (e) {
    /* not json */
  }
  return { ok: res.ok, status: res.status, body: j };
}

async function patchMessage(token, channel, messageId, pl, tag) {
  const r = await discord(
    "PATCH",
    "/channels/" + channel + "/messages/" + messageId,
    token,
    pl,
  );
  if (!r.ok) log(tag + " edit failed:", r.status, JSON.stringify(r.body));
  return r;
}

async function sendMessage(token, channel, pl, tag) {
  const r = await discord("POST", "/channels/" + channel + "/messages", token, pl);
  if (!r.ok) log(tag + " post failed:", r.status, JSON.stringify(r.body));
  return r;
}

async function deleteMessage(token, channel, messageId) {
  const r = await discord(
    "DELETE",
    "/channels/" + channel + "/messages/" + messageId,
    token,
  );
  if (!r.ok && r.status !== 404) {
    log("delete message failed:", r.status, JSON.stringify(r.body));
  }
  return r;
}

async function replaceMessage(token, channel, oldId, pl) {
  const post = await sendMessage(token, channel, pl, "post");
  if (post.ok && oldId) await deleteMessage(token, channel, oldId);
  if (!post.ok && oldId) await patchMessage(token, channel, oldId, pl, "patch");
  return post;
}

/** Interaction followup (ephemeral by default in our calls). */
async function followup(interaction, content, flags = EPHEMERAL) {
  const app = interaction.application_id;
  const tok = interaction.token;
  if (!app || !tok) return;
  const res = await fetch(
    "https://discord.com/api/v10/webhooks/" + app + "/" + tok,
    {
      method: "POST",
      headers: { "content-type": "application/json", "user-agent": "gen/1.0" },
      body: JSON.stringify({ content, flags }),
    },
  );
  if (!res.ok) log("followup failed:", res.status, await res.text());
}

/** Edit the deferred response (@original) — plain text result notice. */
async function editOriginal(interaction, content) {
  const app = interaction.application_id;
  const tok = interaction.token;
  if (!app || !tok) return;
  const res = await fetch(
    "https://discord.com/api/v10/webhooks/" + app + "/" + tok + "/messages/@original",
    {
      method: "PATCH",
      headers: { "content-type": "application/json", "user-agent": "gen/1.0" },
      body: JSON.stringify({ content }),
    },
  );
  if (!res.ok) log("editOriginal failed:", res.status, await res.text());
}

// ------------------------------------------------------------------ state
async function loadState(env, key) {
  try {
    return await env.STATE.get(key, "json");
  } catch (e) {
    log("state read failed:", String(e));
    return null;
  }
}

async function saveState(env, key, value) {
  try {
    await env.STATE.put(key, JSON.stringify(value));
  } catch (e) {
    log("state write failed:", String(e));
  }
}

// -------------------------------------------------------------- registry
async function saveAccount(env, rec) {
  if (!rec.sid) rec.sid = genSid();
  await saveState(env, "acct:" + rec.sid, rec);
  let idx = (await env.STATE.get("acct:index", "json")) || [];
  idx = [rec.sid, ...idx.filter((s) => s !== rec.sid)];
  await saveState(env, "acct:index", idx);
  return rec;
}

async function listAccounts(env, limit = 25) {
  const idx = (await env.STATE.get("acct:index", "json")) || [];
  // one KV round-trip instead of N sequential reads (interaction ACK is 3s)
  const recs = await Promise.all(
    idx.slice(0, limit).map(async (sid) => {
      try {
        return await env.STATE.get("acct:" + sid, "json");
      } catch (e) {
        return null;
      }
    }),
  );
  const out = recs.filter(Boolean);
  // newest account first, regardless of which surface registered it last
  const stamp = (r) => Date.parse(r.created_at || "") || 0;
  out.sort((a, b) => stamp(b) - stamp(a));
  out.total = idx.length; // array property: not serialized, used for counts
  return out;
}

async function getAccount(env, sid) {
  return loadState(env, "acct:" + sid);
}

// ----------------------------------------------------------------- panel
function panelPayload(env, records) {
  const accounts = records.total || records.length;
  const proxies = records.total || records.filter((r) => r.proxy && r.proxy.proxy_host).length;
  const latest = records[0]
    ? "`" +
      (records[0].sid || "-") +
      "` " +
      (records[0].network_name || "") +
      " · " +
      ((records[0].created_at || "").slice(0, 16).replace("T", " ") || "-")
    : "—";
  return {
    flags: V2,
    username: "gen",
    allowed_mentions: { parse: [] },
    components: [
      {
        type: 17,
        accent_color: 0x5865f2,
        components: [
          { type: 10, content: "# gen panel" },
          { type: 14, divider: true, spacing: 1 },
          {
            type: 10,
            content:
              "**accounts** " +
              accounts +
              "  ·  **proxies** " +
              proxies +
              "\nlast  " +
              latest,
          },
          { type: 14, divider: true, spacing: 1 },
          {
            type: 10,
            content:
              "create posts the card to <#" +
              env.NOTIFY_CHANNEL +
              ">\naccounts / proxies open a private list — press a session for details",
          },
          {
            type: 1,
            components: [
              {
                type: 2,
                style: 3,
                label: "Create account",
                custom_id: "panel:create",
              },
              {
                type: 2,
                style: 2,
                label: "Accounts",
                custom_id: "panel:accounts",
              },
              {
                type: 2,
                style: 2,
                label: "Proxies",
                custom_id: "panel:proxies",
              },
            ],
          },
        ],
      },
    ],
  };
}

async function refreshPanel(env) {
  const token = env.BOT_TOKEN || env.DISCORD_BOT_TOKEN;
  const channel = env.PANEL_CHANNEL;
  if (!token || !channel) return;
  const mid = await env.STATE.get("panel:message");
  if (!mid) return;
  const records = await listAccounts(env);
  const pl = panelPayload(env, records);
  const r = await patchMessage(
    token,
    channel,
    mid,
    { components: pl.components },
    "panel",
  );
  if (r.status === 404) await env.STATE.delete("panel:message");
}

function accountsPayload(records) {
  const shown = records.slice(0, 25);
  let lines = shown.length
    ? shown
        .map((r, i) => {
          const created = (r.created_at || "").slice(0, 16).replace("T", " ");
          return (
            "`" +
            String(i + 1).padStart(2, "0") +
            "` **" +
            (r.network_name || "-") +
            "**  ·  `" +
            (r.sid || "-") +
            "`  ·  " +
            created
          );
        })
        .join("\n")
    : "no accounts yet — press Create account";
  const total = records.total || records.length;
  if (total > shown.length) {
    lines += "\n… " + (total - shown.length) + " more";
  }
  const comps = [
    { type: 10, content: "# accounts" },
    { type: 14, divider: true, spacing: 1 },
    { type: 10, content: lines },
  ];
  if (shown.length) {
    comps.push({ type: 14, divider: true, spacing: 1 });
    comps.push({
      type: 1,
      components: [
        {
          type: 3,
          custom_id: "acct:pick",
          placeholder: "pick a session for details",
          options: shown.map((r) => ({
            label: (r.network_name || r.sid).slice(0, 100),
            value: r.sid,
            description: (
              (r.sid || "") +
              " · " +
              ((r.proxy && r.proxy.proxy_host) || "no proxy") +
              " · " +
              ((r.created_at || "").slice(0, 10) || "-")
            ).slice(0, 100),
          })),
        },
      ],
    });
  }
  return { flags: V2 | EPHEMERAL, components: [{ type: 17, accent_color: 0x5865f2, components: comps }] };
}

function proxiesPayload(records) {
  const withProxy = records.filter((r) => r.proxy && r.proxy.proxy_host).slice(0, 20);
  let lines = withProxy.length
    ? withProxy
        .map(
          (r) =>
            "**" +
            (r.network_name || "-") +
            "**  ·  `" +
            (r.sid || "-") +
            "`\n`" +
            r.proxy.proxy_host +
            "`  http:" +
            (r.proxy.http_proxy_port || "-") +
            "  https:" +
            (r.proxy.https_proxy_port || "-") +
            "\ntoken …`" +
            String(r.proxy.auth_token || "").slice(-8) +
            "`",
        )
        .join("\n\n")
    : "no proxies yet";
  const total = records.total || records.length;
  if (total > withProxy.length) {
    lines += "\n\n… " + (total - withProxy.length) + " more";
  }
  return {
    flags: V2 | EPHEMERAL,
    components: [
      {
        type: 17,
        accent_color: 0x5865f2,
        components: [
          { type: 10, content: "# proxies" },
          { type: 14, divider: true, spacing: 1 },
          { type: 10, content: lines },
        ],
      },
    ],
  };
}

function detailPayload(rec) {
  const p = rec.proxy || {};
  const sid = rec.sid || "-";
  return {
    flags: V2 | EPHEMERAL,
    components: [
      {
        type: 17,
        accent_color: 0x57f287,
        components: [
          { type: 10, content: "# " + (rec.network_name || "-") },
          { type: 14, divider: true, spacing: 1 },
          {
            type: 10,
            content:
              "**session**\n`" +
              sid +
              "`\n**email**\n`" +
              (rec.user_auth || "-") +
              "`\n**password**\n`" +
              (rec.password || "-") +
              "`",
          },
          { type: 14, divider: true, spacing: 1 },
          {
            type: 10,
            content:
              "**HTTP**\n`" +
              (p.http_proxy_url || "-") +
              "`\n**HTTPS**\n`" +
              (p.https_proxy_url || "-") +
              "`\n**auth_token**\n`" +
              (p.auth_token || "-") +
              "`",
          },
          { type: 14, divider: true, spacing: 1 },
          {
            type: 10,
            content:
              "client `" +
              (rec.client_id || "-") +
              "`\nnetwork `" +
              (rec.network_id || "-") +
              "`\nhost `" +
              (p.proxy_host || "-") +
              "` · http:" +
              (p.http_proxy_port || "-") +
              " https:" +
              (p.https_proxy_port || "-") +
              "\ncreated " +
              ((rec.created_at || "-").slice(0, 19).replace("T", " ")) +
              " · reissued " +
              ((rec.reissued_at || "—").slice(0, 19).replace("T", " ")),
          },
          {
            type: 1,
            components: [
              {
                type: 2,
                style: 2,
                label: "Reissue",
                custom_id: "acct:reissue:" + sid,
              },
              {
                type: 2,
                style: 1,
                label: "Send card",
                custom_id: "acct:post:" + sid,
              },
              {
                type: 2,
                style: 5,
                label: "ur.io/app",
                url: "https://ur.io/app",
              },
            ],
          },
        ],
      },
    ],
  };
}

// ------------------------------------------------------------------ flow
async function doReissue(env, state, oldMessageId, channel, log2) {
  // No Discord here: this Worker only rotates the proxy and updates its own
  // registry. There is no bot token and nothing is posted or deleted.
  const updated = await reissue(state);
  const merged = { ...state, ...updated };
  log2("new proxy " + (merged.proxy && merged.proxy.proxy_host));
  if (merged.sid) await saveAccount(env, merged);
  return { state: merged, message_id: oldMessageId || null };
}

async function onCardPress(interaction, env) {
  const tag = "[btn reissue]";
  const messageId = String((interaction.message && interaction.message.id) || "");
  const channel = String(interaction.channel_id || "");
  const state = await loadState(env, messageId);
  if (!state) {
    log(tag, "no state for", messageId);
    await followup(interaction, "not registered — nothing to reissue here.");
    return;
  }
  try {
    await doReissue(env, state, messageId, channel, (...a) => log(tag, ...a));
  } catch (e) {
    const msg = e && e.message ? e.message : String(e);
    log(tag, "reissue error:", msg);
    const token = env.BOT_TOKEN || env.DISCORD_BOT_TOKEN;
    if (token && channel) {
      await patchMessage(token, channel, messageId, errorPayload(state, msg), "error");
    }
  }
}

// ------------------------------------------------------------- creation
async function runCreateJob(env, job, storage) {
  const save = async (patch) => {
    Object.assign(job, patch);
    await storage.put("job", job);
  };

  const tz = job.time_zone || env.TZ || DEFAULT_TZ;
  const locales = DEFAULT_LOCALES;
  const location = job.location || (env.COUNTRY ? { country_code: env.COUNTRY } : { best_available: true });

  // 1. free network name
  if (!job.name) {
    let name = null;
    for (let i = 0; i < 10; i++) {
      const cand = genName();
      const chk = await apiCall(null, "POST", "/auth/network-check", {
        network_name: cand,
      });
      if (chk.ok && chk.body && chk.body.available) {
        name = cand;
        break;
      }
    }
    if (!name) throw new Error("could not find a free network name");
    await save({ name });
    log("[create] name", name);
  }

  // 2. temp-mail inbox
  if (!job.address) {
    const mb = await mailCreate(env);
    await save({
      address: mb.address,
      mail_token: mb.token,
      password: genPassword(),
      user_name: "anon" + crypto.randomUUID(),
    });
    log("[create] inbox", job.address);
  }

  // 3. create the network
  if (!job.created) {
    const nc = await apiCall(null, "POST", "/auth/network-create", {
      time_zone: tz,
      locales,
      user_name: job.user_name,
      network_name: job.name,
      terms: true,
      product_updates: false,
      acquisition: { channel: "web", landing_path: "/" },
      user_auth: job.address,
      password: job.password,
    });
    if (!nc.ok || !(nc.body && nc.body.network)) {
      throw apiError("network-create", nc);
    }
    await save({ created: true });
    log("[create] network created", job.name);
  }

  // 4. wait for the verification mail
  if (!job.jwt) {
    const timeout = parseInt(env.VERIFY_TIMEOUT || "180", 10);
    const code =
      job.code || (await waitCode(env, job.address, job.mail_token, timeout));
    if (!code) {
      throw new Error("verification code never arrived — inbox " + job.address);
    }
    if (!job.code) await save({ code });

    // 5. verify
    const v = await apiCall(null, "POST", "/auth/verify", {
      time_zone: tz,
      locales,
      user_auth: job.address,
      verify_code: code,
    });
    let jwt = v.body && v.body.network && v.body.network.by_jwt;
    if (!jwt) throw apiError("auth/verify", v);
    // 6. refresh (optional)
    const rr = await apiCall(jwt, "POST", "/auth/network-refresh");
    if (rr.body && rr.body.by_jwt) jwt = rr.body.by_jwt;
    await save({ jwt });
    log("[create] verified");
  }

  // 7. issue the proxy
  if (!job.proxy) {
    let loc = location;
    let ac = await apiCall(
      job.jwt,
      "POST",
      "/network/auth-client",
      authClientBody({ time_zone: tz, locales }, loc),
    );
    if (!ac.ok && !(loc && loc.best_available === true)) {
      loc = { best_available: true };
      ac = await apiCall(
        job.jwt,
        "POST",
        "/network/auth-client",
        authClientBody({ time_zone: tz, locales }, loc),
      );
    }
    if (!ac.ok) throw apiError("auth-client", ac);
    const pc = (ac.body && ac.body.proxy_config_result) || {};
    if (!pc.proxy_host) throw apiError("auth-client", ac);
    await save({
      jwt: job.jwt,
      by_client_jwt: ac.body.by_client_jwt,
      client_id: ac.body.client_id,
      network_id: ac.body.network_id,
      proxy: pc,
      location: loc,
    });
    log("[create] proxy", pc.proxy_host);
  }

  // 8. save the account in the registry (no Discord card in this Worker)
  if (!job.sid) {
    const rec = {
      sid: genSid(),
      network_name: job.name,
      user_auth: job.address,
      password: job.password,
      user_name: job.user_name,
      time_zone: tz,
      locales,
      location: job.location || location,
      by_jwt: job.jwt,
      by_client_jwt: job.by_client_jwt,
      network_id: job.network_id,
      client_id: job.client_id,
      proxy: job.proxy,
      created_at: nowIso(),
    };
    await saveAccount(env, rec);
    await save({ sid: rec.sid });
    log("[create] saved sid", rec.sid, "proxy", rec.proxy && rec.proxy.proxy_host);
  }
  return job;
}

/**
 * Durable Object that runs one account-creation job on an alarm.
 * Alarms may run for up to 15 minutes — enough to wait for the mail.
 */
export class JobRunner {
  constructor(state, env) {
    this.state = state;
    this.env = env;
  }

  async fetch(request) {
    const job = await request.json();
    await this.state.storage.put("job", job);
    await this.state.storage.setAlarm(Date.now() + 50);
    return new Response("ok");
  }

  async alarm() {
    const job = await this.state.storage.get("job");
    if (!job) return;
    try {
      await runCreateJob(this.env, job, this.state.storage);
      await this.state.storage.delete("job");
    } catch (e) {
      const msg = e && e.message ? e.message : String(e);
      log("[job] failed:", msg);
      if (job.interaction) {
        await editOriginal(job.interaction, "create failed — " + msg);
      }
      await this.state.storage.delete("job");
    }
  }
}

async function startCreateJob(env, opts) {
  const id = env.JOBS.idFromName("job-" + crypto.randomUUID());
  const stub = env.JOBS.get(id);
  const job = {
    time_zone: env.TZ || DEFAULT_TZ,
    location: env.COUNTRY ? { country_code: env.COUNTRY } : { best_available: true },
    started_at: nowIso(),
    ...(opts || {}),
  };
  await stub.fetch("https://job/start", {
    method: "POST",
    body: JSON.stringify(job),
  });
  return id.toString();
}

// ------------------------------------------------------------------ routes
export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;

    if (request.method === "GET" && path === "/health") {
      return json({
        ok: true,
        service: "promo-proxy-api",
        panel: env.PANEL_CHANNEL || null,
        notify: env.NOTIFY_CHANNEL || null,
      });
    }

    // ---- POST /register — remember message state + account registry
    if (request.method === "POST" && path === "/register") {
      const auth = request.headers.get("authorization") || "";
      const want = "Bearer " + (env.REGISTER_SECRET || "");
      if (!env.REGISTER_SECRET || auth !== want) {
        return json({ error: "unauthorized" }, 401);
      }
      let body;
      try {
        body = await request.json();
      } catch (e) {
        return json({ error: "bad json" }, 400);
      }
      if (!body.message_id || !body.by_jwt) {
        return json({ error: "message_id and by_jwt required" }, 400);
      }
      await saveState(env, String(body.message_id), body);
      if (body.sid) {
        await saveAccount(env, { ...body });
      }
      log("register:", body.message_id, body.network_name || "", body.sid || "");
      return json({ ok: true });
    }

    // ---- POST /accounts — full records for the CLI import
    if (request.method === "POST" && path === "/accounts") {
      const auth = request.headers.get("authorization") || "";
      const want = "Bearer " + (env.REGISTER_SECRET || "");
      if (!env.REGISTER_SECRET || auth !== want) {
        return json({ error: "unauthorized" }, 401);
      }
      const accounts = await listAccounts(env, 40);
      return json({
        ok: true,
        total: accounts.total || accounts.length,
        accounts,
      });
    }

    // ---- POST /reissue — same flow as the card button (CLI/tests)
    if (request.method === "POST" && path === "/reissue") {
      const auth = request.headers.get("authorization") || "";
      const want = "Bearer " + (env.REGISTER_SECRET || "");
      if (!env.REGISTER_SECRET || auth !== want) {
        return json({ error: "unauthorized" }, 401);
      }
      let body;
      try {
        body = await request.json();
      } catch (e) {
        return json({ error: "bad json" }, 400);
      }
      const state =
        (await loadState(env, String(body.sid ? "acct:" + body.sid : body.message_id))) ||
        (await getAccount(env, String(body.sid || "")));
      if (!state) return json({ error: "not registered" }, 404);
      try {
        const out = await doReissue(
          env,
          state,
          String(body.message_id || state.notify_message_id || ""),
          String(body.channel_id || state.channel_id || env.NOTIFY_CHANNEL || ""),
          (...a) => log("[reissue]", ...a),
        );
        return json({ ok: true, message_id: out.message_id, state: out.state });
      } catch (e) {
        const msg = e && e.message ? e.message : String(e);
        log("[reissue] error:", msg);
        return json({ ok: false, error: msg }, 500);
      }
    }

    // ---- POST /create — start a creation job without pressing the panel
    if (request.method === "POST" && path === "/create") {
      const auth = request.headers.get("authorization") || "";
      const want = "Bearer " + (env.REGISTER_SECRET || "");
      if (!env.REGISTER_SECRET || auth !== want) {
        return json({ error: "unauthorized" }, 401);
      }
      const jobId = await startCreateJob(env, {});
      return json({ ok: true, job: jobId });
    }

    return json({ error: "not found" }, 404);
  },
};
