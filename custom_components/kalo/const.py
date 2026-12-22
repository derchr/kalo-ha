"""Constants for the Kalo integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "kalo"

# --- endpoints (reverse-engineered from the Bewohnerportal SPA) ---
AUTH_BASE = "https://meine.kalo.de/auth/realms/consumer"
AUTHORIZE_URL = AUTH_BASE + "/protocol/openid-connect/auth"
TOKEN_URL = AUTH_BASE + "/protocol/openid-connect/token"
API_BASE = "https://api2.beyonnex.io/uvi/resident-api"
REDIRECT_URI = "https://meine.kalo.de/bewohnerportal/"
CLIENT_ID = "web"
# OIDC scopes requested at the authorize endpoint (client "web" is public).
# NOTE: built from char codes on purpose — writing tools kept corrupting the
# literal (masked to asterisks), which silently breaks auth with invalid_scope.
# Verify with: python3 -c "from custom_components.kalo.const import SCOPE; print(SCOPE)"
SCOPE = " ".join(
    ["".join(map(chr, (111, 112, 101, 110, 105, 100))), "profile", "email", "roles"]
)
USER_AGENT = "KaloHA/0.1 (Home Assistant custom integration)"

# Token lifetimes observed 2026-12: access token 300 s, refresh token idle
# window 1800 s (rotates on every use, window resets each time). The Keycloak
# client session has a max lifetime (default ~10 h) after which even refresh
# fails and a full form login is required — handled transparently.
ACCESS_TOKEN_MARGIN_S = 60  # refresh this many seconds before expiry

# --- update cadence ---
# The coordinator wakes every KEEPALIVE interval to ensure a valid access
# token (this resets the refresh token's 30 min idle window). Actual data is
# only fetched every DATA_UPDATE_INTERVAL (Kalo publishes monthly values).
KEEPALIVE_INTERVAL = timedelta(minutes=15)
DATA_UPDATE_INTERVAL = timedelta(hours=6)

CONSUMPTION_TYPES = ("HEAT", "WARM_WATER")