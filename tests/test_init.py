"""Integration tests running Patch Manager inside Home Assistant."""

import asyncio
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

from homeassistant import config_entries
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_mock_service,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.patch_manager import manager as manager_module
from custom_components.patch_manager.const import DOMAIN
from custom_components.patch_manager.diagnostics import async_get_config_entry_diagnostics

from .helpers import (
    CONFIG_FLOW,
    FIXTURES,
    dig,
    install_localthings,
    placeholders,
    release_tarball,
    setup_entry,
    state_of,
    unified,
    write_patch_set,
)

SENSOR = "sensor.patch_localthings"
UPDATE_ENTITY = "update.localthings_update"
PATCHED_MARKER = "class DeviceUnauthorized(UnexpectedResponse):"
TARBALL_URL = "https://github.com/mbillow/localthings/archive/v0.42.0.tar.gz"
YAML_WITH_ENTITY = (
    f'target: localthings\nversions: ">=0.41,<0.43"\nupdate_entity: {UPDATE_ENTITY}\n'
)


def patched(config_dir: Path) -> bool:
    return PATCHED_MARKER in (config_dir / CONFIG_FLOW).read_text()


def issue_ids(hass: HomeAssistant) -> set[str]:
    return {issue_id for domain, issue_id in ir.async_get(hass).issues if domain == DOMAIN}


@pytest.fixture
def target_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend LocalThings is already imported, so patching it needs a restart."""
    monkeypatch.setitem(
        sys.modules, "custom_components.localthings", ModuleType("custom_components.localthings")
    )


def set_update_entity(
    hass: HomeAssistant, installed: str, latest: str, release_url: str | None = None
) -> None:
    """Mimic the Marketplace's update entity for LocalThings."""
    hass.states.async_set(
        UPDATE_ENTITY,
        "on" if installed != latest else "off",
        {
            "installed_version": installed,
            "latest_version": latest,
            "release_url": release_url
            or f"https://github.com/mbillow/localthings/releases/tag/{latest}",
        },
    )


async def test_config_flow_single_instance(hass: HomeAssistant, config_dir: Path) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_startup_applies_pending_set(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir)
    logbook = async_capture_events(hass, "logbook_entry")

    await setup_entry(hass)

    assert patched(config_dir)
    state = state_of(hass, SENSOR)
    assert state is not None
    assert state.state == "applied"
    assert state.attributes["target_version"] == "0.41.0"
    assert state.attributes["diffs"] == ["0001-owner-uuid.diff"]
    assert state.attributes["restart_required"] is False
    assert [e.data["message"] for e in logbook] == ["applied 1 diff(s) to localthings 0.41.0"]
    assert logbook[0].data["entity_id"] == SENSOR
    # LocalThings wasn't imported yet, so there's nothing to restart for.
    assert issue_ids(hass) == set()


async def test_startup_with_set_already_applied(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir)
    await setup_entry(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    logbook = async_capture_events(hass, "logbook_entry")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert state_of(hass, SENSOR).state == "applied"
    assert logbook == []


async def test_version_mismatch(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir, version="0.43.0")
    write_patch_set(config_dir)
    await setup_entry(hass)

    assert not patched(config_dir)
    assert state_of(hass, SENSOR).state == "version_mismatch"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "localthings_version_mismatch")
    assert issue is not None
    assert placeholders(issue)["version"] == "0.43.0"
    assert placeholders(issue)["versions"] == "<0.43,>=0.41"


async def test_conflict_fails_and_names_the_hunk(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir, "v0.40.0")
    write_patch_set(config_dir, yaml_text='target: localthings\nversions: ">=0.40"\n')
    original = (config_dir / CONFIG_FLOW).read_text()
    await setup_entry(hass)

    assert (config_dir / CONFIG_FLOW).read_text() == original
    state = state_of(hass, SENSOR)
    assert state.state == "failed"
    assert state.attributes["failure"]["file"] == CONFIG_FLOW
    assert state.attributes["failure"]["hunk"] == 1
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "localthings_failed")
    assert issue is not None
    assert "hunk #1 `@@ -267,6 +267,15 @@" in placeholders(issue)["detail"]


async def test_target_not_installed(hass: HomeAssistant, config_dir: Path) -> None:
    write_patch_set(config_dir)
    await setup_entry(hass)
    state = state_of(hass, SENSOR)
    assert state.state == "failed"
    assert state.attributes["message"] == "custom_components/localthings is not installed"


async def test_broken_patch_yaml_shows_as_failed(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, yaml_text="target: localthings\n")
    await setup_entry(hass)
    assert state_of(hass, SENSOR).state == "failed"
    assert "localthings_failed" in issue_ids(hass)


async def test_restart_needed_raises_repair(
    hass: HomeAssistant, config_dir: Path, target_loaded: None
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir)
    restarts = async_mock_service(hass, "homeassistant", "restart")
    await setup_entry(hass)

    assert state_of(hass, SENSOR).attributes["restart_required"] is True
    assert issue_ids(hass) == {"localthings_restart_required"}
    assert restarts == []


async def fix_restart_issue(hass: HomeAssistant) -> dict[str, object]:
    """Open the restart repair and submit it, as the Repairs dashboard does."""
    assert await async_setup_component(hass, "repairs", {})
    flows = repairs_flow_manager(hass)
    assert flows is not None
    result = await flows.async_init(DOMAIN, data={"issue_id": "localthings_restart_required"})
    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"] == {
        "name": "localthings",
        "target": "localthings",
        "version": "0.41.0",
    }
    return dict(await flows.async_configure(result["flow_id"], {}))


async def test_restart_repair_restarts(
    hass: HomeAssistant, config_dir: Path, target_loaded: None
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir)
    restarts = async_mock_service(hass, "homeassistant", "restart")
    await setup_entry(hass)

    result = await fix_restart_issue(hass)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(restarts) == 1


async def test_restart_repair_reports_a_refused_restart(
    hass: HomeAssistant, config_dir: Path, target_loaded: None
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir)

    async def refuse(call: object) -> None:
        raise HomeAssistantError("configuration.yaml is invalid")

    hass.services.async_register("homeassistant", "restart", refuse)
    await setup_entry(hass)

    result = await fix_restart_issue(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "restart_failed"
    assert result["description_placeholders"] == {"detail": "configuration.yaml is invalid"}
    assert issue_ids(hass) == {"localthings_restart_required"}


async def test_restart_issue_survives_entry_reload(
    hass: HomeAssistant, config_dir: Path, target_loaded: None
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir)
    entry = await setup_entry(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    # Reloading the entry isn't a restart; the patched files still aren't loaded.
    assert issue_ids(hass) == {"localthings_restart_required"}
    assert state_of(hass, SENSOR).attributes["restart_required"] is True


async def test_auto_restart_once_per_boot(
    hass: HomeAssistant, config_dir: Path, target_loaded: None
) -> None:
    install_localthings(config_dir)
    write_patch_set(
        config_dir, yaml_text='target: localthings\nversions: ">=0.41"\nauto_restart: true\n'
    )
    restarts = async_mock_service(hass, "homeassistant", "restart")
    await setup_entry(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(restarts) == 1
    assert issue_ids(hass) == set()

    # Same boot: revert and re-apply. Patch Manager must not restart again.
    await hass.services.async_call(DOMAIN, "revert", blocking=True)
    await hass.services.async_call(DOMAIN, "apply", blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(restarts) == 1
    assert issue_ids(hass) == {"localthings_restart_required"}


async def test_refused_restart_falls_back_to_repair(
    hass: HomeAssistant, config_dir: Path, target_loaded: None
) -> None:
    install_localthings(config_dir)
    write_patch_set(
        config_dir, yaml_text='target: localthings\nversions: ">=0.41"\nauto_restart: true\n'
    )

    async def refuse(call: object) -> None:
        raise HomeAssistantError("configuration.yaml is invalid")

    hass.services.async_register("homeassistant", "restart", refuse)
    await setup_entry(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue_ids(hass) == {"localthings_restart_required"}


async def test_restart_loop_guard_across_boots(
    hass: HomeAssistant, config_dir: Path, target_loaded: None
) -> None:
    install_localthings(config_dir)
    write_patch_set(
        config_dir, yaml_text='target: localthings\nversions: ">=0.41"\nauto_restart: true\n'
    )
    restarts = async_mock_service(hass, "homeassistant", "restart")
    entry = await setup_entry(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(restarts) == 1

    # "Reboot" with something having undone the patch in between.
    await hass.config_entries.async_unload(entry.entry_id)
    hass.data.pop(manager_module.BOOT_KEY)
    install_localthings(config_dir)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert patched(config_dir)
    assert len(restarts) == 1
    assert issue_ids(hass) == {"localthings_restart_loop"}


async def test_restart_loop_guard_resets_after_a_clean_boot(
    hass: HomeAssistant, config_dir: Path, target_loaded: None
) -> None:
    install_localthings(config_dir)
    write_patch_set(
        config_dir, yaml_text='target: localthings\nversions: ">=0.41"\nauto_restart: true\n'
    )
    restarts = async_mock_service(hass, "homeassistant", "restart")
    entry = await setup_entry(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    # A clean boot: the patch is still there.
    await hass.config_entries.async_unload(entry.entry_id)
    hass.data.pop(manager_module.BOOT_KEY)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(restarts) == 1

    # Next boot after an unrelated revert: restarting is allowed again.
    await hass.config_entries.async_unload(entry.entry_id)
    hass.data.pop(manager_module.BOOT_KEY)
    install_localthings(config_dir)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(restarts) == 2


async def test_marketplace_update_triggers_reapply(
    hass: HomeAssistant, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module, "UPDATE_POLL_INTERVAL", 0.01)
    install_localthings(config_dir)
    write_patch_set(config_dir, yaml_text=YAML_WITH_ENTITY)
    set_update_entity(hass, "v0.41.0", "v0.41.0")
    await setup_entry(hass)
    assert patched(config_dir)
    assert state_of(hass, SENSOR).attributes["update_entity"] == UPDATE_ENTITY

    # The Marketplace reports the new version before its files are all on disk.
    set_update_entity(hass, "v0.42.0", "v0.42.0")
    await asyncio.sleep(0.05)
    assert state_of(hass, SENSOR).attributes["target_version"] == "0.41.0"

    install_localthings(config_dir, version="0.42.0")
    await hass.async_block_till_done(wait_background_tasks=True)

    assert patched(config_dir)
    state = state_of(hass, SENSOR)
    assert state.state == "applied"
    assert state.attributes["target_version"] == "0.42.0"
    assert state.attributes["last_action"] == "apply"


async def test_marketplace_update_to_broken_version(
    hass: HomeAssistant, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module, "UPDATE_POLL_INTERVAL", 0.01)
    install_localthings(config_dir)
    write_patch_set(config_dir, yaml_text=YAML_WITH_ENTITY)
    set_update_entity(hass, "v0.41.0", "v0.41.0")
    await setup_entry(hass)

    install_localthings(config_dir, "v0.40.0", version="0.42.0")
    set_update_entity(hass, "v0.42.0", "v0.42.0")
    await hass.async_block_till_done(wait_background_tasks=True)

    assert state_of(hass, SENSOR).state == "failed"
    assert "localthings_failed" in issue_ids(hass)


@pytest.mark.parametrize(
    ("tag", "expected_state", "expected_result"),
    [("v0.41.0", "applied", "will_apply"), ("v0.40.0", "will_break", "will_break")],
)
async def test_preflight_on_new_release(
    hass: HomeAssistant,
    config_dir: Path,
    aioclient_mock: AiohttpClientMocker,
    tag: str,
    expected_state: str,
    expected_result: str,
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, yaml_text=YAML_WITH_ENTITY)
    set_update_entity(hass, "v0.41.0", "v0.41.0")
    await setup_entry(hass)
    aioclient_mock.get(TARBALL_URL, content=release_tarball(tag, "0.42.0"))

    set_update_entity(hass, "v0.41.0", "v0.42.0")
    await hass.async_block_till_done(wait_background_tasks=True)

    state = state_of(hass, SENSOR)
    assert state.state == expected_state
    assert state.attributes["preflight"]["version"] == "v0.42.0"
    assert state.attributes["preflight"]["result"] == expected_result
    assert ("localthings_will_break" in issue_ids(hass)) is (expected_result == "will_break")
    assert aioclient_mock.call_count == 1


async def test_preflight_downloads_once_for_sets_sharing_a_release(
    hass: HomeAssistant, config_dir: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, "first", yaml_text=YAML_WITH_ENTITY)
    write_patch_set(config_dir, "second", yaml_text=YAML_WITH_ENTITY)
    set_update_entity(hass, "v0.41.0", "v0.41.0")
    await setup_entry(hass)
    aioclient_mock.get(TARBALL_URL, content=release_tarball("v0.40.0", "0.42.0"))

    set_update_entity(hass, "v0.41.0", "v0.42.0")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state_of(hass, "sensor.patch_first").state == "will_break"
    assert state_of(hass, "sensor.patch_second").state == "will_break"
    assert aioclient_mock.call_count == 1

    # Reloading with unchanged diffs doesn't fetch the release again.
    await hass.services.async_call(DOMAIN, "reload", blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert aioclient_mock.call_count == 1


async def test_stale_preflight_result_is_dropped(
    hass: HomeAssistant, config_dir: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, yaml_text=YAML_WITH_ENTITY)
    set_update_entity(hass, "v0.41.0", "v0.41.0")
    await setup_entry(hass)
    newer_done = asyncio.Event()
    old_archive = release_tarball("v0.40.0", "0.42.0")

    async def slow_old_download(
        method: str, url: object, data: object
    ) -> AiohttpClientMockResponse:
        await newer_done.wait()
        return AiohttpClientMockResponse(method, url, response=old_archive)

    async def newer_download(method: str, url: object, data: object) -> AiohttpClientMockResponse:
        newer_done.set()
        return AiohttpClientMockResponse(method, url, response=release_tarball("v0.41.0", "0.42.1"))

    aioclient_mock.get(TARBALL_URL, side_effect=slow_old_download)
    aioclient_mock.get(TARBALL_URL.replace("v0.42.0", "v0.42.1"), side_effect=newer_download)

    # 0.42.1 is offered, and checked, before the 0.42.0 download finishes.
    set_update_entity(hass, "v0.41.0", "v0.42.0")
    await asyncio.sleep(0)
    set_update_entity(hass, "v0.41.0", "v0.42.1")
    await hass.async_block_till_done(wait_background_tasks=True)

    state = state_of(hass, SENSOR)
    assert state.attributes["preflight"]["version"] == "v0.42.1"
    assert state.state == "applied"


async def test_preflight_clears_once_the_update_is_installed(
    hass: HomeAssistant,
    config_dir: Path,
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "UPDATE_POLL_INTERVAL", 0.01)
    install_localthings(config_dir)
    write_patch_set(config_dir, yaml_text=YAML_WITH_ENTITY)
    set_update_entity(hass, "v0.41.0", "v0.41.0")
    await setup_entry(hass)
    aioclient_mock.get(TARBALL_URL, content=release_tarball("v0.40.0", "0.42.0"))
    set_update_entity(hass, "v0.41.0", "v0.42.0")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state_of(hass, SENSOR).state == "will_break"

    install_localthings(config_dir, version="0.42.0")  # a fixed release, as it turns out
    set_update_entity(hass, "v0.42.0", "v0.42.0")
    await hass.async_block_till_done(wait_background_tasks=True)

    state = state_of(hass, SENSOR)
    assert state.state == "applied"
    assert state.attributes["preflight"] is None
    assert "localthings_will_break" not in issue_ids(hass)


async def test_preflight_at_startup_when_update_already_offered(
    hass: HomeAssistant, config_dir: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, yaml_text=YAML_WITH_ENTITY)
    aioclient_mock.get(TARBALL_URL, content=release_tarball("v0.40.0", "0.42.0"))
    set_update_entity(hass, "v0.41.0", "v0.42.0")
    await setup_entry(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state_of(hass, SENSOR).state == "will_break"


async def test_preflight_for_a_repository_without_releases(
    hass: HomeAssistant, config_dir: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, yaml_text=YAML_WITH_ENTITY)
    set_update_entity(hass, "abc1234", "abc1234")
    await setup_entry(hass)
    aioclient_mock.get(
        "https://github.com/mbillow/localthings/archive/def5678.tar.gz",
        content=release_tarball("v0.40.0", "0.42.0"),
    )

    # Without releases the version is a commit and release_url is the bare repository.
    set_update_entity(hass, "abc1234", "def5678", "https://github.com/mbillow/localthings")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state_of(hass, SENSOR).state == "will_break"


async def test_preflight_download_error_is_unknown(
    hass: HomeAssistant, config_dir: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, yaml_text=YAML_WITH_ENTITY)
    set_update_entity(hass, "v0.41.0", "v0.41.0")
    await setup_entry(hass)
    aioclient_mock.get(TARBALL_URL, status=404)
    set_update_entity(hass, "v0.41.0", "v0.42.0")
    await hass.async_block_till_done(wait_background_tasks=True)

    state = state_of(hass, SENSOR)
    assert state.state == "applied"
    assert state.attributes["preflight"]["result"] == "unknown"


async def test_discovers_marketplace_update_entity(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir)
    registry = er.async_get(hass)
    entity = registry.async_get_or_create(
        "update", "marketplace", "123456", suggested_object_id="lt"
    )
    marketplace = MockConfigEntry(domain="marketplace", state=ConfigEntryState.LOADED)
    marketplace.add_to_hass(hass)
    marketplace.runtime_data = SimpleNamespace(
        repositories=SimpleNamespace(
            list_all=[
                SimpleNamespace(data=SimpleNamespace(domain="other", id="1")),
                SimpleNamespace(data=SimpleNamespace(domain="localthings", id="123456")),
            ]
        )
    )
    await setup_entry(hass)
    assert state_of(hass, SENSOR).attributes["update_entity"] == entity.entity_id


async def test_discovers_marketplace_entity_when_it_loads_late(
    hass: HomeAssistant, config_dir: Path
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir)
    registry = er.async_get(hass)
    entity = registry.async_get_or_create(
        "update", "marketplace", "123456", suggested_object_id="lt"
    )
    marketplace = MockConfigEntry(domain="marketplace", state=ConfigEntryState.SETUP_RETRY)
    marketplace.add_to_hass(hass)
    marketplace.runtime_data = SimpleNamespace(
        repositories=SimpleNamespace(
            list_all=[SimpleNamespace(data=SimpleNamespace(domain="localthings", id="123456"))]
        )
    )
    await setup_entry(hass)
    assert state_of(hass, SENSOR).attributes["update_entity"] is None

    marketplace.mock_state(hass, ConfigEntryState.LOADED)
    await hass.async_block_till_done()
    assert state_of(hass, SENSOR).attributes["update_entity"] == entity.entity_id


async def test_check_service_reports_without_writing(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    await setup_entry(hass)
    write_patch_set(config_dir)
    await hass.services.async_call(DOMAIN, "reload", blocking=True)
    await hass.async_block_till_done()
    assert state_of(hass, SENSOR).state == "pending"

    response = await hass.services.async_call(
        DOMAIN, "check", {"name": "localthings"}, blocking=True, return_response=True
    )
    assert dig(response, "sets", "localthings", "state") == "pending"
    assert not patched(config_dir)

    response = await hass.services.async_call(DOMAIN, "apply", blocking=True, return_response=True)
    assert dig(response, "sets", "localthings", "state") == "applied"
    assert patched(config_dir)


async def test_revert_service(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir)
    entry = await setup_entry(hass)
    logbook = async_capture_events(hass, "logbook_entry")

    await hass.services.async_call(DOMAIN, "revert", {"name": ["localthings"]}, blocking=True)
    assert (config_dir / CONFIG_FLOW).read_text() == (
        FIXTURES / "v0.41.0/config_flow.py"
    ).read_text()
    assert state_of(hass, SENSOR).state == "pending"
    assert [e.data["message"] for e in logbook] == ["reverted 1 file(s) in localthings"]

    # A reverted set stays reverted across restarts until it's applied on purpose.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not patched(config_dir)
    assert state_of(hass, SENSOR).attributes["message"] == (
        "reverted; call patch_manager.apply to re-apply"
    )

    await hass.services.async_call(DOMAIN, "apply", blocking=True)
    assert patched(config_dir)

    # And nothing left to revert after a revert.
    await hass.services.async_call(DOMAIN, "revert", blocking=True)
    with pytest.raises(HomeAssistantError, match="no backup"):
        await hass.services.async_call(DOMAIN, "revert", {"name": "localthings"}, blocking=True)


async def test_revert_all_skips_sets_with_nothing_to_revert(
    hass: HomeAssistant, config_dir: Path
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, "applied_set")
    write_patch_set(config_dir, "broken", yaml_text="target: localthings\n")
    await setup_entry(hass)

    await hass.services.async_call(DOMAIN, "revert", blocking=True)
    assert not patched(config_dir)
    with pytest.raises(HomeAssistantError, match="broken"):
        await hass.services.async_call(DOMAIN, "revert", {"name": "broken"}, blocking=True)


async def test_revert_refuses_to_drop_a_later_set(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, "a_first")
    original = (config_dir / CONFIG_FLOW).read_text()
    await setup_entry(hass)
    first_applied = (config_dir / CONFIG_FLOW).read_text()
    second = first_applied.replace(
        "class UnexpectedResponse(CannotConnect):", "class UnexpectedResponse(CannotConnect):  # b"
    )
    assert second != first_applied
    write_patch_set(config_dir, "b_second", diffs={"0001.diff": unified(first_applied, second)})
    await hass.services.async_call(DOMAIN, "reload", blocking=True)
    await hass.services.async_call(DOMAIN, "apply", blocking=True)
    assert (config_dir / CONFIG_FLOW).read_text() == second

    with pytest.raises(HomeAssistantError, match="revert b_second first"):
        await hass.services.async_call(DOMAIN, "revert", {"name": "a_first"}, blocking=True)
    assert (config_dir / CONFIG_FLOW).read_text() == second

    # Both at once works: the later set is undone first.
    await hass.services.async_call(DOMAIN, "revert", blocking=True)
    assert (config_dir / CONFIG_FLOW).read_text() == original


async def test_revert_order_follows_apply_order_not_names(
    hass: HomeAssistant, config_dir: Path
) -> None:
    install_localthings(config_dir)
    original = (config_dir / CONFIG_FLOW).read_text()
    # Two independent edits to the same file, so they apply in either order.
    edited = original.replace("def _subdevice_order(", "# b\ndef _subdevice_order(", 1)
    write_patch_set(config_dir, "a_first")
    write_patch_set(config_dir, "b_second", diffs={"0001.diff": unified(original, edited)})
    await setup_entry(hass)
    await hass.services.async_call(DOMAIN, "revert", blocking=True)
    assert (config_dir / CONFIG_FLOW).read_text() == original

    # Re-apply in the opposite order to the names.
    await hass.services.async_call(DOMAIN, "apply", {"name": "b_second"}, blocking=True)
    await hass.services.async_call(DOMAIN, "apply", {"name": "a_first"}, blocking=True)

    with pytest.raises(HomeAssistantError, match="revert a_first first"):
        await hass.services.async_call(DOMAIN, "revert", {"name": "b_second"}, blocking=True)
    await hass.services.async_call(DOMAIN, "revert", blocking=True)
    assert (config_dir / CONFIG_FLOW).read_text() == original


async def test_one_unreadable_target_does_not_stop_other_sets(
    hass: HomeAssistant, config_dir: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, "good")
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    (config_dir / "custom_components/linked").symlink_to(elsewhere)
    write_patch_set(
        config_dir,
        "linked",
        yaml_text='target: linked\nversions: ">=0"\n',
        diffs={
            "0001.diff": "--- a/custom_components/linked/x\n+++ b/custom_components/linked/x\n"
            "@@ -1 +1 @@\n-a\n+b\n"
        },
    )
    await setup_entry(hass)

    assert patched(config_dir)
    state = state_of(hass, "sensor.patch_linked")
    assert state.state == "failed"
    assert "symlinked folder" in state.attributes["message"]


async def test_reload_adds_and_removes_sets(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir, "first")
    entry = await setup_entry(hass)
    assert hass.states.get("sensor.patch_first") is not None

    write_patch_set(config_dir, "second", diffs={})
    (config_dir / "patches/first/patch.yaml").unlink()
    await hass.services.async_call(DOMAIN, "reload", blocking=True)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.patch_first") is None
    assert state_of(hass, "sensor.patch_second").state == "failed"
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_first") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_second")


async def test_unknown_set_name(hass: HomeAssistant, config_dir: Path) -> None:
    await setup_entry(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "check", {"name": "nope"}, blocking=True)


async def test_diagnostics_exclude_diff_contents(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    write_patch_set(config_dir)
    entry = await setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    sets = dig(diagnostics, "sets")
    assert isinstance(sets, list)
    assert len(sets) == 1
    assert dig(diagnostics, "sets", 0, "name") == "localthings"
    assert dig(diagnostics, "sets", 0, "state") == "applied"
    assert dig(diagnostics, "sets", 0, "diffs", 0, "files") == [CONFIG_FLOW]
    text = json.dumps(diagnostics)
    assert "LOCAL PATCH" not in text
    assert "DeviceUnauthorized" not in text
