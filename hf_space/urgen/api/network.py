"""URnetwork endpoint wrappers (reverse-engineered from the HAR capture).

Flow:
  POST /auth/network-check    {network_name}                 → available
  POST /auth/network-create   {...}                          → verification_required
  POST /auth/verify           {user_auth, verify_code}       → network.by_jwt
  POST /auth/network-refresh  (Bearer by_jwt)                → by_jwt
  POST /network/auth-client   (Bearer by_jwt, proxy_config)  → by_client_jwt + proxy_config_result
  POST /network/remove-client (Bearer by_jwt)                → frees the 1-proxy plan slot
  GET  /network/provider-locations                           → location list
"""

from __future__ import annotations

import time

import config
from api import client
from log import console, fail


def choose_location(country=None, location_id=None):
    if location_id:
        return {"location_id": location_id}
    if country:
        return {"country_code": country.lower()}
    return {"best_available": True}


def network_check(name):
    return client.api("POST", "/auth/network-check", {"network_name": name})


def network_create(body):
    return client.api("POST", "/auth/network-create", body)


def verify(body):
    return client.api("POST", "/auth/verify", body)


def refresh(jwt):
    return client.api("POST", "/auth/network-refresh", None, token=jwt)


def auth_client(jwt, st=None, location=None):
    location = location or {"best_available": True}
    body = {
        "description": "gen cli",
        "device_spec": "gen/cli",
        "proxy_config": {
            "enable_wg": False,
            "initial_device_state": {"location": {"connect_location_id": location}},
        },
        "time_zone": (st or {}).get("time_zone", config.DEFAULT_TZ),
        "locale": "en-US",
        "locales": (st or {}).get("locales", config.DEFAULT_LOCALES),
    }
    return client.api("POST", "/network/auth-client", body, token=jwt)


def remove_client(st):
    """Free the plan's single active-proxy slot before re-issuing."""
    cid = st.get("client_id")
    if not cid:
        return
    r = client.api(
        "POST", "/network/remove-client", {"client_id": cid}, token=st.get("by_jwt")
    )
    if client.err_of(r):
        console.warn("Reissue", f"could not remove existing client (continuing): {client.err_of(r)}")
    else:
        console.ok("Reissue", f"removed existing client {cid}")


def list_clients(jwt):
    """Active proxy clients on the account (GET /network/proxies)."""
    r = client.api("GET", "/network/proxies", token=jwt)
    if client.err_of(r):
        return []
    return r.get("clients") or []


def sweep_clients(jwt):
    """Remove every active proxy client.

    The free plan allows a single active proxy; a leftover client from an
    older reissue blocks auth-client with client_limit_exceeded.
    """
    removed = 0
    for c in list_clients(jwt):
        cid = c.get("client_id")
        if not cid:
            continue
        client.api("POST", "/network/remove-client", {"client_id": cid}, token=jwt)
        removed += 1
    return removed


def limit_exceeded(r):
    err = r.get("error")
    return isinstance(err, dict) and bool(err.get("client_limit_exceeded"))


def reissue(st):
    """Refresh JWT → remove old client → issue a new proxy. Saves state."""
    from store import save_state  # local import to avoid a cycle

    jwt = st.get("by_jwt")
    if not jwt:
        fail("state has no by_jwt — recreate the account")
    r = refresh(jwt)
    if client.err_of(r) and not r.get("by_jwt"):
        client.die_api("network-refresh", r)
    jwt = r.get("by_jwt") or jwt
    st["by_jwt"] = jwt
    # The plan allows 1 active proxy: drop the old one first.
    remove_client(st)
    r = auth_client(jwt, st, location=st.get("location"))
    if client.err_of(r) and limit_exceeded(r):
        # A leftover client from an earlier reissue is holding the slot.
        n = sweep_clients(jwt)
        console.warn(
            "Reissue",
            f"plan slot was busy — cleared {n} leftover client(s), retrying",
        )
        time.sleep(0.8)
        r = auth_client(jwt, st, location=st.get("location"))
    if client.err_of(r):
        client.die_api("auth-client", r)
    pc = r.get("proxy_config_result") or {}
    if not pc.get("proxy_host"):
        client.die_api("auth-client", r)
    st.update(
        {
            "by_jwt": jwt,
            "by_client_jwt": r.get("by_client_jwt"),
            "client_id": r.get("client_id"),
            "proxy": pc,
            "reissued_at": now_iso(),
        }
    )
    save_state(st)
    return st


def provider_locations(token=None):
    r = client.api("GET", "/network/provider-locations", token=token)
    if client.err_of(r):
        client.die_api("provider-locations", r)
    return r.get("locations") or []


def now_iso():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")
