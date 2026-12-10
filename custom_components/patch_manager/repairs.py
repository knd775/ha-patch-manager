"""Fix flows for Patch Manager's repairs."""

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from . import PatchManagerConfigEntry
from .const import DOMAIN, ISSUE_RESTART_REQUIRED


class RestartFlow(ConfirmRepairFlow):
    """Restarts Home Assistant so the patched files load."""

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        entries: list[PatchManagerConfigEntry] = self.hass.config_entries.async_loaded_entries(
            DOMAIN
        )
        if not entries or not ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id):
            # The set was re-applied, removed or reloaded while the dialog was open.
            return self.async_abort(reason="issue_gone")
        if user_input is None:
            return await super().async_step_confirm()
        try:
            await entries[0].runtime_data.async_restart_now()
        except HomeAssistantError as err:
            # Typically a failed config check, which the restart service runs first.
            return self.async_abort(
                reason="restart_failed", description_placeholders={"detail": str(err)}
            )
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    if issue_id.endswith(f"_{ISSUE_RESTART_REQUIRED}"):
        return RestartFlow()
    return ConfirmRepairFlow()
