"""One enum sensor per patch set."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PatchManagerConfigEntry
from .const import DOMAIN, SIGNAL_SETS_CHANGED, SIGNAL_STATUS_UPDATED, STATES
from .manager import PatchManager


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PatchManagerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    manager = entry.runtime_data
    entities: dict[str, PatchSetSensor] = {}

    @callback
    def sync_entities() -> None:
        added = [PatchSetSensor(manager, n) for n in manager.sets if n not in entities]
        for entity in added:
            entities[entity.set_name] = entity
        if added:
            async_add_entities(added)
        registry = er.async_get(hass)
        for name in [n for n in entities if n not in manager.sets]:
            entity = entities.pop(name)
            if entity_id := registry.async_get_entity_id("sensor", DOMAIN, entity.unique_id):
                registry.async_remove(entity_id)

    sync_entities()
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_SETS_CHANGED, sync_entities))


class PatchSetSensor(SensorEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATES
    _attr_should_poll = False
    _attr_translation_key = "patch_set"

    def __init__(self, manager: PatchManager, name: str) -> None:
        self._manager = manager
        self.set_name = name
        self._attr_unique_id = f"{manager.entry.entry_id}_{name}"
        self._attr_name = f"Patch {name}"

    @property
    def unique_id(self) -> str:
        assert self._attr_unique_id is not None
        return self._attr_unique_id

    @property
    def native_value(self) -> str | None:
        status = self._manager.status.get(self.set_name)
        return status.display_state if status else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        status = self._manager.status.get(self.set_name)
        patch_set = self._manager.sets.get(self.set_name)
        if status is None or patch_set is None:
            return {}
        config = patch_set.config
        failure = status.failure
        preflight = status.preflight
        return {
            "target": config.target if config else None,
            "target_version": status.target_version,
            "versions": str(config.versions) if config else None,
            "description": config.description if config else None,
            "auto_restart": config.auto_restart if config else None,
            "diffs": [diff.name for diff in patch_set.diffs],
            "message": status.message,
            "failing_diff": failure.diff if failure else None,
            "failing_file": failure.file if failure else None,
            "failing_hunk": failure.hunk if failure else None,
            "failing_hunk_header": failure.header if failure else None,
            "last_run": status.last_run.isoformat() if status.last_run else None,
            "last_action": status.last_action,
            "restart_required": status.restart_required,
            "update_entity": status.update_entity,
            "preflight_version": preflight.version if preflight else None,
            "preflight_result": preflight.result if preflight else None,
            "preflight_message": preflight.message if preflight else None,
        }

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, f"{SIGNAL_STATUS_UPDATED}_{self.set_name}", self.async_write_ha_state
            )
        )
