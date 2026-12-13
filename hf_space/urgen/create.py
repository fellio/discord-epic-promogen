#!/usr/bin/env python3
"""Create one URnetwork account and issue its proxy; print the result as JSON.

Runs the ur.io "acc gen" pipeline (network name check -> temp-mail inbox ->
network-create -> mail verification -> verify -> issue proxy). stdout is kept
clean for the JSON line: the pipeline's chatty console output is captured and
forwarded to stderr, so the caller can parse stdout with json.loads.

    {"http": ..., "https": ..., "host": ..., "port": ..., "network_name": ..., "account": ...}
"""
from __future__ import annotations

import contextlib
import io
import json
import sys


def main() -> int:
    import accounts
    from api import client
    from log import GenError

    client.reset_pool()   # outbound proxies from proxies.txt (if any)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            st = accounts.create_one(quiet=True, webhook="")
    except GenError as exc:
        sys.stderr.write(buf.getvalue()[-4000:])
        sys.stderr.write(f"urgen failed: {exc.message}\n")
        return 1
    except Exception as exc:  # noqa: BLE001 - surface everything to the caller
        sys.stderr.write(buf.getvalue()[-4000:])
        sys.stderr.write(f"urgen failed: {type(exc).__name__}: {exc}\n")
        return 1
    sys.stderr.write(buf.getvalue()[-4000:])
    pc = st.get("proxy") or {}
    print(json.dumps({
        "http": pc.get("http_proxy_url") or "",
        "https": pc.get("https_proxy_url") or "",
        "host": pc.get("proxy_host") or "",
        "port": pc.get("https_proxy_port") or 0,
        "network_name": st.get("network_name") or "",
        "account": st.get("user_auth") or "",
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
