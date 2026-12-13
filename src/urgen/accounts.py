"""Account creation pipeline: name check → temp-mail → create → verify → issue proxy."""

from __future__ import annotations

import random
import secrets
import string
import time
import uuid

import config
import notify
from api import client, mail, network
from log import console, fail, GenError
from store import save_state


def gen_name():
    alphabet = string.ascii_lowercase + string.digits
    return "gen" + "".join(random.choices(alphabet, k=9))


def gen_password():
    return secrets.token_urlsafe(16)


def gen_sid():
    """Short unique session id shown on cards and in the panel."""
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(8))


def create_one(
    name=None,
    country=None,
    location_id=None,
    tz=None,
    verify_timeout=None,
    webhook=None,
    quiet=False,
):
    """Create a single account and issue its proxy. Returns the saved state."""
    tz = tz or config.CFG["tz"]
    locales = config.DEFAULT_LOCALES
    verify_timeout = verify_timeout or config.CFG["verify_timeout"]

    # 1. free network name
    fixed_name = bool(name)
    for _ in range(10):
        candidate = name or gen_name()
        chk = network.network_check(candidate)
        if chk.get("available"):
            name = candidate
            break
        if fixed_name:
            fail(f"network name already taken: {name}")
        name = None
    else:
        fail("could not find a free network name")
    if not quiet:
        console.ok("Name", f"available: {name}")

    # 2. temp-mail inbox
    if not quiet:
        console.info("Requesting a temp-mail address...")
    address, mail_pw, mail_token, mail_provider = mail.create()
    mail_base = config.MAIL_BASE
    console.ok("Inbox", f"{address} ({mail_provider})")

    # 3. create the network
    password = gen_password()
    user_name = "anon" + str(uuid.uuid4())
    body = {
        "time_zone": tz,
        "locales": locales,
        "user_name": user_name,
        "network_name": name,
        "terms": True,
        "product_updates": False,
        "acquisition": {"channel": "web", "landing_path": "/"},
        "user_auth": address,
        "password": password,
    }
    if not quiet:
        console.info(f"Creating network {name} ...")
    r = network.network_create(body)
    if client.err_of(r) or not r.get("network"):
        client.die_api("network-create", r)

    # 4. wait for the verification mail
    if not quiet:
        console.info(f"Waiting for the verification code (max {verify_timeout}s)...")
    started = time.time()

    def tick():
        left = verify_timeout - (time.time() - started)
        if int(left) % 15 < 3:
            console.info(f"  ...still waiting ({max(0, int(left))}s left)")

    code, mail_body = mail.wait_code(
        address, mail_token, mail_base, timeout=verify_timeout, on_tick=tick
    )
    if not code:
        fail(f"verification code never arrived — check the inbox: {address}")
    console.ok("Verify", f"code received: {code}")

    # 5. verify
    r = network.verify(
        {
            "time_zone": tz,
            "locales": locales,
            "user_auth": address,
            "verify_code": code,
        }
    )
    jwt = (
        (r.get("network") or {}).get("by_jwt")
        if isinstance(r.get("network"), dict)
        else None
    )
    if not jwt:
        if mail_body:
            print(mail_body, flush=True)
        client.die_api("auth/verify", r)
    console.ok("Auth", "JWT acquired — email verified")

    # 6. refresh JWT (optional, continues on failure)
    r2 = network.refresh(jwt)
    if r2.get("by_jwt"):
        jwt = r2["by_jwt"]
        console.ok("Auth", "JWT refreshed")

    # 7. issue the proxy
    location = network.choose_location(country=country, location_id=location_id)
    if not quiet:
        console.info(f"Issuing proxy (location={location}) ...")
    r = network.auth_client(jwt, {"time_zone": tz, "locales": locales}, location=location)
    if client.err_of(r) and location != {"best_available": True}:
        console.warn(
            "Issue", f"location failed: {client.err_of(r)} → retrying best_available"
        )
        location = {"best_available": True}
        r = network.auth_client(
            jwt, {"time_zone": tz, "locales": locales}, location=location
        )
    if client.err_of(r):
        client.die_api("auth-client", r)
    pc = r.get("proxy_config_result") or {}
    if not pc.get("proxy_host"):
        client.die_api("auth-client", r)

    st = {
        "sid": gen_sid(),
        "network_name": name,
        "network_id": (r.get("network_id") or (r.get("client_id") or "")),
        "user_auth": address,
        "password": password,
        "user_name": user_name,
        "time_zone": tz,
        "locales": locales,
        "location": location,
        "by_jwt": jwt,
        "by_client_jwt": r.get("by_client_jwt"),
        "client_id": r.get("client_id"),
        "proxy": pc,
        "mail": {
            "provider": mail_provider,
            "address": address,
            "password": mail_pw,
            "token": mail_token,
        },
        "created_at": network.now_iso(),
    }
    p = save_state(st)
    mid = notify.send(st, kind="create", webhook=webhook)
    if mid:
        st["notify_message_id"] = mid
        p = save_state(st)
    console.ok("Saved", str(p))
    if not quiet:
        print_proxy(st)
    return st


def print_proxy(st):
    pc = st.get("proxy") or {}
    console.rule()
    console.info(f"account    {st.get('network_name')}")
    console.info(f"HTTP       {pc.get('http_proxy_url')}")
    console.info(f"HTTPS      {pc.get('https_proxy_url')}")
    console.info(
        f"host       {pc.get('proxy_host')} (http:{pc.get('http_proxy_port')} "
        f"https:{pc.get('https_proxy_port')})"
    )
    console.info("use it     choose \"Start local proxy\" from the menu")
    console.rule()


def create_accounts(count=None, country=None, location_id=None, tz=None,
                    verify_timeout=None, delay=None, webhook=None, quiet=False):
    """Create `count` accounts in a row. One outbound proxy per account."""
    count = count if count is not None else config.CFG["count"]
    delay = delay if delay is not None else config.CFG["delay"]
    country = country if country is not None else (config.CFG.get("country") or None)
    location_id = (
        location_id if location_id is not None else (config.CFG.get("location_id") or None)
    )
    verify_timeout = verify_timeout or config.CFG["verify_timeout"]

    pool = client.reset_pool()
    if pool.urls:
        console.ok(
            "Outbound proxy",
            f"loaded {len(pool.urls)} from {config.CFG['proxies_file']}",
        )
    else:
        console.info("No outbound proxy — connecting directly")

    ok = 0
    for i in range(count):
        if i:
            time.sleep(delay)
        if pool.urls:
            console.info(
                f"account {i + 1}/{count} → outbound proxy "
                f"{client.short_proxy(pool.current())}"
            )
        try:
            create_one(
                name=None,
                country=country,
                location_id=location_id,
                tz=tz,
                verify_timeout=verify_timeout,
                webhook=webhook,
                quiet=quiet,
            )
            ok += 1
        except GenError as e:
            console.err(f"account {i + 1}/{count}", e.message)
        except Exception as e:
            console.err(f"account {i + 1}/{count}", f"{type(e).__name__}: {e}")
        if pool.urls:
            pool.advance()  # next account uses the next proxy
    console.rule()
    console.ok("Done", f"{ok}/{count} accounts created")
    return ok
