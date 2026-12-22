#!/usr/bin/env python3
"""Probe: refresh with the stored (rotated) refresh token, then inspect
consumption-details (current month?) — updates .kalo_tokens.json in place.

Run: python3 scripts/kalo_probe.py
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TOKENS_FILE = os.path.join(HERE, "..", ".kalo_tokens.json")
TOKEN_URL = "https://meine.kalo.de/auth/realms/consumer/protocol/openid-connect/token"
API_BASE = "https://api2.beyonnex.io/uvi/resident-api"
UA = "Mozilla/5.0 (X11; Linux x86_64) KaloHA-probe"


def post_token(data):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, headers={
        "User-Agent": UA,
        "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def api_get(url, token):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/json",
        "Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def jwt_claims(tok):
    p = tok.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))


def main():
    store = json.load(open(TOKENS_FILE))
    rt = (store.get("refresh") or {}).get("new_refresh_token") \
        or (store.get("tokens") or {}).get("refresh_token")
    if not rt:
        sys.exit("no refresh token stored")

    print("=== refresh with stored (rotated) refresh token ===")
    try:
        r = post_token({"grant_type": "refresh_token",
                        "refresh_token": rt, "client_id": "web"})
    except urllib.error.HTTPError as e:
        sys.exit(f"refresh FAILED: HTTP {e.code}: {e.read().decode()[:300]}")
    if "access_token" not in r:
        sys.exit(f"refresh FAILED: {json.dumps(r)[:300]}")

    at_claims = jwt_claims(r["access_token"])
    print(f"  ok: yes | expires_in: {r.get('expires_in')} | "
          f"refresh_expires_in: {r.get('refresh_expires_in')}")
    print(f"  rotated again: {r.get('refresh_token') != rt}")
    print(f"  realm_access: {json.dumps(at_claims.get('realm_access', {}))}")
    print(f"  sid: {at_claims.get('sid')}  auth_time: "
          f"{time.strftime('%H:%M:%S', time.gmtime(at_claims.get('auth_time', 0)))} UTC")

    # keep the store valid: newest tokens on top
    store["tokens"]["access_token"] = r["access_token"]
    store["tokens"]["refresh_token"] = r.get("refresh_token", rt)
    store["refresh"]["new_refresh_token"] = r.get("refresh_token", rt)
    store["refresh"]["last_probe"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    store["refresh"]["refresh_expires_in"] = r.get("refresh_expires_in")

    acc = at_claims["sub"]
    # find ids from the stored overview
    ov = store.get("overview") or {}
    occ = (ov.get("occupancyData") or [{}])[0]
    ru = occ.get("residentialUnit", {})
    bu, occ_id = ru.get("billingUnitNumber"), occ.get("uuid")
    at = r["access_token"]

    print(f"\n=== GET consumption-details (acc={acc}, bu={bu}, occ={occ_id}) ===")
    url = (f"{API_BASE}/v2/residents/{acc}/billing-units/{bu}"
           f"/occupancies/{occ_id}/consumption-details")
    st, body = api_get(url, at)
    print(f"  HTTP {st}")
    if st == 200:
        data = json.loads(body)
        print(json.dumps(data, indent=1)[:1500])
        store["consumption_details_sample"] = data
    else:
        print(" ", body[:300])

    tmp = TOKENS_FILE + ".tmp"
    json.dump(store, open(tmp, "w"), indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, TOKENS_FILE)
    print(f"\n{os.path.basename(TOKENS_FILE)} updated with newest tokens.")


if __name__ == "__main__":
    main()