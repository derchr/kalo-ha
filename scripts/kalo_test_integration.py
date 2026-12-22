#!/usr/bin/env python3
"""Live test for the kalo integration's data layer — no Home Assistant needed.

Exercises the exact code the integration runs (custom_components/kalo/api.py
+ parse.py) against the real API.

Modes:
  default          reuse tokens from .kalo_tokens.json (run scripts/kalo_login.py
                   first — the refresh token only lives 30 min idle)
  --login          full headless form login (asks for e-mail + password)
  --no-fetch       only test token refresh/login, skip data fetches
"""

import argparse
import asyncio
import getpass
import importlib
import json
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOKENS_FILE = os.path.join(ROOT, ".kalo_tokens.json")


def load_kalo_modules():
    """Import api.py/parse.py without the HA-dependent package __init__."""
    pkg = types.ModuleType("kalo_pkg")
    pkg.__path__ = [os.path.join(ROOT, "custom_components", "kalo")]
    sys.modules["kalo_pkg"] = pkg
    return (
        importlib.import_module("kalo_pkg.api"),
        importlib.import_module("kalo_pkg.parse"),
    )


async def run(args) -> int:
    import aiohttp

    api, parse = load_kalo_modules()
    async with aiohttp.ClientSession() as session:
        if args.login:
            email = args.email or input("E-Mail: ").strip()
            password = (
                args.password
                or os.environ.get("KALO_PASSWORD")
                or getpass.getpass("Passwort: ")
            )
            if not email or not password:
                print("e-mail and password required")
                return 2
            client = api.KaloApiClient(session, email, password)
            print("=== full headless login (form + PKCE) ===")
            ids = await client.async_login_and_discover()
            print("login + discovery OK:", json.dumps(ids, ensure_ascii=False))
        else:
            if not os.path.exists(TOKENS_FILE):
                print(f"{TOKENS_FILE} missing — run scripts/kalo_login.py first")
                return 2
            store = json.load(open(TOKENS_FILE))
            client = api.KaloApiClient(session, None, None)
            client.account_id = (
                (store.get("claims") or {}).get("id_token") or {}
            ).get("sub") or (
                (store.get("overview") or {}).get("account") or {}
            ).get("accountId")
            client._access_token = (store.get("tokens") or {}).get("access_token")
            client._refresh_token = (store.get("refresh") or {}).get(
                "new_refresh_token"
            ) or (store.get("tokens") or {}).get("refresh_token")
            client._access_expires_at = 0.0  # force a refresh attempt first
            print("=== refresh with stored tokens ===")
            try:
                await client.ensure_access_token()
                print("token OK (refreshed)")
            except api.KaloAuthError as err:
                print(f"stored tokens rejected: {err}")
                print(
                    "-> refresh token likely expired (30 min idle window). "
                    "Re-run scripts/kalo_login.py, or use --login."
                )
                return 1
            # keep the store fresh so repeated runs work inside the window
            (store.setdefault("tokens", {}))["access_token"] = client._access_token
            if client._refresh_token:
                store["tokens"]["refresh_token"] = client._refresh_token
                store.setdefault("refresh", {})["new_refresh_token"] = (
                    client._refresh_token
                )
            tmp = TOKENS_FILE + ".tmp"
            json.dump(store, open(tmp, "w"), indent=1)
            os.chmod(tmp, 0o600)
            os.replace(tmp, TOKENS_FILE)
            ids = await client.async_discover_only()
            print("discovery OK:", json.dumps(ids, ensure_ascii=False))

        if args.no_fetch:
            print("\n--no-fetch: skipping data calls.")
            return 0

        print("\n=== consumptions-report ===")
        report = await client.async_fetch_report()
        history = parse.parse_report(report)
        for ctype, entries in history.items():
            latest = entries[-1] if entries else {}
            print(f"{ctype}: {len(entries)} months | latest: {latest}")

        print("\n=== consumption-details ===")
        details = await client.async_fetch_details()
        data = parse.build_sensor_data(report, details)
        for ctype in ("HEAT", "WARM_WATER"):
            cur = data["current"].get(ctype) or {}
            print(
                f"{ctype}: period={cur.get('period')} value={cur.get('value')} "
                f"estimated={cur.get('estimated')} reference={cur.get('reference')} "
                f"prev={cur.get('previous_value')} ({cur.get('previous_period')}) "
                f"Δprev={cur.get('percentage_from_previous')}% "
                f"Δref={cur.get('percentage_from_reference')}%"
            )
            assert cur.get("period"), f"no current period for {ctype}"
            assert cur.get("value") is not None, f"no value for {ctype}"

        # cross-check: details' latest month must exist in the report history
        for ctype in ("HEAT", "WARM_WATER"):
            cur = data["current"][ctype]
            periods = [e["period"] for e in data["history"][ctype]]
            if cur.get("period") and cur["period"] not in periods:
                print(f"WARNING: {ctype} current period {cur['period']} "
                      f"not in report history")

        print("\nOK — integration data layer verified against the live API.")
        return 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--login", action="store_true",
                   help="force full headless form login")
    p.add_argument("--email", help="e-mail for --login (else prompted)")
    p.add_argument("--password", help="insecure: prefer prompt/KALO_PASSWORD")
    p.add_argument("--no-fetch", action="store_true")
    args = p.parse_args()
    try:
        sys.exit(asyncio.run(run(args)))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()