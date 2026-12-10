"""Patch Manager: keep local diffs applied to integrations installed from the Marketplace."""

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
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType
import probatio

from .const import (
    ATTR_NAME,
    DOMAIN,
    SERVICE_APPLY,
    SERVICE_CHECK,
    SERVICE_RELOAD,
    SERVICE_REVERT,
)
from .manager import PatchManager, async_forget_ui_sets

PLATFORMS = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_SCHEMA = probatio.Schema(
    {probatio.Optional(ATTR_NAME): probatio.All(cv.ensure_list, [cv.string])}
)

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


async def async_remove_entry(hass: HomeAssistant, entry: PatchManagerConfigEntry) -> None:
    await async_forget_ui_sets(hass)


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

    async def check(call: ServiceCall) -> ServiceResponse:
        manager, names = manager_and_names(call)
        async with manager.edit_lock:
            return {"sets": await manager.async_check(names)}

    async def apply(call: ServiceCall) -> ServiceResponse:
        manager, names = manager_and_names(call)
        async with manager.edit_lock:
            return {"sets": await manager.async_apply(names)}

    async def revert(call: ServiceCall) -> ServiceResponse:
        manager, names = manager_and_names(call)
        async with manager.edit_lock:
            return {"sets": await manager.async_revert(names)}

    async def reload(call: ServiceCall) -> None:
        manager, _ = manager_and_names(call)
        async with manager.edit_lock:
            await manager.async_reload()

    # Admin only: these rewrite integration code and can restart Home Assistant.
    for name, handler in ((SERVICE_CHECK, check), (SERVICE_APPLY, apply), (SERVICE_REVERT, revert)):
        async_register_admin_service(
            hass,
            DOMAIN,
            name,
            handler,
            schema=SERVICE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    async_register_admin_service(hass, DOMAIN, SERVICE_RELOAD, reload, schema=probatio.Schema({}))
