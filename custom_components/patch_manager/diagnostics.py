"""Diagnostics: patch set metadata and status. Diff contents are never included."""

from homeassistant.core import HomeAssistant
from homeassistant.util.json import JsonObjectType, JsonValueType

from . import PatchManagerConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PatchManagerConfigEntry
) -> JsonObjectType:
    manager = entry.runtime_data
    sets: list[JsonValueType] = []
    for name, patch_set in manager.sets.items():
        config = patch_set.config
        sets.append(
            {
                **manager.describe(name),
                "name": name,
                "error": patch_set.error,
                "update_entity_override": config.update_entity if config else None,
                "repository": config.repository if config else None,
                "diffs": [
                    {"name": diff.name, "sha256": diff.sha256, "files": list(diff.paths)}
                    for diff in patch_set.diffs
                ],
            }
        )
    return {"sets": sets}
