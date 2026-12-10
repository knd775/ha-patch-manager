"""Patch Manager's LLM tools, as Home Assistant's MCP Server calls them."""

from pathlib import Path

from homeassistant.auth.models import User
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import llm
from homeassistant.util.json import JsonValueType
import pytest

from custom_components.patch_manager.const import DOMAIN

from .helpers import CLIENT, FIX_DIFF, dig, install_acme, setup_entry


def llm_context(user: User | None) -> llm.LLMContext:
    return llm.LLMContext(
        platform="mcp_server",
        context=Context(user_id=user.id if user else None),
        language="en",
        assistant="mcp_server",
        device_id=None,
    )


async def call_tool(api: llm.APIInstance, name: str, /, **args: object) -> llm.ToolResult:
    # APIInstance.async_call_tool records a conversation trace, which needs packages the
    # test environment doesn't have, so the tool is called the way it would call it.
    (tool,) = [tool for tool in api.tools if tool.name == name]
    result = await tool.async_call(
        api.api.hass, llm.ToolInput(tool_name=name, tool_args=dict(args)), api.llm_context
    )
    assert isinstance(result, llm.ToolResult)
    return result


async def test_tools_read_and_edit_patch_sets(
    hass: HomeAssistant, config_dir: Path, hass_admin_user: User
) -> None:
    install_acme(config_dir)
    entry = await setup_entry(hass)
    api = await llm.async_get_api(hass, DOMAIN, llm_context(hass_admin_user))

    async def tool(name: str, /, **args: object) -> JsonValueType:
        result = await call_tool(api, name, **args)
        assert not result.error
        return result.data

    found = await tool("list_integrations")
    assert dig(found, "integrations") == [{"domain": "acme", "name": "Acme", "version": "1.1.0"}]

    created = await tool("create_patch_set", name="fix", target="acme", diff=FIX_DIFF.read_text())
    assert dig(created, "sets", "fix", "state") == "applied"
    assert "class Unauthorized" in (config_dir / CLIENT).read_text()

    got = await tool("get_patch_set", name="fix")
    assert dig(got, "diff_text", "patch.diff") == FIX_DIFF.read_text()

    await tool("remove_patch_set", name="fix")
    assert "class Unauthorized" not in (config_dir / CLIENT).read_text()
    listed = await tool("list_patch_sets")
    assert dig(listed, "sets") == {}

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert DOMAIN not in [api.id for api in llm.async_get_apis(hass)]


@pytest.mark.parametrize("with_user", [False, True])
async def test_tools_need_an_admin(
    hass: HomeAssistant,
    config_dir: Path,
    hass_read_only_user: User,
    with_user: bool,
) -> None:
    install_acme(config_dir)
    await setup_entry(hass)
    # Without a user, as from a voice satellite, or as a user who isn't an admin.
    context = llm_context(hass_read_only_user if with_user else None)
    try:
        api = await llm.async_get_api(hass, DOMAIN, context)
    except Unauthorized:
        return  # Newer Home Assistant versions refuse before handing out the tools.

    with pytest.raises(Unauthorized):
        await call_tool(api, "list_patch_sets")
