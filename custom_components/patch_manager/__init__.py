"""Patch Manager: keep local diffs applied to HACS-installed integrations."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
import voluptuous as vol

from .const import (
    ATTR_NAME,
    DOMAIN,
    SERVICE_APPLY,
    SERVICE_CHECK,
    SERVICE_RELOAD,
    SERVICE_REVERT,
)
from .manager import PatchManager

PLATFORMS = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_SCHEMA = vol.Schema({vol.Optional(ATTR_NAME): vol.All(cv.ensure_list, [cv.string])})

type PatchManagerConfigEntry = ConfigEntry[PatchManager]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    _register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PatchManagerConfigEntry) -> bool:
    manager = PatchManager(hass, entry)
    entry.runtime_data = manager
    await manager.async_setup()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await manager.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PatchManagerConfigEntry) -> bool:
    await entry.runtime_data.async_unload()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


@callback
def _register_services(hass: HomeAssistant) -> None:
    def manager_and_names(call: ServiceCall) -> tuple[PatchManager, list[str] | None]:
        entries: list[PatchManagerConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")
        manager = entries[0].runtime_data
        names: list[str] | None = call.data.get(ATTR_NAME)
        if names is not None and (unknown := sorted(set(names) - set(manager.sets))):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_patch_set",
                translation_placeholders={"names": ", ".join(unknown)},
            )
        return manager, names

    def response(statuses: dict) -> ServiceResponse:
        return {"sets": {name: status.as_dict() for name, status in statuses.items()}}

    async def check(call: ServiceCall) -> ServiceResponse:
        manager, names = manager_and_names(call)
        return response(await manager.async_run(names, write=False, trigger="service"))

    async def apply(call: ServiceCall) -> ServiceResponse:
        manager, names = manager_and_names(call)
        return response(await manager.async_run(names, write=True, trigger="service"))

    async def revert(call: ServiceCall) -> ServiceResponse:
        manager, names = manager_and_names(call)
        return response(await manager.async_revert(names))

    async def reload(call: ServiceCall) -> None:
        manager, _ = manager_and_names(call)
        await manager.async_reload()

    for name, handler in ((SERVICE_CHECK, check), (SERVICE_APPLY, apply), (SERVICE_REVERT, revert)):
        hass.services.async_register(
            DOMAIN,
            name,
            handler,
            schema=SERVICE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    hass.services.async_register(DOMAIN, SERVICE_RELOAD, reload, schema=vol.Schema({}))
