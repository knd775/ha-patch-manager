"""Config flow for Patch Manager, plus the subentry flow that adds patch sets from the UI."""

from dataclasses import dataclass
from typing import Any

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

from . import editing, patchset
from .const import (
    CONF_AUTO_RESTART,
    CONF_DIFF,
    CONF_DIFF_FILE,
    CONF_REFETCH,
    CONF_SOURCE_URL,
    CONF_VERSIONS,
    DOMAIN,
    PATCHES_FOLDER,
    SUBENTRY_PATCH_SET,
)
from .editing import EditError
from .manager import PatchManager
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
                await editing.async_check_new_name(manager, name)
                self._prepared = await _Local.from_input(user_input).async_load(
                    self.hass, target, url or None
                )
            except EditError as err:
                errors[err.field] = err.key
                detail = err.detail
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
                await editing.async_save(
                    manager,
                    self._name,
                    {CONF_TARGET: self._target, **_settings(user_input, self._source_url)},
                    self._prepared.text,
                    new=True,
                )
            except EditError as err:
                errors[err.field] = err.key
                detail = err.detail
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
                    raise EditError("no_url", CONF_SOURCE_URL)
                diff = None
                if refetch or local:
                    prepared = await local.async_load(
                        self.hass, current.target, url if refetch else None
                    )
                    diff = prepared.text
                # A pasted or uploaded diff no longer matches the link, and refetching
                # would discard it.
                source_url = None if local else url or None
                await editing.async_save(manager, name, _settings(user_input, source_url), diff)
            except EditError as err:
                errors[err.field] = err.key
                detail = err.detail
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
            await self.hass.async_add_executor_job(editing.discard_upload, self.hass, file_id)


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

    async def async_load(
        self, hass: HomeAssistant, target: str, fetch_url: str | None
    ) -> PreparedDiff:
        return await editing.async_load_diff(
            hass, target, url=fetch_url, pasted=self.pasted, file_id=self.file_id
        )


def _without_file(user_input: dict[str, Any] | None) -> dict[str, Any]:
    # Reading an upload deletes it, so a form shown again needs the file chosen again.
    return {k: v for k, v in (user_input or {}).items() if k != CONF_DIFF_FILE}


def _settings(user_input: dict[str, Any], source_url: str | None) -> dict[str, object | None]:
    """The patch.yaml keys the forms edit. None removes a key."""
    return {
        CONF_VERSIONS: user_input.get(CONF_VERSIONS, "").strip(),
        CONF_DESCRIPTION: user_input.get(CONF_DESCRIPTION, "").strip() or None,
        CONF_AUTO_RESTART: bool(user_input.get(CONF_AUTO_RESTART, False)),
        CONF_SOURCE_URL: source_url,
    }


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- `{item}`" for item in items)
