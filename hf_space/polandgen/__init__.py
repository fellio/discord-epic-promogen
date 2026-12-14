#!/usr/bin/env python3
"""proxypoland.com account + proxy generator.

Reverse-engineered from a HAR capture. Flow (all JSON unless noted):

  POST /api/turnstile/cdata?action=signup     -> {"cdata", "expiresAt"}
  POST /api/auth/register {email, password, name, locale, website,
       marketingConsent, fingerprint, legacyFingerprint, clientSignals,
       turnstileToken}                       -> 201 {"message": "Account created"}
  GET  /api/auth/csrf                         -> {"csrfToken"}
  POST /api/auth/callback/credentials (form)  -> sets the NextAuth session cookie
  POST /api/auth/verify-code {code}           -> {"verified": true}   (4-digit mail code)
  GET  /api/trial                            -> {"allowed": bool, ...}
  POST /api/trial {fingerprint, clientSignals, turnstileToken}
                                             -> trial proxy credentials
  GET  /api/proxies                          -> [{id, host, httpPort, socksPort,
                                                 login, password, rotationUrl, ...}]
  POST /api/proxies/<id>/rotate               -> new modem IP (>= 60 s apart)

Notes from the capture:
- Signup and trial activation are protected by Cloudflare Turnstile, so the
  signup/verification/trial steps are driven in a real browser (browser.py);
  everything else can use the HTTP API with the browser's session cookie.
- The trial proxy is a rotating mobile proxy (100 MB quota) that expires
  ~24 h after activation; /api/trial then reports a cooldown (~1 h).
- The modem IP can be rotated from the dashboard or via rotationUrl.

    python3 polandgen/create.py          # one account -> JSON proxy line
"""
