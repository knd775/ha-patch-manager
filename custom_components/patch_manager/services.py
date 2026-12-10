"""Services for running, reading and editing patch sets."""

from pathlib import Path
from types import MappingProxyType

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_DESCRIPTION, CONF_NAME, CONF_TARGET
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util.json import JsonObjectType, JsonValueType
import probatio

from . import editing, patchset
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
    SERVICE_RELOAD,
    SERVICE_REMOVE,
    SERVICE_REVERT,
    SERVICE_UPDATE,
    SUBENTRY_PATCH_SET,
)
from .editing import EditError
from .manager import PatchManager

_NAMES_SCHEMA = probatio.Schema(
    {probatio.Optional(ATTR_NAME): probatio.All(cv.ensure_list, [cv.string])}
)
_ONE_SCHEMA = probatio.Schema({probatio.Required(ATTR_NAME): cv.string})
_SETTINGS = {
    probatio.Optional(CONF_DIFF): cv.string,
    probatio.Optional(CONF_SOURCE_URL): cv.string,
    probatio.Optional(CONF_VERSIONS): cv.string,
    probatio.Optional(CONF_DESCRIPTION): cv.string,
    probatio.Optional(CONF_AUTO_RESTART): cv.boolean,
}
_CREATE_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_NAME): cv.string,
        probatio.Required(CONF_TARGET): cv.string,
        **_SETTINGS,
    }
)
_UPDATE_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_NAME): cv.string,
        probatio.Optional(CONF_REFETCH): cv.boolean,
        **_SETTINGS,
    }
)


@callback
def async_register_services(hass: HomeAssistant) -> None:
    # Admin only: these rewrite integration code and can restart Home Assistant.
    for name, handler, schema, response in (
        (SERVICE_CHECK, _check, _NAMES_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_APPLY, _apply, _NAMES_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_REVERT, _revert, _NAMES_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_RELOAD, _reload, probatio.Schema({}), SupportsResponse.NONE),
        (SERVICE_GET, _get, _ONE_SCHEMA, SupportsResponse.ONLY),
        (SERVICE_CREATE, _create, _CREATE_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_UPDATE, _update, _UPDATE_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_REMOVE, _remove, _ONE_SCHEMA, SupportsResponse.NONE),
    ):
        async_register_admin_service(
            hass, DOMAIN, name, handler, schema=schema, supports_response=response
        )


def _manager(hass: HomeAssistant) -> PatchManager:
    entries: list[ConfigEntry[PatchManager]] = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")
    return entries[0].runtime_data


def _manager_and_names(call: ServiceCall) -> tuple[PatchManager, list[str] | None]:
    manager = _manager(call.hass)
    names: list[str] | None = call.data.get(ATTR_NAME)
    if names is not None:
        _require_known(manager, names)
    return manager, names


def _require_known(manager: PatchManager, names: list[str]) -> None:
    if unknown := sorted(set(names) - set(manager.sets)):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_patch_set",
            translation_placeholders={"names": ", ".join(unknown)},
        )


def _require_ui_set(manager: PatchManager, name: str) -> ConfigSubentry:
    _require_known(manager, [name])
    if (subentry := editing.ui_subentry(manager, name)) is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="edited_by_hand",
            translation_placeholders={"name": name},
        )
    return subentry


async def _check(call: ServiceCall) -> ServiceResponse:
    manager, names = _manager_and_names(call)
    async with manager.edit_lock:
        return {"sets": await manager.async_check(names)}


async def _apply(call: ServiceCall) -> ServiceResponse:
    manager, names = _manager_and_names(call)
    async with manager.edit_lock:
        return {"sets": await manager.async_apply(names)}


async def _revert(call: ServiceCall) -> ServiceResponse:
    manager, names = _manager_and_names(call)
    async with manager.edit_lock:
        return {"sets": await manager.async_revert(names)}


async def _reload(call: ServiceCall) -> None:
    manager = _manager(call.hass)
    async with manager.edit_lock:
        await manager.async_reload()


async def _get(call: ServiceCall) -> ServiceResponse:
    manager = _manager(call.hass)
    name: str = call.data[ATTR_NAME]
    _require_known(manager, [name])
    ps = manager.sets[name]
    texts = await call.hass.async_add_executor_job(
        _read_diffs, ps.folder, [diff.name for diff in ps.diffs]
    )
    return {
        "name": name,
        **manager.describe(name),
        "source_url": ps.config.source_url if ps.config else None,
        "load_error": ps.error,
        # Sets written by hand are edited in their folder; the edit services refuse them.
        "editable": editing.ui_subentry(manager, name) is not None,
        "diff_text": texts,
    }


async def _create(call: ServiceCall) -> ServiceResponse:
    hass = call.hass
    manager = _manager(hass)
    name: str = call.data[ATTR_NAME].strip()
    target: str = call.data[CONF_TARGET]
    await editing.async_check_new_name(manager, name)
    installed = {
        domain: version
        for domain, _, version in await hass.async_add_executor_job(
            patchset.installed_integrations, manager.config_dir
        )
    }
    if target not in installed:
        raise EditError("unknown_target", CONF_TARGET, target)
    url = call.data.get(CONF_SOURCE_URL, "").strip() or None
    prepared = await editing.async_load_diff(
        hass, target, url=url, pasted=_pasted(call.data.get(CONF_DIFF, ""))
    )
    versions = call.data.get(CONF_VERSIONS) or (
        f"=={installed[target]}" if installed[target] else ""
    )
    await editing.async_save(
        manager,
        name,
        {
            CONF_TARGET: target,
            CONF_VERSIONS: versions.strip(),
            CONF_DESCRIPTION: call.data.get(CONF_DESCRIPTION, "").strip() or None,
            CONF_AUTO_RESTART: call.data.get(CONF_AUTO_RESTART, False),
            CONF_SOURCE_URL: url,
        },
        prepared.text,
        new=True,
    )
    # The same record the add form makes, so the set shows in the UI and can be edited there.
    hass.config_entries.async_add_subentry(
        manager.entry,
        ConfigSubentry(
            data=MappingProxyType({CONF_NAME: name}),
            subentry_type=SUBENTRY_PATCH_SET,
            title=name,
            unique_id=name,
        ),
    )
    dropped: list[JsonValueType] = list(prepared.dropped)
    return {"sets": {name: manager.describe(name)}, "dropped": dropped}


async def _update(call: ServiceCall) -> ServiceResponse:
    hass = call.hass
    manager = _manager(hass)
    name: str = call.data[ATTR_NAME]
    _require_ui_set(manager, name)
    current = manager.sets[name].config
    if current is None:
        raise EditError("unreadable", detail=manager.sets[name].error or "")

    pasted = _pasted(call.data.get(CONF_DIFF, ""))
    url = call.data.get(CONF_SOURCE_URL, "").strip()
    updates: dict[str, object | None] = {}
    diff = None
    dropped: list[JsonValueType] = []
    prepared = None
    if pasted:
        prepared = await editing.async_load_diff(hass, current.target, url=url, pasted=pasted)
        # A pasted diff no longer matches the link, and refetching would discard it.
        updates[CONF_SOURCE_URL] = None
    elif url or call.data.get(CONF_REFETCH):
        if not (source := url or current.source_url):
            raise EditError("no_url", CONF_SOURCE_URL)
        prepared = await editing.async_load_diff(hass, current.target, url=source)
        updates[CONF_SOURCE_URL] = source
    if prepared is not None:
        diff = prepared.text
        dropped = list(prepared.dropped)
    if CONF_VERSIONS in call.data:
        updates[CONF_VERSIONS] = call.data[CONF_VERSIONS].strip()
    if CONF_DESCRIPTION in call.data:
        updates[CONF_DESCRIPTION] = call.data[CONF_DESCRIPTION].strip() or None
    if CONF_AUTO_RESTART in call.data:
        updates[CONF_AUTO_RESTART] = call.data[CONF_AUTO_RESTART]
    await editing.async_save(manager, name, updates, diff)
    return {"sets": {name: manager.describe(name)}, "dropped": dropped}


async def _remove(call: ServiceCall) -> None:
    manager = _manager(call.hass)
    name: str = call.data[ATTR_NAME]
    subentry = _require_ui_set(manager, name)
    async with manager.edit_lock:
        # Before the subentry goes, so a set that can't be reverted is reported, not just
        # logged the way removing it from the UI does.
        await manager.async_remove_set(name)
    call.hass.config_entries.async_remove_subentry(manager.entry, subentry.subentry_id)


def _pasted(text: str) -> str:
    return text if text.strip() else ""


def _read_diffs(folder: Path, names: list[str]) -> JsonObjectType:
    return {name: patchset.decode_diff((folder / name).read_bytes()) for name in names}
