"""Patch Manager's tools for LLMs, which Home Assistant's MCP Server can serve to MCP clients.

Each tool calls one of the services as the user behind the request, so the services' admin
check and validation apply to it as they do to any other caller.
"""

from dataclasses import dataclass
from pathlib import Path

from homeassistant.const import CONF_DESCRIPTION, CONF_ENABLED, CONF_TARGET
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import config_validation as cv, llm
import probatio

from . import patchset
from .const import (
    ATTR_NAME,
    CONF_AUTO_RESTART,
    CONF_DIFF,
    CONF_REFETCH,
    CONF_SOURCE_URL,
    CONF_VERSIONS,
    DOMAIN,
    SERVICE_APPLY,
    SERVICE_CHECK,
    SERVICE_CREATE,
    SERVICE_GET,
    SERVICE_REMOVE,
    SERVICE_REVERT,
    SERVICE_UPDATE,
)

API_PROMPT = """\
Patch Manager keeps local fixes applied to custom integrations under /config/custom_components/. \
A patch set is a unified diff (git diff format, paths starting custom_components/<target>/) plus \
a PEP 440 version range for the target integration. A set only applies while the installed \
version is in range, and Patch Manager backs up every file it changes so a set can be reverted.

States: applied, pending (not written yet), failed (the diff doesn't apply; `failure` says \
which hunk), version_mismatch (installed version outside the range), will_break (an update on \
offer would break the set).

Changed Python files only load after Home Assistant restarts. When a set reports \
restart_required, tell the user; don't restart Home Assistant yourself unless they ask.

Only sets added from the UI or with create_patch_set can be edited or removed with these \
tools. Sets written by hand under /config/patches/ can be read, checked, applied and reverted.\
"""

_NAME = probatio.Required(ATTR_NAME, description="The patch set's name.")
_NAMES = probatio.Optional(ATTR_NAME, description="Patch set names. Leave out for every set.")
_NAMES_ONLY: dict[probatio.Marker, object] = {_NAMES: probatio.All(cv.ensure_list, [str])}
_DIFF = probatio.Optional(
    CONF_DIFF,
    description=(
        "A unified diff in git format. Parts for files outside custom_components/<target>/ "
        "are dropped. Give this or source_url, not both."
    ),
)
_SOURCE_URL = probatio.Optional(
    CONF_SOURCE_URL,
    description=(
        "A link to fetch the diff from: a GitHub pull request, commit or compare page, or a "
        "raw .diff/.patch URL."
    ),
)
_VERSIONS = probatio.Optional(
    CONF_VERSIONS,
    description='A PEP 440 specifier for the target\'s version, such as ">=1.4,<1.6".',
)
_DESCRIPTION = probatio.Optional(CONF_DESCRIPTION, description="What the set fixes.")
_AUTO_RESTART = probatio.Optional(
    CONF_AUTO_RESTART,
    description=(
        "Restart Home Assistant by itself after applying. Leave false unless the user asks."
    ),
)


@dataclass(slots=True, kw_only=True)
class PatchManagerAPI(llm.API):
    # Newer Home Assistant versions check this before handing out the tools; older ones rely
    # on the check in each tool.
    requires_admin: bool = True

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        return llm.APIInstance(
            api=self, api_prompt=API_PROMPT, llm_context=llm_context, tools=list(_TOOLS)
        )


_READ_ONLY = llm.ToolAnnotations(
    read_only=True, destructive=False, idempotent=True, open_world=False
)


def _tools() -> list[llm.Tool]:
    return [
        ListIntegrationsTool(),
        _ServiceTool(
            "list_patch_sets",
            SERVICE_CHECK,
            "List patch sets and their status. Checks each set against the installed files "
            "without writing anything.",
            _NAMES_ONLY,
            _READ_ONLY,
        ),
        _ServiceTool(
            "get_patch_set",
            SERVICE_GET,
            "Get one patch set: its status, settings and the full text of its diffs.",
            {_NAME: str},
            _READ_ONLY,
        ),
        _ServiceTool(
            "create_patch_set",
            SERVICE_CREATE,
            "Add a patch set and apply it. Nothing is written if the diff doesn't apply to the "
            "installed version. The version range defaults to the installed version exactly.",
            {
                _NAME: str,
                probatio.Required(
                    CONF_TARGET,
                    description="The integration's domain, its folder under custom_components/.",
                ): str,
                _DIFF: str,
                _SOURCE_URL: str,
                _VERSIONS: str,
                _DESCRIPTION: str,
                _AUTO_RESTART: bool,
            },
            llm.ToolAnnotations(),
        ),
        _ServiceTool(
            "update_patch_set",
            SERVICE_UPDATE,
            "Change a patch set. Settings left out keep their values. A new diff replaces the "
            "old one, which is reverted first; nothing changes if the new one doesn't apply.",
            {
                _NAME: str,
                _DIFF: str,
                _SOURCE_URL: str,
                probatio.Optional(
                    CONF_ENABLED, description="Disable to revert and keep the set, enable to apply."
                ): bool,
                probatio.Optional(
                    CONF_REFETCH, description="Fetch the diff again from the set's source_url."
                ): bool,
                _VERSIONS: str,
                _DESCRIPTION: str,
                _AUTO_RESTART: bool,
            },
            llm.ToolAnnotations(),
        ),
        _ServiceTool(
            "remove_patch_set",
            SERVICE_REMOVE,
            "Revert a patch set and delete it.",
            {_NAME: str},
            llm.ToolAnnotations(open_world=False),
            responds=False,
        ),
        _ServiceTool(
            "apply_patch_sets",
            SERVICE_APPLY,
            "Apply pending patch sets, including ones that were reverted.",
            _NAMES_ONLY,
            llm.ToolAnnotations(idempotent=True, open_world=False),
        ),
        _ServiceTool(
            "revert_patch_sets",
            SERVICE_REVERT,
            "Restore the files a patch set changed. It stays unapplied until applied again or "
            "the target is updated.",
            _NAMES_ONLY,
            llm.ToolAnnotations(idempotent=True, open_world=False),
        ),
    ]


async def _require_admin(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    # A request without a user, like a voice satellite's, would pass the services' admin
    # check, and these tools rewrite integration code.
    context = llm_context.context
    user = await hass.auth.async_get_user(context.user_id) if context and context.user_id else None
    if user is None or not user.is_admin:
        raise Unauthorized(context=context)


class _ServiceTool(llm.Tool):
    integration = DOMAIN

    def __init__(
        self,
        name: str,
        service: str,
        description: str,
        parameters: dict[probatio.Marker, object],
        annotations: llm.ToolAnnotations,
        *,
        responds: bool = True,
    ) -> None:
        self.name = name
        self.description = description
        self.parameters = probatio.Schema(parameters)
        self.annotations = annotations
        self._service = service
        self._responds = responds

    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> llm.ToolResult:
        await _require_admin(hass, llm_context)
        args = self.parameters(tool_input.tool_args)
        response = await hass.services.async_call(
            DOMAIN,
            self._service,
            args,
            blocking=True,
            context=llm_context.context,
            return_response=self._responds,
        )
        return llm.ToolResult(data=dict(response or {"success": True}))


class ListIntegrationsTool(llm.Tool):
    name = "list_integrations"
    description = (
        "List the custom integrations a patch set can target, with their installed versions."
    )
    annotations = _READ_ONLY
    integration = DOMAIN

    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> llm.ToolResult:
        await _require_admin(hass, llm_context)
        found = await hass.async_add_executor_job(
            patchset.installed_integrations, Path(hass.config.config_dir)
        )
        return llm.ToolResult(
            data={
                "integrations": [
                    {"domain": domain, "name": label, "version": version}
                    for domain, label, version in found
                ]
            }
        )


# The tools keep no per-request state, so one set serves every request.
_TOOLS = _tools()
