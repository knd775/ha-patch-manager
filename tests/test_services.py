"""Reading and editing patch sets through the services."""

from pathlib import Path
import shutil
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util.json import JsonValueType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
import yaml

from custom_components.patch_manager.const import DOMAIN

from .helpers import (
    FIX_DIFF,
    ORIGINAL,
    client_text,
    dig,
    install_acme,
    rename_diff,
    setup_entry,
    state_of,
    write_patch_set,
)

FIX = FIX_DIFF.read_text()
KEY = 'error_key = "unexpected_response"'
STALE_DIFF = rename_diff(KEY, 'error_key = "x"').replace("class UnexpectedResponse", "class Other")
FIX_URL = "https://example.com/fix.diff"


async def call(hass: HomeAssistant, service: str, **data: Any) -> JsonValueType:
    response = await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=service not in ("remove", "reload")
    )
    return dict(response) if response is not None else None


def settings(config_dir: Path, name: str = "fix") -> dict[str, object]:
    loaded: dict[str, object] = yaml.safe_load(
        (config_dir / "patches" / name / "patch.yaml").read_text()
    )
    return loaded


@pytest.fixture
async def entry(hass: HomeAssistant, config_dir: Path) -> MockConfigEntry:
    install_acme(config_dir)
    return await setup_entry(hass)


async def test_create_applies_and_shows_in_the_ui(
    hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry
) -> None:
    response = await call(
        hass, "create", name="fix", target="acme", diff=FIX_DIFF.read_text(), description="401s"
    )

    assert dig(response, "sets", "fix", "state") == "applied"
    assert "class Unauthorized" in client_text(config_dir)
    assert settings(config_dir) == {
        "target": "acme",
        "versions": "==1.1.0",
        "description": "401s",
        "auto_restart": False,
    }
    (subentry,) = entry.subentries.values()
    assert subentry.title == "fix"

    # Recorded as a UI set, so a reload keeps it rather than treating it as removed.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert state_of(hass, "sensor.patch_fix").state == "applied"


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({"name": "../fix"}, "invalid_name"),
        ({"name": "taken"}, "name_exists"),
        ({"target": "missing"}, "unknown_target"),
        ({"diff": " "}, "no_source"),
        ({"source_url": FIX_URL}, "one_source"),
        # Written against text the installed release doesn't have.
        (
            {"diff": STALE_DIFF},
            "does_not_apply",
        ),
        ({"versions": "1.1"}, "invalid_versions"),
    ],
)
async def test_create_refuses_before_writing(
    hass: HomeAssistant,
    config_dir: Path,
    entry: MockConfigEntry,
    data: dict[str, str],
    key: str,
) -> None:
    write_patch_set(config_dir, "taken")
    await call(hass, "reload")
    before = client_text(config_dir)

    with pytest.raises(ServiceValidationError) as err:
        await call(
            hass,
            "create",
            **{"name": "fix", "target": "acme", "diff": FIX_DIFF.read_text(), **data},
        )

    assert err.value.translation_key == key
    assert not entry.subentries
    assert not (config_dir / "patches" / "fix").exists()
    assert client_text(config_dir) == before


async def test_update_changes_only_the_given_settings(
    hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry
) -> None:
    await call(
        hass, "create", name="fix", target="acme", diff=FIX_DIFF.read_text(), description="401s"
    )

    await call(hass, "update", name="fix", versions=">=1.1,<1.3")

    assert settings(config_dir) == {
        "target": "acme",
        "versions": ">=1.1,<1.3",
        "description": "401s",
        "auto_restart": False,
    }
    assert (config_dir / "patches/fix/patch.diff").read_text() == FIX_DIFF.read_text()


async def test_update_replaces_the_diff(
    hass: HomeAssistant,
    config_dir: Path,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.get(FIX_URL, text=FIX_DIFF.read_text())
    await call(hass, "create", name="fix", target="acme", source_url=FIX_URL)

    response = await call(
        hass, "update", name="fix", diff=rename_diff(KEY, 'error_key = "replaced"')
    )

    assert dig(response, "sets", "fix", "state") == "applied"
    text = client_text(config_dir)
    assert 'error_key = "replaced"' in text
    assert "class Unauthorized" not in text
    # The link no longer matches the diff.
    assert "source_url" not in settings(config_dir)

    await call(hass, "update", name="fix", source_url=FIX_URL, refetch=True)
    assert "class Unauthorized" in client_text(config_dir)
    assert settings(config_dir)["source_url"] == FIX_URL


async def test_remove_reverts_and_deletes(
    hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry
) -> None:
    await call(hass, "create", name="fix", target="acme", diff=FIX_DIFF.read_text())

    await call(hass, "remove", name="fix")
    await hass.async_block_till_done()

    assert client_text(config_dir) == ORIGINAL
    assert not entry.subentries
    assert not (config_dir / "patches" / "fix").exists()
    assert hass.states.get("sensor.patch_fix") is None


@pytest.mark.parametrize("service", ["update", "remove"])
async def test_edits_refuse_sets_written_by_hand(
    hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry, service: str
) -> None:
    folder = write_patch_set(config_dir, "by_hand")
    await call(hass, "reload")
    await call(hass, "apply")

    with pytest.raises(ServiceValidationError) as err:
        await call(hass, service, name="by_hand")

    assert err.value.translation_key == "edited_by_hand"
    assert (folder / "patch.yaml").exists()
    assert "class Unauthorized" in client_text(config_dir)


async def test_get_returns_the_diff_text(
    hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry
) -> None:
    write_patch_set(config_dir, "by_hand")
    await call(hass, "reload")
    await call(hass, "apply")

    response = await call(hass, "get", name="by_hand")

    assert dig(response, "state") == "applied"
    assert dig(response, "editable") is False
    assert dig(response, "diff_text") == {"0001-retry-unauthorized.diff": FIX_DIFF.read_text()}

    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "get", name="missing")
    assert err.value.translation_key == "unknown_patch_set"


async def test_get_returns_a_diff_that_failed_to_load(
    hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry
) -> None:
    # Outside the target, with a Latin-1 byte the response can't carry as is.
    path = "custom_components/other/x.py"
    broken = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-x\n".encode() + b"+caf\xe9\n"
    write_patch_set(config_dir, "broken", diffs={})
    (config_dir / "patches/broken/0001.diff").write_bytes(broken)
    await call(hass, "reload")

    response = await call(hass, "get", name="broken")

    assert dig(response, "load_error")
    text = dig(response, "diff_text", "0001.diff")
    assert isinstance(text, str)
    assert text.endswith("+caf�\n")


async def test_update_with_an_empty_link_clears_it(
    hass: HomeAssistant,
    config_dir: Path,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.get(FIX_URL, text=FIX)
    await call(hass, "create", name="fix", target="acme", source_url=FIX_URL)

    await call(hass, "update", name="fix", source_url="")

    assert "source_url" not in settings(config_dir)
    assert "class Unauthorized" in client_text(config_dir)


async def test_remove_a_set_whose_folder_was_deleted(
    hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry
) -> None:
    await call(hass, "create", name="fix", target="acme", diff=FIX)
    await call(hass, "revert", name="fix")
    shutil.rmtree(config_dir / "patches" / "fix")
    await call(hass, "reload")

    await call(hass, "remove", name="fix")
    await hass.async_block_till_done()

    assert not entry.subentries


async def test_disabled_set_survives_update_and_restart(
    hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry
) -> None:
    await call(hass, "create", name="fix", target="acme", diff=FIX)
    before = await call(hass, "get", name="fix")
    await call(hass, "update", name="fix", enabled=False)
    assert settings(config_dir)["enabled"] is False
    assert client_text(config_dir) == ORIGINAL

    install_acme(config_dir, version="1.2.0")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert state_of(hass, "sensor.patch_fix").state == "disabled"
    await call(hass, "update", name="fix", versions=">=1.1")
    for service in ("check", "apply"):
        result = await call(hass, service, name="fix")
        assert dig(result, "sets", "fix", "state") == "disabled"
    assert client_text(config_dir) == ORIGINAL
    saved = await call(hass, "get", name="fix")
    assert dig(saved, "diff_text") == dig(before, "diff_text")
    assert dig(saved, "enabled") is False

    result = await call(hass, "update", name="fix", enabled=True)
    assert dig(result, "sets", "fix", "state") == "applied"
    assert "class Unauthorized" in client_text(config_dir)
