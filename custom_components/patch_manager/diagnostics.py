"""Diagnostics: patch set metadata and status. Diff contents are never included."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import PatchManagerConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PatchManagerConfigEntry
) -> dict[str, Any]:
    manager = entry.runtime_data
    sets = []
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
                    {"name": diff.name, "sha256": diff.sha256, "files": diff.paths}
                    for diff in patch_set.diffs
                ],
            }
        )
    return {"sets": sets}
