"""Services for running, reading and editing patch sets."""

from pathlib import Path
from types import MappingProxyType
from typing import NoReturn

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_DESCRIPTION, CONF_ENABLED, CONF_NAME, CONF_TARGET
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
_NAME = probatio.All(cv.string, str.strip)
_ONE_SCHEMA = probatio.Schema({probatio.Required(ATTR_NAME): _NAME})
_SETTINGS = {
    probatio.Optional(CONF_DIFF): cv.string,
    probatio.Optional(CONF_SOURCE_URL): cv.string,
    probatio.Optional(CONF_VERSIONS): cv.string,
    probatio.Optional(CONF_DESCRIPTION): cv.string,
    probatio.Optional(CONF_AUTO_RESTART): cv.boolean,
}
_CREATE_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_NAME): _NAME,
        probatio.Required(CONF_TARGET): cv.string,
        **_SETTINGS,
    }
)
_UPDATE_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_NAME): _NAME,
        probatio.Optional(CONF_ENABLED): cv.boolean,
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


def _require_ui_set(manager: PatchManager, name: str) -> None:
    _require_known(manager, [name])
    if manager.ui_subentry(name) is None:
        _refuse_hand_set(name)


def _refuse_hand_set(name: str) -> NoReturn:
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="edited_by_hand",
        translation_placeholders={"name": name},
    )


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
    texts = await call.hass.async_add_executor_job(_read_diffs, ps.folder)
    return {
        "name": name,
        **manager.describe(name),
        "source_url": ps.config.source_url if ps.config else None,
        "load_error": ps.error,
        # Sets written by hand are edited in their folder; the edit services refuse them.
        "editable": manager.ui_subentry(name) is not None,
        "diff_text": texts,
    }


async def _create(call: ServiceCall) -> ServiceResponse:
    hass = call.hass
    manager = _manager(hass)
    name: str = call.data[ATTR_NAME]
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
    versions = call.data.get(CONF_VERSIONS) or editing.default_versions(installed[target])
    if not versions:
        raise EditError("versions_required", CONF_VERSIONS, target)
    url = call.data.get(CONF_SOURCE_URL, "").strip() or None
    prepared = await editing.async_load_diff(
        hass, target, url=url, pasted=_pasted(call.data.get(CONF_DIFF, ""))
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

    prepared, source_url = await editing.async_load_replacement(
        hass,
        current,
        # Unlike the form, a service call leaves out a link it isn't changing; an empty one
        # clears it.
        url=(
            call.data[CONF_SOURCE_URL].strip()
            if CONF_SOURCE_URL in call.data
            else current.source_url or ""
        ),
        refetch=call.data.get(CONF_REFETCH, False),
        pasted=_pasted(call.data.get(CONF_DIFF, "")),
    )
    updates: dict[str, object | None] = {CONF_SOURCE_URL: source_url}
    if CONF_VERSIONS in call.data:
        updates[CONF_VERSIONS] = call.data[CONF_VERSIONS].strip()
    if CONF_DESCRIPTION in call.data:
        updates[CONF_DESCRIPTION] = call.data[CONF_DESCRIPTION].strip() or None
    if CONF_ENABLED in call.data:
        updates[CONF_ENABLED] = call.data[CONF_ENABLED]
    if CONF_AUTO_RESTART in call.data:
        updates[CONF_AUTO_RESTART] = call.data[CONF_AUTO_RESTART]
    await editing.async_save(manager, name, updates, prepared.text if prepared else None)
    dropped: list[JsonValueType] = list(prepared.dropped) if prepared else []
    return {"sets": {name: manager.describe(name)}, "dropped": dropped}


async def _remove(call: ServiceCall) -> None:
    manager = _manager(call.hass)
    name: str = call.data[ATTR_NAME]
    # Not _require_ui_set: a set whose folder was deleted by hand can still be removed.
    if manager.ui_subentry(name) is None:
        _require_known(manager, [name])
        _refuse_hand_set(name)
    await manager.async_remove_ui_set(name)


def _pasted(text: str) -> str:
    return text if text.strip() else ""


def _read_diffs(folder: Path) -> JsonObjectType:
    # Every file, not just the ones that loaded: a broken diff is the one worth reading.
    # Responses must be valid UTF-8, so bytes that aren't come back as U+FFFD.
    return {
        path.name: path.read_bytes().decode("utf-8", "replace")
        for path in sorted(folder.glob("*.diff"))
        if path.is_file()
    }
