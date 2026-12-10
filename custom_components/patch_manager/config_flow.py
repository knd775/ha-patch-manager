"""Config flow for Patch Manager, plus the subentry flow that adds patch sets from the UI."""

import codecs
from dataclasses import dataclass
from typing import Any

import aiohttp
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_DESCRIPTION, CONF_NAME, CONF_TARGET
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    BooleanSelector,
    FileSelector,
    FileSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import probatio

from . import patchset
from .const import (
    CONF_AUTO_RESTART,
    CONF_DIFF,
    CONF_DIFF_FILE,
    CONF_REFETCH,
    CONF_SOURCE_URL,
    CONF_VERSIONS,
    DOMAIN,
    FETCH_MAX_BYTES,
    FETCH_TIMEOUT,
    PATCHES_FOLDER,
    SUBENTRY_PATCH_SET,
)
from .diff import DiffError
from .manager import DiffDoesNotApply, NameTaken, PatchManager, any_exists, async_download
from .patchset import PreparedDiff


class PatchManagerConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="Patch Manager", data={})
        return self.async_show_form(step_id="user")

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_PATCH_SET: PatchSetSubentryFlow}


class _FormError(Exception):
    """A form error: `key` names the translated message, `str(err)` fills its {detail}."""

    def __init__(self, key: str, field: str = "base", detail: str = "") -> None:
        super().__init__(detail)
        self.key = key
        self.field = field


_MULTILINE = TextSelector(TextSelectorConfig(multiline=True))
_URL = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
# Extensions as well as types: browsers report .patch files as application/octet-stream.
_DIFF_FILE = FileSelector(
    FileSelectorConfig(accept=".diff,.patch,.txt,text/plain,text/x-diff,text/x-patch")
)
_DETAILS_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_VERSIONS): TextSelector(),
        probatio.Optional(CONF_DESCRIPTION): TextSelector(),
        probatio.Optional(CONF_AUTO_RESTART, default=False): BooleanSelector(),
    }
)


class PatchSetSubentryFlow(ConfigSubentryFlow):
    """Adds a patch set, or edits and refetches one, by writing its folder under /config."""

    def __init__(self) -> None:
        self._name = ""
        self._target = ""
        self._installed: str | None = None
        self._source_url: str | None = None
        self._prepared: PreparedDiff | None = None

    def _manager(self) -> PatchManager | None:
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED:
            return None
        manager: PatchManager = entry.runtime_data
        return manager

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if (manager := self._manager()) is None:
            return self.async_abort(reason="not_loaded")
        integrations = await self.hass.async_add_executor_job(
            patchset.installed_integrations, manager.config_dir
        )
        if not integrations:
            return self.async_abort(reason="no_integrations")

        errors: dict[str, str] = {}
        detail = ""
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            target = user_input[CONF_TARGET]
            url = user_input.get(CONF_SOURCE_URL, "").strip()
            try:
                if not patchset.valid_name(name):
                    raise _FormError("invalid_name", CONF_NAME)
                taken = {sub.unique_id for sub in self._get_entry().subentries.values()}
                if (
                    name in manager.sets
                    or name in taken
                    or await self.hass.async_add_executor_job(
                        any_exists, manager.patches_dir / name, manager.backup_root / name
                    )
                ):
                    raise _FormError("name_exists", CONF_NAME)
                self._prepared = await self._async_prepare(
                    target, url or None, _Local.from_input(user_input)
                )
            except _FormError as err:
                errors[err.field] = err.key
                detail = str(err)
            else:
                self._name = name
                self._target = target
                self._source_url = url or None
                self._installed = next(v for d, _, v in integrations if d == target)
                return await self.async_step_details()
            finally:
                await self._async_discard_upload(user_input)

        schema = probatio.Schema(
            {
                probatio.Required(CONF_NAME): TextSelector(),
                probatio.Required(CONF_TARGET): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=domain, label=f"{label} ({domain})")
                            for domain, label, _ in integrations
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                probatio.Optional(CONF_SOURCE_URL): _URL,
                probatio.Optional(CONF_DIFF): _MULTILINE,
                probatio.Optional(CONF_DIFF_FILE): _DIFF_FILE,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, _without_file(user_input)),
            errors=errors,
            description_placeholders={"detail": detail, "folder": PATCHES_FOLDER},
        )

    async def async_step_details(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if (manager := self._manager()) is None:
            return self.async_abort(reason="not_loaded")
        assert self._prepared is not None
        errors: dict[str, str] = {}
        detail = ""
        if user_input is not None:
            try:
                await _async_save(
                    manager,
                    self._name,
                    {CONF_TARGET: self._target, **_settings(user_input, self._source_url)},
                    self._prepared.text,
                    new=True,
                )
            except _FormError as err:
                errors[err.field] = err.key
                detail = str(err)
            else:
                return self.async_create_entry(
                    title=self._name, data={CONF_NAME: self._name}, unique_id=self._name
                )

        suggested = user_input or {CONF_VERSIONS: f"=={self._installed}" if self._installed else ""}
        return self.async_show_form(
            step_id="details",
            data_schema=self.add_suggested_values_to_schema(_DETAILS_SCHEMA, suggested),
            errors=errors,
            description_placeholders={
                "files": _bullets(self._prepared.files),
                "dropped": _bullets(self._prepared.dropped) or "none",
                "detail": detail,
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if (manager := self._manager()) is None:
            return self.async_abort(reason="not_loaded")
        subentry = self._get_reconfigure_subentry()
        name = subentry.data[CONF_NAME]
        patch_set = manager.sets.get(name)
        if patch_set is None or patch_set.config is None:
            return self.async_abort(
                reason="set_unreadable",
                description_placeholders={
                    "name": name,
                    "detail": (patch_set.error or "") if patch_set else "its folder is missing",
                },
            )
        current = patch_set.config

        errors: dict[str, str] = {}
        detail = ""
        if user_input is not None:
            url = user_input.get(CONF_SOURCE_URL, "").strip()
            local = _Local.from_input(user_input)
            # The link is only fetched on request; changing it counts as a request.
            refetch = user_input.get(CONF_REFETCH, False) or (url and url != current.source_url)
            try:
                if refetch and not url:
                    raise _FormError("no_url", CONF_SOURCE_URL)
                diff = None
                if refetch or local:
                    prepared = await self._async_prepare(
                        current.target, url if refetch else None, local
                    )
                    diff = prepared.text
                # A pasted or uploaded diff no longer matches the link, and refetching
                # would discard it.
                source_url = None if local else url or None
                await _async_save(manager, name, _settings(user_input, source_url), diff)
            except _FormError as err:
                errors[err.field] = err.key
                detail = str(err)
            else:
                return self.async_update_and_abort(self._get_entry(), subentry)
            finally:
                await self._async_discard_upload(user_input)

        suggested = _without_file(user_input) or {
            CONF_SOURCE_URL: current.source_url or "",
            CONF_VERSIONS: str(current.versions),
            CONF_DESCRIPTION: current.description,
            CONF_AUTO_RESTART: current.auto_restart,
        }
        schema = probatio.Schema(
            {
                probatio.Optional(CONF_SOURCE_URL): _URL,
                probatio.Optional(CONF_REFETCH, default=False): BooleanSelector(),
                probatio.Optional(CONF_DIFF): _MULTILINE,
                probatio.Optional(CONF_DIFF_FILE): _DIFF_FILE,
                **_DETAILS_SCHEMA.schema,
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders={
                "name": name,
                "target": current.target,
                "detail": detail,
            },
        )

    async def _async_discard_upload(self, user_input: dict[str, Any]) -> None:
        """Delete an upload the submit didn't read, since a form shown again asks for it again."""
        if file_id := user_input.get(CONF_DIFF_FILE):
            await self.hass.async_add_executor_job(_discard_upload, self.hass, file_id)

    async def _async_prepare(
        self, target: str, fetch_url: str | None, local: _Local
    ) -> PreparedDiff:
        """Fetch `fetch_url` or take the pasted or uploaded diff, keeping the parts for `target`."""
        if (bool(fetch_url) + bool(local.pasted) + bool(local.file_id)) > 1:
            raise _FormError("one_source")
        if fetch_url:
            text = await _async_fetch(self.hass, fetch_url)
        elif local.pasted:
            text = local.pasted
        elif local.file_id:
            text = await self.hass.async_add_executor_job(_read_upload, self.hass, local.file_id)
        else:
            raise _FormError("no_source")
        try:
            return await self.hass.async_add_executor_job(patchset.prepare_diff, text, target)
        except patchset.NothingForTarget as err:
            raise _FormError("no_target_changes", detail=f"custom_components/{target}/") from err
        except (DiffError, patchset.PathRefused) as err:
            raise _FormError("invalid_diff", detail=str(err)) from err


@dataclass(frozen=True)
class _Local:
    """A diff given in the form itself: pasted text or an uploaded file."""

    pasted: str
    file_id: str

    @classmethod
    def from_input(cls, user_input: dict[str, Any]) -> _Local:
        pasted = user_input.get(CONF_DIFF, "")
        return cls(pasted if pasted.strip() else "", user_input.get(CONF_DIFF_FILE, ""))

    def __bool__(self) -> bool:
        return bool(self.pasted or self.file_id)


def _without_file(user_input: dict[str, Any] | None) -> dict[str, Any]:
    # Reading an upload deletes it, so a form shown again needs the file chosen again.
    return {k: v for k, v in (user_input or {}).items() if k != CONF_DIFF_FILE}


def _read_upload(hass: HomeAssistant, file_id: str) -> str:
    try:
        with process_uploaded_file(hass, file_id) as path, path.open("rb") as handle:
            # Twice the limit, for UTF-16; checked on the text below.
            data = handle.read(2 * FETCH_MAX_BYTES + 1)
    except (ValueError, OSError) as err:
        raise _FormError("cannot_read_file", CONF_DIFF_FILE, str(err)) from err
    utf16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    if len(data) > (2 if utf16 else 1) * FETCH_MAX_BYTES:
        raise _FormError(
            "cannot_read_file", CONF_DIFF_FILE, f"larger than {FETCH_MAX_BYTES // (1024 * 1024)} MB"
        )
    # Windows PowerShell 5 writes `git diff > fix.patch` as UTF-16 with CRLF endings.
    if utf16:
        text = data.decode("utf-16", "replace")
    else:
        text = patchset.decode_diff(data.removeprefix(codecs.BOM_UTF8))
    # git writes its own header lines with LF, so CRLF on every line means the whole file
    # was converted, not that the patched files use CRLF.
    if text.count("\n") == text.count("\r\n"):
        text = text.replace("\r\n", "\n")
    return text


def _discard_upload(hass: HomeAssistant, file_id: str) -> None:
    try:
        with process_uploaded_file(hass, file_id):
            pass
    except ValueError, OSError:
        pass  # Already read or never existed; otherwise file_upload clears it on stop.


def _settings(user_input: dict[str, Any], source_url: str | None) -> dict[str, object | None]:
    """The patch.yaml keys the forms edit. None removes a key."""
    return {
        CONF_VERSIONS: user_input.get(CONF_VERSIONS, "").strip(),
        CONF_DESCRIPTION: user_input.get(CONF_DESCRIPTION, "").strip() or None,
        CONF_AUTO_RESTART: bool(user_input.get(CONF_AUTO_RESTART, False)),
        CONF_SOURCE_URL: source_url,
    }


async def _async_save(
    manager: PatchManager,
    name: str,
    updates: dict[str, object | None],
    diff: str | None,
    *,
    new: bool = False,
) -> None:
    versions = updates[CONF_VERSIONS]
    if not isinstance(versions, str) or not patchset.valid_versions(versions):
        raise _FormError("invalid_versions", CONF_VERSIONS)
    try:
        await manager.async_save_set(name, updates, diff, new=new)
    except NameTaken as err:
        raise _FormError("name_exists") from err
    except DiffDoesNotApply as err:
        raise _FormError("does_not_apply", detail=str(err)) from err
    except HomeAssistantError as err:
        raise _FormError("save_failed", detail=str(err)) from err


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- `{item}`" for item in items)


async def _async_fetch(hass: HomeAssistant, url: str) -> str:
    if not url.startswith(("https://", "http://")):
        raise _FormError("cannot_fetch", CONF_SOURCE_URL, "only http and https links work")
    try:
        data = await async_download(
            hass, patchset.github_diff_url(url), max_bytes=FETCH_MAX_BYTES, seconds=FETCH_TIMEOUT
        )
    except (aiohttp.ClientError, TimeoutError, patchset.PatchSetError) as err:
        raise _FormError("cannot_fetch", CONF_SOURCE_URL, str(err) or type(err).__name__) from err
    return patchset.decode_diff(data)
