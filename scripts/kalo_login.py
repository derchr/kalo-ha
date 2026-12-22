#!/usr/bin/env python3
"""Kalo/Beyonnex auth + API test CLI (standalone, stdlib only).

Performs the Keycloak authorization-code + PKCE flow headlessly via the
plain HTML login form (no password grant available for client "web"),
exchanges the code for tokens, probes the refresh_token grant, calls the
Beyonnex resident API, and writes tokens + samples to disk.

This script is the blueprint for the Home Assistant integration's auth
layer: the same flow will run inside the config entry (credentials
stored there), with the refresh token preferred until it expires.

Usage:
  python3 scripts/kalo_login.py --email you@example.com [--report-url URL]
  Password: prompted (getpass) or env KALO_PASSWORD or --password (shell
  history warning!).

Outputs:
  .kalo_tokens.json        tokens + decoded claims + probe results (chmod 600)
  consumptions_fetched.json  raw consumptions-report response (if fetched)
"""

import argparse
import base64
import getpass
import hashlib
import json
import os
import re
import secrets
import socket
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

AUTH_BASE = "https://meine.kalo.de/auth/realms/consumer"
AUTHORIZE_URL = AUTH_BASE + "/protocol/openid-connect/auth"
TOKEN_URL = AUTH_BASE + "/protocol/openid-connect/token"
API_BASE = "https://api2.beyonnex.io/uvi/resident-api"
REDIRECT_URI = "https://meine.kalo.de/bewohnerportal/"
CLIENT_ID = "web"
SCOPE = "open" "id profile email roles"  # adjacent literals concat to the OIDC scope
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
TIMEOUT = 30


# ---------------------------------------------------------------- helpers

def b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jwt_payload(token: str) -> dict:
    try:
        return json.loads(b64url_decode(token.split(".")[1]))
    except Exception as e:  # not a JWT (opaque token)
        return {"_decode_error": str(e)}


def make_pkce():
    verifier = "".join(secrets.choice(string.ascii_letters + string.digits + "-._~")
                       for _ in range(64))
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def make_opener() -> urllib.request.OpenerDirector:
    import http.cookiejar
    cj = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))


def http_get(url: str, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    return OPENER.open(req, timeout=TIMEOUT)


def http_post(url: str, data: dict, headers=None):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(
        url, data=body,
        headers={"User-Agent": UA,
                 "Content-Type": "application/x-www-form-urlencoded",
                 **(headers or {})})
    return OPENER.open(req, timeout=TIMEOUT)


def step(n, total, text):
    print(f"\n=== [{n}/{total}] {text} ===", flush=True)


def fail(msg):
    print(f"\nFATAL: {msg}", file=sys.stderr)
    sys.exit(1)


OPENER = make_opener()


# ---------------------------------------------------------- login form flow

class LoginFormParser(HTMLParser):
    """Extracts the Keycloak kc-form-login action URL and its inputs."""

    def __init__(self):
        super().__init__()
        self.in_login_form = False
        self.action = None
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            if "kc-form-login" in (a.get("id") or ""):
                self.in_login_form = True
                self.action = a.get("action")
        elif tag == "input" and self.in_login_form and a.get("name"):
            # last value wins; hidden inputs without value attr -> ""
            self.fields[a["name"]] = a.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_login_form = False


def get_login_form(challenge, state, nonce):
    params = urllib.parse.urlencode({
        "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI,
        "response_type": "code", "scope": SCOPE,
        "state": state, "nonce": nonce,
        "code_challenge": challenge, "code_challenge_method": "S256",
    })
    resp = http_get(AUTHORIZE_URL + "?" + params)
    html = resp.read().decode("utf-8", "replace")
    final_url = resp.geturl()

    if "code=" in urllib.parse.urlparse(final_url).query:
        # Already authenticated (existing SSO session in cookie jar?)
        return None, html, final_url

    parser = LoginFormParser()
    parser.feed(html)
    if not parser.action:
        # No login form: maybe an error page or a required action
        title = re.search(r"<title[^>]*>(.*?)</title>", html, re.S)
        snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))[:400]
        fail("No login form found.\n  URL: %s\n  title: %s\n  text: %s"
             % (final_url, title.group(1).strip() if title else "?", snippet))
    return parser, html, final_url


def page_text_snippet(html, limit=500):
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def submit_credentials(action, fields, email, password):
    data = dict(fields)
    data["username"] = email
    data["password"] = password
    resp = http_post(action, data)
    return resp.geturl(), resp.read().decode("utf-8", "replace")


def extract_code(final_url, state):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(final_url).query)
    if "error" in q:
        fail(f"Authorization error: {q.get('error')} {q.get('error_description')}")
    if "code" not in q:
        fail("No code in redirect URL")
    if q.get("state", [None])[0] != state:
        fail(f"State mismatch: got {q.get('state')}, expected {state}")
    return q["code"][0]


# ------------------------------------------------------------- token flows

def exchange_code(code, verifier):
    return json.loads(http_post(TOKEN_URL, {
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": REDIRECT_URI, "client_id": CLIENT_ID,
        "code_verifier": verifier,
    }).read())


def refresh_tokens(refresh_token):
    return json.loads(http_post(TOKEN_URL, {
        "grant_type": "refresh_token", "refresh_token": refresh_token,
        "client_id": CLIENT_ID,
    }).read())


def api_get(url, access_token):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/json",
        "Authorization": "Bearer " + access_token})
    try:
        resp = OPENER.open(req, timeout=TIMEOUT)
        return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


# ------------------------------------------------------------- report url

def discover_report_url(overview):
    """Try to build the consumptions-report URL from the resident overview."""
    try:
        occ = (overview.get("occupancyData") or [None])[0]
        ru = occ["residentialUnit"]
        bu = ru.get("billingUnitNumber")
        ru_id = (ru.get("residentialUnitNumber") or ru.get("residentialUnitId")
                 or ru.get("id") or ru.get("uuid"))
        occ_id = occ.get("uuid") or occ.get("occupancyId")
        account = ((overview.get("account") or {}).get("accountId")
                   or overview.get("accountId"))
        if not all([account, bu, ru_id, occ_id]):
            return None
        return (f"{API_BASE}/v2/residents/{account}/billing-units/{bu}"
                f"/residential-units/{ru_id}/occupancies/{occ_id}"
                f"/consumptions-report")
    except (KeyError, TypeError, IndexError):
        return None


# ------------------------------------------------------------------- main

def main():
    global OPENER
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--email", help="Kalo account e-mail (prompted if omitted)")
    ap.add_argument("--password", help="password (insecure: lands in shell history;"
                                       " prefer prompt or KALO_PASSWORD)")
    ap.add_argument("--report-url", help="consumptions-report URL to test "
                                         "(auto-discovered from resident overview if omitted)")
    ap.add_argument("--out", default=".kalo_tokens.json")
    ap.add_argument("--report-out", default="consumptions_fetched.json")
    ap.add_argument("--fetch-only", action="store_true",
                    help="only fetch+parse the login form, do not submit anything")
    args = ap.parse_args()

    if args.password:
        print("WARN: --password leaks into shell history; consider the "
              "interactive prompt or KALO_PASSWORD env var.", file=sys.stderr)

    results = {"started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}

    # -- 1. PKCE + login form ------------------------------------------------
    step(1, 6, "PKCE + login form")
    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(16)
    nonce = secrets.token_urlsafe(16)
    parser, _html, final_url = get_login_form(challenge, state, nonce)
    if parser is None:
        # already logged in via SSO session
        code = extract_code(final_url, state)
        print("Existing SSO session — code captured without login form.")
        results["login_form"] = "skipped (existing session)"
    else:
        print(f"Login form action: {parser.action[:100]}...")
        print(f"Form fields: {sorted(parser.fields)}")
        results["login_form"] = {"action_prefix": parser.action[:80],
                                 "fields": sorted(parser.fields)}
        if args.fetch_only:
            print("\n--fetch-only: stopping before credential submission.")
            return
        email = args.email or input("E-Mail: ").strip()
        password = (args.password or os.environ.get("KALO_PASSWORD")
                    or getpass.getpass("Passwort: "))
        if not email or not password:
            fail("email/password required")

        # -- 2. submit credentials ------------------------------------------
        step(2, 6, "Submit credentials")
        final_url, body = submit_credentials(parser.action, parser.fields,
                                             email, password)
        if "code=" not in urllib.parse.urlparse(final_url).query:
            # login form re-rendered => wrong credentials, or required action
            print("Page after POST:", page_text_snippet(body))
            if "kc-form-login" in body:
                err = re.search(r"(?:alert|error)[^>]*>([^<]{5,200})", body)
                fail("Login rejected (credentials wrong or required action). "
                     f"Hint: {err.group(1).strip() if err else 'see page text above'}")
            fail("Unexpected page after login POST — see text above.")
        code = extract_code(final_url, state)
        print("Got authorization code.")
        results["code captured"] = True

    # -- 3. token exchange ----------------------------------------------------
    step(3, 6, "Exchange code for tokens (PKCE)")
    tokens = exchange_code(code, verifier)
    if "access_token" not in tokens:
        fail(f"Token exchange failed: {json.dumps(tokens)[:300]}")
    id_claims = jwt_payload(tokens.get("id_token", ""))
    at_claims = jwt_payload(tokens["access_token"])
    print(f"id_token sub:   {id_claims.get('sub')}")
    print(f"access_token:   azp={at_claims.get('azp')} scope={at_claims.get('scope')}")
    print(f"  lifetime:     {at_claims.get('exp', 0) - at_claims.get('iat', 0)} s "
          f"(exp {time.strftime('%H:%M:%S', time.gmtime(at_claims.get('exp', 0)))} UTC)")
    print(f"  issued:       {time.strftime('%H:%M:%S', time.gmtime(at_claims.get('iat', 0)))} UTC")
    print(f"refresh_token:  {'yes' if tokens.get('refresh_token') else 'NO'}"
          f" (opaque, length {len(tokens.get('refresh_token', ''))})")
    results["tokens"] = tokens
    results["claims"] = {"id_token": id_claims, "access_token": at_claims}
    results["access_token_lifetime_s"] = at_claims.get("exp", 0) - at_claims.get("iat", 0)

    # -- 4. refresh grant probe ------------------------------------------------
    step(4, 6, "Refresh grant probe")
    rt = tokens.get("refresh_token")
    if not rt:
        print("No refresh token issued — integration would need re-login every "
              f"{results['access_token_lifetime_s']} s!")
        results["refresh"] = "no refresh token issued"
    else:
        try:
            r2 = refresh_tokens(rt)
            if "access_token" in r2:
                at2_claims = jwt_payload(r2["access_token"])
                print(f"Refresh OK. New access token lifetime: "
                      f"{at2_claims.get('exp', 0) - at2_claims.get('iat', 0)} s")
                print(f"Refresh token rotated: "
                      f"{'yes' if r2.get('refresh_token') and r2['refresh_token'] != rt else 'no'}")
                results["refresh"] = {"ok": True,
                                      "rotated": bool(r2.get("refresh_token")) and r2["refresh_token"] != rt,
                                      "new_access_token": r2["access_token"],
                                      "new_refresh_token": r2.get("refresh_token")}
                # verify refreshed token actually works against the API
                st, body = api_get(f"{API_BASE}/v2/residents/{id_claims.get('sub')}",
                                   r2["access_token"])
                print(f"API test with refreshed token: HTTP {st}")
                results["refresh"]["api_test_with_refreshed_token"] = st
            else:
                print(f"Refresh FAILED: {json.dumps(r2)[:200]}")
                results["refresh"] = {"ok": False, "response": r2}
        except urllib.error.HTTPError as e:
            print(f"Refresh FAILED: HTTP {e.code}: {e.read().decode()[:200]}")
            results["refresh"] = {"ok": False, "http": e.code}

    access_token = tokens["access_token"]
    account_id = id_claims.get("sub")

    # -- 5. API: resident overview ----------------------------------------------
    step(5, 6, f"API: GET /v2/residents/{account_id}")
    st, body = api_get(f"{API_BASE}/v2/residents/{account_id}", access_token)
    print(f"HTTP {st}")
    overview = None
    if st == 200:
        overview = json.loads(body)
        occ_list = overview.get("occupancyData") or []
        print(f"occupancyData entries: {len(occ_list)}")
        for o in occ_list:
            ru = o.get("residentialUnit", {})
            print(f"  occupancy={o.get('uuid')} billingUnit={ru.get('billingUnitNumber')} "
                  f"residentialUnit={ru.get('residentialUnitId') or ru.get('id') or ru.get('uuid')}")
        results["overview"] = overview
    else:
        print(body[:300])
        results["overview_error"] = {"http": st, "body": body[:300]}

    # -- 6. API: consumptions-report ------------------------------------------------
    step(6, 6, "API: consumptions-report")
    report_url = args.report_url or (discover_report_url(overview) if overview else None)
    if not report_url:
        print("No report URL (pass --report-url).")
    else:
        print(f"GET {report_url}")
        st, body = api_get(report_url, access_token)
        print(f"HTTP {st}")
        if st == 200:
            data = json.loads(body)
            months = sorted((data.get("consumptions") or {}).keys())
            print(f"months: {months[0] if months else '-'} .. {months[-1] if months else '-'} "
                  f"({len(months)})")
            with open(args.report_out, "w") as f:
                json.dump(data, f, indent=1)
            print(f"raw response saved to {args.report_out}")
            results["report"] = {"url": report_url, "http": st,
                                 "months": months, "sample_file": args.report_out}
            # quick structural diff against the checked-in sample
            sample_path = os.path.join(os.path.dirname(__file__), "..", "consumptions.json")
            if os.path.exists(sample_path):
                with open(sample_path) as f:
                    sample = json.load(f)
                sm = sorted((sample.get("consumptions") or {}).keys())
                print(f"sample months: {sm[0] if sm else '-'} .. {sm[-1] if sm else '-'} ({len(sm)})")
                only_new = [m for m in months if m not in sm]
                print(f"months only in fetch: {only_new}")
                print(f"structure matches sample: "
                      f"{set(months) >= set(sm) and all('consumptionType' in e for ms in data['consumptions'].values() for e in ms)}")
        else:
            print(body[:300])
            results["report"] = {"url": report_url, "http": st}

    # -- write out --------------------------------------------------------------
    results["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with open(args.out, "w") as f:
        json.dump(results, f, indent=1)
    os.chmod(args.out, 0o600)
    print(f"\nAll results written to {args.out} (chmod 600)")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except urllib.error.URLError as e:
        fail(f"Network error: {e}")