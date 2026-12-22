"""Config flow for the Kalo integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import KaloApiClient, KaloApiError, KaloAuthError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

USER_SCHEMA = vol.Schema(
    {
        vol.Required("email"): str,
        vol.Required("password"): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)


async def _validate_credentials(hass, email: str, password: str):
    """Full login + ID discovery + one data fetch. Returns (client, ids) or raises."""
    client = KaloApiClient(async_get_clientsession(hass), email, password)
    ids = await client.async_login_and_discover()
    await client.async_fetch_report()  # verify the whole data path
    return client, ids


class KaloConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the user setup and reauthentication."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input["email"].strip()
            password = user_input["password"]
            await self.async_set_unique_id(email.lower())
            self._abort_if_unique_id_configured()
            try:
                _client, ids = await _validate_credentials(self.hass, email, password)
            except KaloAuthError as err:
                _LOGGER.warning("Kalo login failed: %s", err)
                errors["base"] = "invalid_auth"
            except KaloApiError as err:
                _LOGGER.warning("Kalo connection failed: %s", err)
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error during Kalo setup")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(
                    title=f"Kalo ({email})",
                    data={
                        "email": email,
                        "password": password,
                        "account_id": _client.account_id,
                        "billing_unit_number": ids["billing_unit_number"],
                        "residential_unit_number": ids["residential_unit_number"],
                        "occupancy_uuid": ids["occupancy_uuid"],
                        "address": ids.get("address") or {},
                    },
                )
        return self.async_show_form(
            step_id="user", data_schema=USER_SCHEMA, errors=errors
        )

    # ------------------------------------------------------------ reauth

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Handle reauthentication triggered by ConfigEntryAuthFailed."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            email = user_input["email"].strip()
            password = user_input["password"]
            try:
                client, ids = await _validate_credentials(self.hass, email, password)
            except KaloAuthError as err:
                _LOGGER.warning("Kalo reauth failed: %s", err)
                errors["base"] = "invalid_auth"
            except KaloApiError as err:
                _LOGGER.warning("Kalo reauth connection failed: %s", err)
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error during Kalo reauth")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data={
                        **entry.data,
                        "email": email,
                        "password": password,
                        "account_id": client.account_id,
                        "billing_unit_number": ids["billing_unit_number"],
                        "residential_unit_number": ids["residential_unit_number"],
                        "occupancy_uuid": ids["occupancy_uuid"],
                        "address": ids.get("address") or {},
                    },
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=USER_SCHEMA,
            errors=errors,
            description_placeholders={"email": entry.data.get("email", "")},
        )