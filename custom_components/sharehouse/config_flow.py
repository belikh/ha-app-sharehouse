"""Config flow for the ShareHouse Home Assistant companion integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.hassio import HassioServiceInfo

from .api import (
    ShareHouseApiClient,
    ShareHouseApiError,
    ShareHouseAuthError,
    ShareHouseConnectionError,
    ShareHouseVaultLockedError,
    parse_host_port,
)
from .const import (
    CONF_HOST,
    CONF_PORT,
    CONF_TOKEN,
    DEFAULT_APP_SLUG,
    DEFAULT_HOST,
    DEFAULT_PORT,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class ShareHouseConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle manual setup, Supervisor discovery, and reauthentication for ShareHouse."""

    VERSION = 1

    def __init__(self) -> None:
        self._hassio_discovery: dict[str, Any] | None = None
        self._reauth_entry: ConfigEntry | None = None

    async def _async_validate_bootstrap(
        self,
        *,
        host: str,
        port: int,
        token: str,
    ) -> dict[str, Any]:
        """Validate host, port, and Bearer token live against /api/v1/integration/bootstrap."""
        session = async_get_clientsession(self.hass)
        client = ShareHouseApiClient(session=session, host=host, port=port, token=token)
        bootstrap = await client.async_get_bootstrap()
        if bootstrap.get("app_slug") != DEFAULT_APP_SLUG:
            raise ShareHouseApiError(
                "Endpoint did not return a valid ShareHouse bootstrap payload",
                error_code="invalid_response",
            )
        return bootstrap

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle manual configuration of ShareHouse :8097 host, port, and Bearer token."""
        errors: dict[str, str] = {}

        if user_input is not None:
            _scheme, host, port = parse_host_port(
                str(user_input.get(CONF_HOST, "")),
                int(user_input.get(CONF_PORT, DEFAULT_PORT)),
            )
            token = str(user_input.get(CONF_TOKEN, "")).strip()

            if not host:
                errors["base"] = "cannot_connect"
            elif not token:
                errors["base"] = "invalid_auth"
            else:
                try:
                    bootstrap = await self._async_validate_bootstrap(
                        host=host, port=port, token=token
                    )
                except ShareHouseAuthError:
                    errors["base"] = "invalid_auth"
                except ShareHouseVaultLockedError:
                    errors["base"] = "vault_locked"
                except ShareHouseConnectionError:
                    errors["base"] = "cannot_connect"
                except ShareHouseApiError as err:
                    errors["base"] = (
                        "invalid_response" if err.error_code == "invalid_response" else "unknown"
                    )
                except Exception:
                    _LOGGER.exception("Unexpected error during ShareHouse bootstrap validation")
                    errors["base"] = "unknown"
                else:
                    unique_id = str(bootstrap.get("repo_slug_id") or f"{host}:{port}")
                    await self.async_set_unique_id(unique_id)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=f"ShareHouse ({host})",
                        data={
                            CONF_HOST: host,
                            CONF_PORT: port,
                            CONF_TOKEN: token,
                        },
                    )

        default_host = user_input.get(CONF_HOST, DEFAULT_HOST) if user_input else DEFAULT_HOST
        default_port = user_input.get(CONF_PORT, DEFAULT_PORT) if user_input else DEFAULT_PORT
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=default_host): str,
                vol.Required(CONF_PORT, default=default_port): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=65535)
                ),
                vol.Required(CONF_TOKEN): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_hassio(
        self,
        discovery_info: HassioServiceInfo,
    ) -> ConfigFlowResult:
        """Handle Supervisor discovery announced by the ShareHouse app."""
        config = dict(discovery_info.config) if isinstance(discovery_info.config, dict) else {}
        raw_port = config.get("port")
        port_arg = int(raw_port) if raw_port is not None else None
        _scheme, host, port = parse_host_port(
            config.get("host"),
            port_arg,
            base_url=config.get("base_url"),
        )
        host = host or DEFAULT_HOST
        token = str(config.get("bearer_token") or config.get("token") or "").strip()

        if not token:
            return self.async_abort(reason="missing_token")

        addon_name = str(getattr(discovery_info, "name", None) or "ShareHouse")
        unique_id = str(
            getattr(discovery_info, "slug", None) or config.get("repo_slug_id") or f"{host}:{port}"
        )
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured(
            updates={
                CONF_HOST: host,
                CONF_PORT: port,
                CONF_TOKEN: token,
            }
        )

        self._hassio_discovery = {
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_TOKEN: token,
            "addon": addon_name,
        }
        self.context["title_placeholders"] = {"name": addon_name}
        return await self.async_step_hassio_confirm()

    async def async_step_hassio_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Confirm Supervisor-discovered ShareHouse instance with live bootstrap check."""
        if self._hassio_discovery is None:
            return self.async_abort(reason="missing_token")
        host = str(self._hassio_discovery[CONF_HOST])
        port = int(self._hassio_discovery[CONF_PORT])
        token = str(self._hassio_discovery[CONF_TOKEN])
        addon_name = str(self._hassio_discovery["addon"])
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                bootstrap = await self._async_validate_bootstrap(host=host, port=port, token=token)
            except ShareHouseAuthError:
                errors["base"] = "invalid_auth"
            except ShareHouseVaultLockedError:
                errors["base"] = "vault_locked"
            except ShareHouseConnectionError:
                errors["base"] = "cannot_connect"
            except ShareHouseApiError as err:
                errors["base"] = (
                    "invalid_response" if err.error_code == "invalid_response" else "unknown"
                )
            except Exception:
                _LOGGER.exception("Unexpected error confirming discovered ShareHouse app")
                errors["base"] = "unknown"
            else:
                repo_slug_id = bootstrap.get("repo_slug_id")
                if repo_slug_id:
                    await self.async_set_unique_id(str(repo_slug_id))
                    self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=addon_name,
                    data={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_TOKEN: token,
                    },
                )

        return self.async_show_form(
            step_id="hassio_confirm",
            description_placeholders={
                "addon": addon_name,
                "host": host,
                "port": str(port),
            },
            errors=errors,
        )

    async def async_step_reauth(
        self,
        entry_data: dict[str, Any],
    ) -> ConfigFlowResult:
        """Handle reauthentication when the :8097 Bearer token is rotated or rejected."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Validate a replacement Bearer token against /api/v1/integration/bootstrap."""
        if self._reauth_entry is None:
            return self.async_abort(reason="unknown")
        host = str(self._reauth_entry.data[CONF_HOST])
        port = int(self._reauth_entry.data[CONF_PORT])
        errors: dict[str, str] = {}

        if user_input is not None:
            token = str(user_input.get(CONF_TOKEN, "")).strip()
            if not token:
                errors["base"] = "invalid_auth"
            else:
                try:
                    await self._async_validate_bootstrap(host=host, port=port, token=token)
                except ShareHouseAuthError:
                    errors["base"] = "invalid_auth"
                except ShareHouseVaultLockedError:
                    errors["base"] = "vault_locked"
                except ShareHouseConnectionError:
                    errors["base"] = "cannot_connect"
                except ShareHouseApiError:
                    errors["base"] = "unknown"
                else:
                    return self.async_update_reload_and_abort(
                        self._reauth_entry,
                        data_updates={CONF_TOKEN: token},
                    )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}),
            description_placeholders={"host": host, "port": str(port)},
            errors=errors,
        )
