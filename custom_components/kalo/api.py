"""Async API client for the Kalo/Beyonnex resident portal.

Auth: Keycloak (realm "consumer", public client "web") authorization-code
flow with PKCE, replayed headlessly against the plain HTML login form —
the password grant is disabled for this client. After login, tokens are
kept in memory only (never persisted); the refresh token is used until it
expires, then a full form login with the stored credentials runs again.

This module intentionally has no Home Assistant imports so it can be
tested standalone (see scripts/kalo_test_integration.py).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import string
import time
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlparse

import aiohttp

from .const import (
    ACCESS_TOKEN_MARGIN_S,
    API_BASE,
    AUTHORIZE_URL,
    CLIENT_ID,
    REDIRECT_URI,
    SCOPE,
    TOKEN_URL,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class KaloAuthError(Exception):
    """Login/refresh failed — credentials or session problem."""


class KaloApiError(Exception):
    """Data API call failed (transport or non-200 response)."""


def _jwt_claims(token: str) -> dict[str, Any]:
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception:  # noqa: BLE001 - opaque token, not a JWT
        return {}


def _pkce() -> tuple[str, str]:
    verifier = "".join(
        secrets.choice(string.ascii_letters + string.digits + "-._~") for _ in range(64)
    )
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


class _LoginFormParser(HTMLParser):
    """Extracts Keycloak's kc-form-login action URL and its input fields."""

    def __init__(self) -> None:
        super().__init__()
        self._in_form = False
        self.action: str | None = None
        self.fields: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "form":
            if "kc-form-login" in (a.get("id") or ""):
                self._in_form = True
                self.action = a.get("action")
        elif tag == "input" and self._in_form and a.get("name"):
            self.fields[a["name"]] = a.get("value") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._in_form = False


def _page_snippet(html: str, limit: int = 300) -> str:
    import re

    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(text.split())[:limit]


def discover_ids(overview: dict[str, Any]) -> dict[str, Any] | None:
    """Pull the resource IDs for API calls out of the resident overview.

    The report URL uses residentialUnitNumber (not the unit UUID) — verified
    against the portal's own requests. First occupancy is used (v1).
    """
    occupancies = overview.get("occupancyData") or []
    if not occupancies:
        return None
    occ = occupancies[0]
    unit = occ.get("residentialUnit") or {}
    ids = {
        "billing_unit_number": unit.get("billingUnitNumber"),
        "residential_unit_number": unit.get("residentialUnitNumber"),
        "occupancy_uuid": occ.get("uuid"),
        "address": unit.get("address") or {},
        "occupancy_from": occ.get("from"),
    }
    if not all(
        ids[k] is not None
        for k in ("billing_unit_number", "residential_unit_number", "occupancy_uuid")
    ):
        return None
    return ids


class KaloApiClient:
    """Holds credentials + tokens and fetches consumption data."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str | None,
        password: str | None,
    ) -> None:
        self._session = session
        self._email = email
        self._password = password
        self._lock = asyncio.Lock()
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._access_expires_at: float = 0.0  # time.monotonic()
        self.account_id: str | None = None
        self.billing_unit_number: int | None = None
        self.residential_unit_number: int | None = None
        self.occupancy_uuid: str | None = None
        self.address: dict[str, Any] = {}

    # ------------------------------------------------------------ tokens

    async def ensure_access_token(self) -> str:
        """Return a valid access token, refreshing or re-logging in as needed."""
        async with self._lock:
            if (
                self._access_token
                and time.monotonic() < self._access_expires_at - ACCESS_TOKEN_MARGIN_S
            ):
                return self._access_token
            if self._refresh_token:
                try:
                    await self._refresh()
                    _LOGGER.debug("access token refreshed")
                    return self._access_token  # type: ignore[return-value]
                except KaloAuthError as err:
                    _LOGGER.info("refresh rejected (%s); running full login", err)
            await self._login()
            return self._access_token  # type: ignore[return-value]

    async def _login(self) -> None:
        if not self._email or not self._password:
            raise KaloAuthError("no credentials stored — cannot re-login")
        verifier, challenge = _pkce()
        state = secrets.token_urlsafe(16)
        params = {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPE,
            "state": state,
            "nonce": secrets.token_urlsafe(16),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        headers = {"User-Agent": USER_AGENT}
        async with self._session.get(
            AUTHORIZE_URL, params=params, headers=headers,
            timeout=REQUEST_TIMEOUT, allow_redirects=True,
        ) as resp:
            html = await resp.text()
            final_url = str(resp.url)

        query = parse_qs(urlparse(final_url).query)
        if "code" not in query:
            parser = _LoginFormParser()
            parser.feed(html)
            if not parser.action:
                raise KaloAuthError(
                    "no login form at authorize endpoint (CAPTCHA/2FA/required "
                    f"action?): {_page_snippet(html)}"
                )
            form_data = dict(parser.fields)
            form_data["username"] = self._email
            form_data["password"] = self._password
            async with self._session.post(
                parser.action, data=form_data, headers=headers,
                timeout=REQUEST_TIMEOUT, allow_redirects=True,
            ) as resp:
                final_url = str(resp.url)
                body = await resp.text()
            query = parse_qs(urlparse(final_url).query)

        if "error" in query:
            raise KaloAuthError(
                f"authorize error: {query['error']} {query.get('error_description', '')}"
            )
        if "code" not in query:
            raise KaloAuthError(
                f"no code after login (wrong credentials or required action?): "
                f"{_page_snippet(body)}"
            )
        if query.get("state", [None])[0] != state:
            raise KaloAuthError("state mismatch in redirect")

        self._store_tokens(
            await self._post_token(
                {
                    "grant_type": "authorization_code",
                    "code": query["code"][0],
                    "redirect_uri": REDIRECT_URI,
                    "client_id": CLIENT_ID,
                    "code_verifier": verifier,
                }
            )
        )
        _LOGGER.debug("login successful for %s", self._email)

    async def _refresh(self) -> None:
        try:
            tokens = await self._post_token(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": self._refresh_token,
                    "client_id": CLIENT_ID,
                }
            )
        except KaloApiError as err:
            raise KaloAuthError(str(err)) from err
        self._store_tokens(tokens)

    async def _post_token(self, data: dict[str, str]) -> dict[str, Any]:
        try:
            async with self._session.post(
                TOKEN_URL, data=data,
                headers={"User-Agent": USER_AGENT,
                         "Content-Type": "application/x-www-form-urlencoded"},
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                body = await resp.text()
                if resp.status != 200:
                    raise KaloApiError(f"token endpoint HTTP {resp.status}: {body[:200]}")
        except aiohttp.ClientError as err:
            raise KaloApiError(f"token endpoint unreachable: {err}") from err
        parsed = json.loads(body)
        if "access_token" not in parsed:
            raise KaloApiError(f"token response without access_token: {body[:200]}")
        return parsed

    def _store_tokens(self, tokens: dict[str, Any]) -> None:
        self._access_token = tokens["access_token"]
        if tokens.get("refresh_token"):
            self._refresh_token = tokens["refresh_token"]
        claims = _jwt_claims(self._access_token)
        exp = claims.get("exp")
        if exp:
            self._access_expires_at = time.monotonic() + max(
                0.0, exp - time.time()
            )
        else:  # opaque token — fall back to the documented lifetime
            self._access_expires_at = time.monotonic() + int(tokens.get("expires_in", 300))
        if not self.account_id and claims.get("sub"):
            self.account_id = claims["sub"]

    # --------------------------------------------------------------- data

    async def _api_get(self, path: str) -> Any:
        token = await self.ensure_access_token()
        url = API_BASE + path
        try:
            async with self._session.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                         "Authorization": f"Bearer {token}"},
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                if resp.status == 401:
                    raise KaloAuthError(f"API rejected fresh token (401) for {path}")
                if resp.status != 200:
                    body = await resp.text()
                    raise KaloApiError(f"HTTP {resp.status} for {path}: {body[:200]}")
                return await resp.json()
        except aiohttp.ClientError as err:
            raise KaloApiError(f"request to {path} failed: {err}") from err

    def _require_ids(self) -> None:
        if not all(
            [
                self.account_id,
                self.billing_unit_number is not None,
                self.residential_unit_number is not None,
                self.occupancy_uuid,
            ]
        ):
            raise KaloApiError("client not initialized: login + discovery missing")

    async def async_login_and_discover(self) -> dict[str, Any]:
        """Full login, then resolve resource IDs from the resident overview."""
        await self._login()
        overview = await self._api_get(f"/v2/residents/{self.account_id}")
        ids = discover_ids(overview)
        if not ids:
            raise KaloApiError("resident overview contains no occupancy data")
        self.billing_unit_number = ids["billing_unit_number"]
        self.residential_unit_number = ids["residential_unit_number"]
        self.occupancy_uuid = ids["occupancy_uuid"]
        self.address = ids.get("address") or {}
        return ids

    async def async_discover_only(self) -> dict[str, Any]:
        """Re-resolve IDs (e.g. after moving occupancy) with the current login."""
        overview = await self._api_get(f"/v2/residents/{self.account_id}")
        ids = discover_ids(overview)
        if not ids:
            raise KaloApiError("resident overview contains no occupancy data")
        self.billing_unit_number = ids["billing_unit_number"]
        self.residential_unit_number = ids["residential_unit_number"]
        self.occupancy_uuid = ids["occupancy_uuid"]
        self.address = ids.get("address") or {}
        return ids

    async def async_fetch_report(self) -> dict[str, Any]:
        """24 months of HEAT/WARM_WATER values (rolling window)."""
        self._require_ids()
        return await self._api_get(
            f"/v2/residents/{self.account_id}"
            f"/billing-units/{self.billing_unit_number}"
            f"/residential-units/{self.residential_unit_number}"
            f"/occupancies/{self.occupancy_uuid}"
            f"/consumptions-report"
        )

    async def async_fetch_details(self) -> dict[str, Any]:
        """Latest closed month + previous-year/reference comparison."""
        self._require_ids()
        return await self._api_get(
            f"/v2/residents/{self.account_id}"
            f"/billing-units/{self.billing_unit_number}"
            f"/occupancies/{self.occupancy_uuid}"
            f"/consumption-details"
        )