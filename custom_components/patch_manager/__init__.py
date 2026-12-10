"""Patch Manager: keep local diffs applied to integrations installed from the Marketplace."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, llm
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .llm_api import PatchManagerAPI
from .manager import PatchManager, async_forget_ui_sets
from .services import async_register_services

PLATFORMS = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type PatchManagerConfigEntry = ConfigEntry[PatchManager]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PatchManagerConfigEntry) -> bool:
    manager = PatchManager(hass, entry)
    entry.runtime_data = manager
    await manager.async_setup()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await manager.async_start()
    entry.async_on_unload(
        llm.async_register_api(hass, PatchManagerAPI(hass=hass, id=DOMAIN, name="Patch Manager"))
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PatchManagerConfigEntry) -> bool:
    await entry.runtime_data.async_unload()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: PatchManagerConfigEntry) -> None:
    await async_forget_ui_sets(hass)
