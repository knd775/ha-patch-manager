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
        status = manager.status.get(name)
        sets.append(
            {
                "name": name,
                "error": patch_set.error,
                "target": config.target if config else None,
                "versions": str(config.versions) if config else None,
                "description": config.description if config else None,
                "auto_restart": config.auto_restart if config else None,
                "update_entity_override": config.update_entity if config else None,
                "repository": config.repository if config else None,
                "diffs": [
                    {"name": diff.name, "sha256": diff.sha256, "files": diff.paths}
                    for diff in patch_set.diffs
                ],
                "status": status.as_dict() if status else None,
            }
        )
    return {"sets": sets}
