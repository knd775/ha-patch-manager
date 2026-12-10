"""Adding, editing and removing patch sets from the UI."""

from io import BytesIO
from pathlib import Path

import aiohttp
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator
import yaml

from custom_components.patch_manager import patchset
from custom_components.patch_manager.const import DOMAIN, SUBENTRY_PATCH_SET

from .helpers import (
    CONFIG_FLOW,
    FIXTURES,
    OWNER_UUID_DIFF,
    install_localthings,
    setup_entry,
    state_of,
    unified,
)

SENSOR = "sensor.patch_owner_uuid"
PR_URL = "https://github.com/mbillow/localthings/pull/7"
PR_DIFF_URL = "https://github.com/mbillow/localthings/pull/7.diff"
README_SECTION = (
    "diff --git a/README.md b/README.md\n"
    "--- a/README.md\n"
    "+++ b/README.md\n"
    "@@ -1 +1 @@\n"
    "-old\n"
    "+new\n"
)
ORIGINAL = (FIXTURES / "v0.41.0" / "config_flow.py").read_text()


async def add_set(hass: HomeAssistant, entry: MockConfigEntry, **source: str) -> dict[str, object]:
    """Run the add flow through both steps and return the details form."""
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_PATCH_SET), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "owner_uuid", "target": "localthings", **source}
    )
    assert result["type"] is FlowResultType.FORM, result.get("errors")
    assert result["step_id"] == "details"
    details = result
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"versions": "==0.41.0", "auto_restart": False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    return dict(details)


def config_flow_text(config_dir: Path) -> str:
    return (config_dir / CONFIG_FLOW).read_text()


def rename_diff(old: str, new: str) -> str:
    """A git diff for LocalThings v0.41.0 that renames one string."""
    after = ORIGINAL.replace(old, new, 1)
    assert after != ORIGINAL
    return f"diff --git a/{CONFIG_FLOW} b/{CONFIG_FLOW}\n" + unified(ORIGINAL, after)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (PR_URL, PR_DIFF_URL),
        (f"{PR_URL}/files#diff-1", PR_DIFF_URL),
        (
            "https://github.com/o/r/commit/0123abc",
            "https://github.com/o/r/commit/0123abc.diff",
        ),
        ("https://github.com/o/r/compare/v1...v2", "https://github.com/o/r/compare/v1...v2.diff"),
        (f"{PR_URL}/commits/0123abc", "https://github.com/mbillow/localthings/commit/0123abc.diff"),
        (f"{PR_URL}.patch", f"{PR_URL}.patch"),
        ("https://example.com/fix.diff", "https://example.com/fix.diff"),
    ],
)
def test_github_diff_url(url: str, expected: str) -> None:
    assert patchset.github_diff_url(url) == expected


def test_target_sections_drops_other_files() -> None:
    fixture = OWNER_UUID_DIFF.read_text()
    kept, dropped = patchset.target_sections(
        README_SECTION + fixture + README_SECTION, "localthings"
    )
    assert kept == fixture
    assert dropped == ["README.md"]


async def test_add_pasted_diff(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)

    # Pasted without its final newline, as text boxes tend to do.
    await add_set(hass, entry, diff=OWNER_UUID_DIFF.read_text().rstrip("\n"))

    assert "class DeviceUnauthorized" in config_flow_text(config_dir)
    assert state_of(hass, SENSOR).state == "applied"
    folder = config_dir / "patches" / "owner_uuid"
    assert yaml.safe_load((folder / "patch.yaml").read_text()) == {
        "target": "localthings",
        "versions": "==0.41.0",
        "auto_restart": False,
    }
    (subentry,) = entry.subentries.values()
    assert subentry.title == "owner_uuid"


async def test_add_from_github_keeps_only_the_target(
    hass: HomeAssistant, config_dir: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    aioclient_mock.get(PR_DIFF_URL, text=README_SECTION + OWNER_UUID_DIFF.read_text())

    details = await add_set(hass, entry, source_url=PR_URL)

    placeholders = details["description_placeholders"]
    assert isinstance(placeholders, dict)
    assert placeholders["files"] == f"- `{CONFIG_FLOW}`"
    assert placeholders["dropped"] == "- `README.md`"
    folder = config_dir / "patches" / "owner_uuid"
    assert (folder / "patch.diff").read_text() == OWNER_UUID_DIFF.read_text()
    assert yaml.safe_load((folder / "patch.yaml").read_text())["source_url"] == PR_URL
    assert state_of(hass, SENSOR).state == "applied"


async def upload(
    hass_client: ClientSessionGenerator, name: str, content: str, encoding: str = "utf-8"
) -> str:
    """Upload a file the way the frontend's file picker does, returning its id."""
    client = await hass_client()
    form = aiohttp.FormData()
    form.add_field("file", BytesIO(content.encode(encoding)), filename=name)
    response = await client.post("/api/file_upload", data=form)
    assert response.status == 200
    file_id: str = (await response.json())["file_id"]
    return file_id


@pytest.mark.parametrize(
    ("encoding", "newline"),
    [
        ("utf-8", "\n"),
        # What `git diff > fix.patch` writes in Windows PowerShell 5.
        ("utf-16", "\r\n"),
        ("utf-8-sig", "\r\n"),
    ],
)
async def test_add_from_an_uploaded_file(
    hass: HomeAssistant,
    config_dir: Path,
    hass_client: ClientSessionGenerator,
    encoding: str,
    newline: str,
) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    content = OWNER_UUID_DIFF.read_text().replace("\n", newline)
    file_id = await upload(hass_client, "fix.patch", content, encoding)

    await add_set(hass, entry, diff_file=file_id)

    assert "class DeviceUnauthorized" in config_flow_text(config_dir)
    assert state_of(hass, SENSOR).state == "applied"


async def test_a_file_replaces_the_diff_and_clears_the_link(
    hass: HomeAssistant,
    config_dir: Path,
    aioclient_mock: AiohttpClientMocker,
    hass_client: ClientSessionGenerator,
) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    aioclient_mock.get(PR_DIFF_URL, text=OWNER_UUID_DIFF.read_text())
    await add_set(hass, entry, source_url=PR_URL)
    replacement = rename_diff('error_key = "unexpected_response"', 'error_key = "from_file"')
    file_id = await upload(hass_client, "fix.diff", replacement)

    result = await reconfigure(hass, entry, source_url=PR_URL, diff_file=file_id)
    assert result["reason"] == "reconfigure_successful"

    text = config_flow_text(config_dir)
    assert 'error_key = "from_file"' in text
    assert "class DeviceUnauthorized" not in text
    folder = config_dir / "patches" / "owner_uuid"
    assert "source_url" not in yaml.safe_load((folder / "patch.yaml").read_text())


@pytest.mark.parametrize(
    ("source", "error"),
    [
        ({"source_url": PR_URL, "diff": "x"}, {"base": "one_source"}),
        # Refused before the upload is read, so the id needn't exist.
        (
            {"diff": "x", "diff_file": "00000000-0000-0000-0000-000000000000"},
            {"base": "one_source"},
        ),
        ({}, {"base": "no_source"}),
        ({"diff": README_SECTION}, {"base": "no_target_changes"}),
    ],
)
async def test_add_rejects_unusable_sources(
    hass: HomeAssistant, config_dir: Path, source: dict[str, str], error: dict[str, str]
) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_PATCH_SET), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "owner_uuid", "target": "localthings", **source}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == error
    assert not (config_dir / "patches").exists()


async def test_refetch_replaces_the_applied_diff(
    hass: HomeAssistant, config_dir: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    first = rename_diff('error_key = "unexpected_response"', 'error_key = "first"')
    aioclient_mock.get(PR_DIFF_URL, text=first)
    await add_set(hass, entry, source_url=PR_URL)
    assert 'error_key = "first"' in config_flow_text(config_dir)

    # The pull request changed upstream. Saving without asking for a refetch keeps the old diff.
    aioclient_mock.clear_requests()
    second = rename_diff('error_key = "unexpected_response"', 'error_key = "second"')
    aioclient_mock.get(PR_DIFF_URL, text=second)
    (subentry,) = entry.subentries.values()

    async def reconfigure(refetch: bool) -> None:
        result = await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                "source_url": PR_URL,
                "refetch": refetch,
                "versions": "==0.41.0",
                "auto_restart": False,
            },
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()

    await reconfigure(refetch=False)
    assert aioclient_mock.call_count == 0
    assert 'error_key = "first"' in config_flow_text(config_dir)

    await reconfigure(refetch=True)
    assert aioclient_mock.call_count == 1
    text = config_flow_text(config_dir)
    assert 'error_key = "second"' in text
    assert 'error_key = "first"' not in text
    assert state_of(hass, SENSOR).state == "applied"


async def test_removing_the_subentry_reverts_and_deletes(
    hass: HomeAssistant, config_dir: Path
) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    await add_set(hass, entry, diff=OWNER_UUID_DIFF.read_text())
    (subentry_id,) = entry.subentries

    assert hass.config_entries.async_remove_subentry(entry, subentry_id)
    await hass.async_block_till_done()

    assert config_flow_text(config_dir) == ORIGINAL
    assert not (config_dir / "patches" / "owner_uuid").exists()
    assert not (config_dir / ".storage" / DOMAIN / "owner_uuid").exists()
    assert hass.states.get(SENSOR) is None


async def test_subentry_removed_while_unloaded_is_cleaned_up_on_setup(
    hass: HomeAssistant, config_dir: Path
) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    await add_set(hass, entry, diff=OWNER_UUID_DIFF.read_text())
    (subentry_id,) = entry.subentries
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    hass.config_entries.async_remove_subentry(entry, subentry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert config_flow_text(config_dir) == ORIGINAL
    assert not (config_dir / "patches" / "owner_uuid").exists()


async def reconfigure(
    hass: HomeAssistant, entry: MockConfigEntry, **changes: object
) -> dict[str, object]:
    (subentry_id,) = entry.subentries
    result = await entry.start_subentry_reconfigure_flow(hass, subentry_id)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"versions": "==0.41.0", "auto_restart": False, **changes}
    )
    await hass.async_block_till_done()
    return dict(result)


async def test_replacement_that_does_not_apply_changes_nothing(
    hass: HomeAssistant, config_dir: Path
) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    await add_set(hass, entry, diff=OWNER_UUID_DIFF.read_text())
    before = config_flow_text(config_dir)
    # Written against text the installed release doesn't have.
    broken = rename_diff('error_key = "unexpected_response"', 'error_key = "x"').replace(
        " class UnexpectedResponse", " class SomethingElse"
    )

    result = await reconfigure(hass, entry, diff=broken)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "does_not_apply"}
    assert config_flow_text(config_dir) == before
    assert state_of(hass, SENSOR).state == "applied"


async def test_editing_settings_keeps_a_revert(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    await add_set(hass, entry, diff=OWNER_UUID_DIFF.read_text())
    await hass.services.async_call(DOMAIN, "revert", {"name": "owner_uuid"}, blocking=True)
    assert config_flow_text(config_dir) == ORIGINAL

    result = await reconfigure(hass, entry, description="still reverted")

    assert result["reason"] == "reconfigure_successful"
    assert config_flow_text(config_dir) == ORIGINAL
    assert state_of(hass, SENSOR).attributes["description"] == "still reverted"


async def test_deleting_the_integration_leaves_ui_sets_alone(
    hass: HomeAssistant, config_dir: Path
) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    await add_set(hass, entry, diff=OWNER_UUID_DIFF.read_text())
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    await setup_entry(hass)

    assert (config_dir / "patches" / "owner_uuid" / "patch.yaml").exists()
    assert "class DeviceUnauthorized" in config_flow_text(config_dir)


async def test_refetching_an_unchanged_diff_leaves_the_files_alone(
    hass: HomeAssistant, config_dir: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    aioclient_mock.get(PR_DIFF_URL, text=OWNER_UUID_DIFF.read_text())
    await add_set(hass, entry, source_url=PR_URL)
    logbook = async_capture_events(hass, "logbook_entry")

    result = await reconfigure(hass, entry, source_url=PR_URL, refetch=True)

    assert result["reason"] == "reconfigure_successful"
    assert aioclient_mock.call_count == 2
    # Neither reverted nor re-applied, so nothing asks for a restart.
    assert logbook == []


async def test_empty_versions_are_refused(hass: HomeAssistant, config_dir: Path) -> None:
    install_localthings(config_dir)
    entry = await setup_entry(hass)
    await add_set(hass, entry, diff=OWNER_UUID_DIFF.read_text())

    result = await reconfigure(hass, entry, versions=" ")

    assert result["errors"] == {"versions": "invalid_versions"}
