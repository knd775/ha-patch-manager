"""Runs patch sets inside Home Assistant: triggers, status, repairs, restarts."""

import asyncio
from collections.abc import Callable, Coroutine, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
import logging
from pathlib import Path
import re
import sys
from typing import Any, TypedDict
from urllib.parse import quote

import aiohttp
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_ENABLED, CONF_NAME, EVENT_LOGBOOK_ENTRY
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JsonObjectType

from . import patchset
from .const import (
    DOMAIN,
    ISSUE_FAILED,
    ISSUE_RESTART_LOOP,
    ISSUE_RESTART_REQUIRED,
    ISSUE_VERSION_MISMATCH,
    ISSUE_WILL_BREAK,
    ISSUES,
    MARKETPLACE_DOMAIN,
    PATCHES_FOLDER,
    PREFLIGHT_MAX_BYTES,
    PREFLIGHT_TIMEOUT,
    PREFLIGHT_UNKNOWN,
    PREFLIGHT_WILL_APPLY,
    PREFLIGHT_WILL_BREAK,
    SIGNAL_SETS_CHANGED,
    SIGNAL_STATUS_UPDATED,
    STATE_APPLIED,
    STATE_DISABLED,
    STATE_FAILED,
    STATE_PENDING,
    STATE_VERSION_MISMATCH,
    STATE_WILL_BREAK,
    STORAGE_KEY,
    STORAGE_VERSION,
    SUBENTRY_PATCH_SET,
    UPDATE_POLL_INTERVAL,
    UPDATE_SETTLE_TIMEOUT,
)
from .diff import DiffError
from .patchset import Failure, PatchSet, PatchSetError, Workspace, parse_version

_LOGGER = logging.getLogger(__name__)

# hass.data outlives a config entry reload but not a Home Assistant restart, which makes it
# the right scope for anything that should last exactly one boot.
BOOT_KEY = f"{DOMAIN}_boot"

# The Marketplace's release_url is .../releases/tag/<version>, or the bare repository URL
# for repositories without releases.
_RELEASE_URL = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?:[/?#]|$)"
)

# Values in _Boot.restarts. A "scheduled" set is covered by a restart already requested.
_SCHEDULED = "scheduled"


@dataclass
class _Boot:
    issues_cleared: bool = False
    restart_requested: bool = False
    # set name -> _SCHEDULED, ISSUE_RESTART_REQUIRED or ISSUE_RESTART_LOOP
    restarts: dict[str, str] = field(default_factory=dict)


@dataclass
class Preflight:
    version: str
    result: str
    fingerprint: str
    message: str | None = None
    failure: Failure | None = None


@dataclass
class SetStatus:
    state: str = STATE_PENDING
    target_version: str | None = None
    message: str | None = None
    failure: Failure | None = None
    last_run: datetime | None = None
    last_action: str | None = None
    update_entity: str | None = None
    preflight: Preflight | None = None

    @property
    def active_preflight(self) -> Preflight | None:
        """The pre-flight result, until the version it tested is the one installed."""
        if self.preflight and not same_version(self.preflight.version, self.target_version):
            return self.preflight
        return None

    @property
    def display_state(self) -> str:
        preflight = self.active_preflight
        if preflight and preflight.result == PREFLIGHT_WILL_BREAK:
            return STATE_WILL_BREAK
        return self.state


class _StoredData(TypedDict):
    auto_restart: dict[str, str]
    reverted: dict[str, str | None]
    managed: list[str]


@dataclass
class _Stored:
    # set name -> fingerprint of the apply that last triggered an automatic restart
    auto_restart: dict[str, str] = field(default_factory=dict)
    # set name -> target version it was reverted on; automatic applies skip it until then
    reverted: dict[str, str | None] = field(default_factory=dict)
    # Names of the sets added from the UI. Kept here so a subentry removed while the
    # integration wasn't loaded is still cleaned up on the next start.
    managed: list[str] = field(default_factory=list)

    @classmethod
    def from_storage(cls, data: Mapping[str, object]) -> _Stored:
        """Keep only well-formed entries; the file is plain JSON anyone could have edited."""
        auto_restart = data.get("auto_restart")
        reverted = data.get("reverted")
        managed = data.get("managed")
        return cls(
            auto_restart={
                k: v
                for k, v in (auto_restart.items() if isinstance(auto_restart, dict) else [])
                if isinstance(k, str) and isinstance(v, str)
            },
            reverted={
                k: v
                for k, v in (reverted.items() if isinstance(reverted, dict) else [])
                if isinstance(k, str) and (v is None or isinstance(v, str))
            },
            managed=[n for n in managed if isinstance(n, str)] if isinstance(managed, list) else [],
        )

    def to_storage(self) -> _StoredData:
        return {
            "auto_restart": dict(self.auto_restart),
            "reverted": dict(self.reverted),
            "managed": list(self.managed),
        }


class DiffDoesNotApply(HomeAssistantError):
    """A replacement diff failed its dry run, so nothing was changed."""


class NameTaken(HomeAssistantError):
    """A new set's name is already used by a set or a leftover backup."""


class PatchManager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.config_dir = Path(hass.config.config_dir)
        self.patches_dir = self.config_dir / PATCHES_FOLDER
        self.backup_root = self.config_dir / ".storage" / DOMAIN
        self.sets: dict[str, PatchSet] = {}
        self.status: dict[str, SetStatus] = {}
        self._boot: _Boot = hass.data.setdefault(BOOT_KEY, _Boot())
        self._lock = asyncio.Lock()
        # Serialises editing sets from the UI and the services. An edit spans several steps
        # that each take `_lock`, and a service call between them could undo a revert.
        self.edit_lock = asyncio.Lock()
        self._store: Store[_StoredData] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._stored = _Stored()
        self._dirty = False
        # update entity id -> names of the sets that target it
        self._watched: dict[str, list[str]] = {}
        self._unsub_tracking: CALLBACK_TYPE | None = None

    async def async_setup(self) -> None:
        if data := await self._store.async_load():
            self._stored = _Stored.from_storage(data)
        if not self._boot.issues_cleared:
            # Issues from the previous boot are stale; this boot's are raised as sets run.
            self._boot.issues_cleared = True
            for domain, issue_id in list(ir.async_get(self.hass).issues):
                if domain == DOMAIN:
                    ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        await self._async_load_sets()
        await self._async_sync_subentries()
        self.entry.async_on_unload(self.entry.add_update_listener(self._async_entry_updated))

    async def async_start(self) -> None:
        """Apply pending sets and start watching for updates. Runs after sensors exist."""
        async with self._lock:
            selected = list(self.sets)
            wrote = await self._async_process_all(selected, write=True)
            for name in selected:
                # Applied and intact after a boot, so the restart loop guard can reset.
                if name not in wrote and self.status[name].state == STATE_APPLIED:
                    self._dirty |= self._stored.auto_restart.pop(name, None) is not None
            await self._async_finish(selected, wrote)

        # The Marketplace may set up after this integration, so its entities are looked up once
        # Home Assistant has started.
        self.entry.async_on_unload(async_at_started(self.hass, self._async_on_started))

    async def _async_on_started(self, _hass: HomeAssistant) -> None:
        self._attach_update_entities()
        # If the Marketplace loads later (a setup retry, a reload), look again then.
        for entry in self.hass.config_entries.async_entries(MARKETPLACE_DOMAIN):
            unsub = entry.async_on_state_change(self._on_marketplace_state_change)
            self.entry.async_on_unload(partial(_quietly, unsub))

    @callback
    def _on_marketplace_state_change(self) -> None:
        if self.hass.config_entries.async_loaded_entries(MARKETPLACE_DOMAIN):
            self._attach_update_entities()

    async def async_unload(self) -> None:
        # Background tasks belong to the config entry, which cancels them on unload.
        self._detach_update_entities()

    async def async_check(self, names: Iterable[str] | None) -> JsonObjectType:
        return await self._async_run(names, write=False)

    async def async_apply(self, names: Iterable[str] | None) -> JsonObjectType:
        """Apply on request, which also lifts any hold left by a revert."""
        return await self._async_run(names, write=True, lift_hold=True)

    async def async_reload(self) -> None:
        async with self._lock:
            await self._async_load_sets()
        self._attach_update_entities()
        await self._async_run(None, write=False)

    async def async_revert(
        self, names: Iterable[str] | None, *, skip_unrevertible: bool = False
    ) -> JsonObjectType:
        """Restore backups. Named sets with nothing to revert are an error unless skipped."""
        errors: list[str] = []
        async with self._lock:
            selected = self._select(names)
            if missing := [n for n in selected if n not in self.sets]:
                errors.extend(f"{n}: no such patch set" for n in missing)
                selected = [n for n in selected if n in self.sets]
            backups = await self.hass.async_add_executor_job(self._read_backups)
            reverted: list[str] = []
            # Undo the most recently applied first: its backup may contain earlier patches.
            ordered = sorted(
                selected, key=lambda n: b.applied_at if (b := backups.get(n)) else 0, reverse=True
            )
            for name in ordered:
                backup = backups.get(name)
                if backup is None or not backup.restorable:
                    if names is not None and not skip_unrevertible:
                        errors.append(f"{name}: {self._why_not_revertible(name, backup)}")
                    continue
                if blocker := _revert_blocker(name, backups, reverted):
                    errors.append(f"{name}: revert {blocker} first; it changes the same files")
                    continue
                workspace = Workspace(self.config_dir, backup.target)
                try:
                    files, version = await self.hass.async_add_executor_job(
                        patchset.revert, workspace, self.backup_root / name
                    )
                except (PatchSetError, OSError) as err:
                    errors.append(f"{name}: {err}")
                    continue
                self._logbook(name, f"reverted {len(files)} file(s) in {backup.target}")
                self._stored.reverted[name] = version
                self._dirty = True
                reverted.append(name)
                await self._async_process(name, write=False)
                self.status[name].last_action = "revert"
            # Undoing a patch is a manual step, so it never restarts on its own.
            await self._async_finish(selected, reverted, allow_auto_restart=False)
        if errors:
            raise HomeAssistantError("; ".join(errors))
        return {name: self.describe(name) for name in selected}

    async def async_save_set(
        self,
        name: str,
        updates: Mapping[str, object | None],
        diff_text: str | None,
        *,
        new: bool = False,
    ) -> None:
        """Write a set from the UI, then apply it. `diff_text` None keeps the current diff.

        A replaced diff can't be checked against files the old one already changed, so the
        old one is reverted first.
        """
        folder = self.patches_dir / name
        backup_dir = self.backup_root / name
        async with self.edit_lock:
            try:
                if new and (
                    name in self.sets
                    or await self.hass.async_add_executor_job(any_exists, folder, backup_dir)
                ):
                    raise NameTaken(name)
                config = await self.hass.async_add_executor_job(
                    patchset.merge_config, folder, updates
                )
                if diff_text is not None and diff_text == await self.hass.async_add_executor_job(
                    patchset.read_patch_file, folder
                ):
                    # Refetched and unchanged: re-applying would only ask for a restart.
                    diff_text = None
                if diff_text is not None and (
                    failure := await self.hass.async_add_executor_job(
                        patchset.dry_run, self.config_dir, folder, config, backup_dir, diff_text
                    )
                ):
                    raise DiffDoesNotApply(failure.describe())
            except (PatchSetError, DiffError, OSError) as err:
                raise HomeAssistantError(f"{name}: {err}") from err

            previous = self.sets[name].config if name in self.sets else None
            enabled = config.get(CONF_ENABLED, True) is True
            disabling = previous is not None and previous.enabled and not enabled
            enabling = previous is not None and not previous.enabled and enabled
            if (diff_text is not None or disabling) and name in self.sets:
                await self.async_revert([name], skip_unrevertible=True)
            try:
                await self.hass.async_add_executor_job(
                    patchset.write_set_files, folder, config, diff_text
                )
            except OSError as err:
                # The old files are still in place; put back what the revert undid.
                await self.async_apply([name])
                raise HomeAssistantError(f"{name}: {err}") from err
            await self.async_reload()
            if not enabled:
                return
            if diff_text is not None or enabling:
                # A new diff or re-enabling the set lifts a revert hold.
                await self.async_apply([name])
            else:
                await self._async_run([name], write=True)

    async def async_remove_set(self, name: str) -> None:
        """Revert a set and delete its folder and backup. Raises if it can't be reverted."""
        if name in self.sets:
            await self.async_revert([name], skip_unrevertible=True)
        try:
            await self.hass.async_add_executor_job(
                patchset.delete_set_files, self.patches_dir / name, self.backup_root / name
            )
        except OSError as err:
            raise HomeAssistantError(f"{name}: {err}") from err
        self._stored.reverted.pop(name, None)
        self._stored.auto_restart.pop(name, None)
        self._dirty = True
        await self.async_reload()

    def ui_subentry(self, name: str) -> ConfigSubentry | None:
        """The subentry of a set added from the UI or a service; None for one written by hand."""
        return self._ui_subentries().get(name)

    def _ui_subentries(self) -> dict[str, ConfigSubentry]:
        return {
            name: subentry
            for subentry in self.entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_PATCH_SET
            and isinstance(name := subentry.data.get(CONF_NAME), str)
        }

    async def async_remove_ui_set(self, name: str) -> None:
        """Remove a set and its subentry, raising if it can't be reverted.

        Removing the subentry from the UI only logs that failure, since the subentry is
        already gone by then.
        """
        async with self.edit_lock:
            if (subentry := self.ui_subentry(name)) is None:
                return  # Removed from the UI while this waited for the lock.
            await self.async_remove_set(name)
            # Forgotten first, so the subentry listener doesn't remove the set a second time.
            self._stored.managed = [n for n in self._stored.managed if n != name]
            await self._store.async_save(self._stored.to_storage())
            self.hass.config_entries.async_remove_subentry(self.entry, subentry.subentry_id)

    async def _async_entry_updated(self, _hass: HomeAssistant, _entry: ConfigEntry) -> None:
        await self._async_sync_subentries()

    async def _async_sync_subentries(self) -> None:
        """Remove the sets of deleted subentries and remember the current ones."""
        async with self.edit_lock:
            await self._async_sync_subentries_locked()

    async def _async_sync_subentries_locked(self) -> None:
        current = sorted(self._ui_subentries())
        for name in self._stored.managed:
            if name in current:
                continue
            try:
                await self.async_remove_set(name)
            except HomeAssistantError as err:
                # The folder stays, so the set carries on as one managed by hand.
                _LOGGER.warning("Kept patch set %s after it was removed: %s", name, err)
        if current != self._stored.managed:
            self._stored.managed = current
            await self._store.async_save(self._stored.to_storage())

    def _read_backups(self) -> dict[str, patchset.BackupInfo]:
        """Backups of every known set, keyed by set name. Runs in the executor."""
        infos = {n: patchset.backup_info(self.config_dir, self.backup_root / n) for n in self.sets}
        return {name: info for name, info in infos.items() if info is not None}

    def _why_not_revertible(self, name: str, backup: patchset.BackupInfo | None) -> str:
        if backup is not None:
            return "the target was updated since this set was applied; nothing to restore"
        return self.sets[name].error or "no backup to restore"

    async def _async_run(
        self, names: Iterable[str] | None, *, write: bool, lift_hold: bool = False
    ) -> JsonObjectType:
        async with self._lock:
            # A reload may have removed sets while a background trigger was waiting.
            selected = [n for n in self._select(names) if n in self.sets]
            if lift_hold:
                for name in selected:
                    config = self.sets[name].config
                    if config and config.enabled:
                        self._dirty |= self._stored.reverted.pop(name, None) is not None
            wrote = await self._async_process_all(selected, write=write)
            await self._async_finish(selected, wrote)
            return {name: self.describe(name) for name in selected}

    def _select(self, names: Iterable[str] | None) -> list[str]:
        return list(names) if names is not None else list(self.sets)

    async def _async_finish(
        self, selected: list[str], wrote: list[str], *, allow_auto_restart: bool = True
    ) -> None:
        """Common tail of every operation: restarts, persisted state, issues, sensors."""
        restart = self._plan_restarts(wrote, allow_auto_restart)
        if self._dirty:
            # Saved before restarting, so the loop guard survives the restart.
            await self._store.async_save(self._stored.to_storage())
            self._dirty = False
        for name in selected:
            self._publish(name)
        if restart:
            _LOGGER.warning("Restarting Home Assistant to load patched files")
            self.entry.async_on_unload(async_at_started(self.hass, self._async_restart))

    async def async_restart_now(self) -> None:
        """Restart for the sets waiting on one. Raises HomeAssistantError if it's refused."""
        await self.hass.services.async_call("homeassistant", "restart", blocking=True)
        # Home Assistant is stopping; nothing should schedule another restart this boot.
        self._boot.restart_requested = True

    async def _async_restart(self, _hass: HomeAssistant) -> None:
        try:
            await self.hass.services.async_call("homeassistant", "restart", blocking=True)
        except HomeAssistantError as err:
            # Typically a failed config check. Fall back to asking for a manual restart.
            _LOGGER.error("Automatic restart refused: %s", err)
            for name, value in self._boot.restarts.items():
                if value == _SCHEDULED:
                    self._boot.restarts[name] = ISSUE_RESTART_REQUIRED
                    if name in self.sets:
                        self._publish(name)

    async def _async_load_sets(self) -> None:
        loaded = await self.hass.async_add_executor_job(patchset.load_patch_sets, self.patches_dir)
        new = {ps.name: ps for ps in loaded}
        removed = set(self.sets) - set(new)
        self.sets = new
        for name in removed:
            self.status.pop(name, None)
            self._sync_issues(name)
        for name, ps in new.items():
            if ps.config and not ps.config.enabled:
                self.status[name] = SetStatus(state=STATE_DISABLED)
            else:
                self.status.setdefault(name, SetStatus())
        async_dispatcher_send(self.hass, SIGNAL_SETS_CHANGED)

    async def _async_process_all(self, names: list[str], *, write: bool) -> list[str]:
        """Returns the names of the sets whose files were written."""
        return [name for name in names if await self._async_process(name, write=write)]

    async def _async_process(self, name: str, *, write: bool) -> bool:
        status = self.status[name]
        config = self.sets[name].config
        if config and not config.enabled:
            return False
        status.last_run = dt_util.utcnow()
        status.last_action = "apply" if write else "check"
        status.failure = None
        status.message = None
        return await self._async_evaluate(name, status, write)

    async def _async_evaluate(self, name: str, status: SetStatus, write: bool) -> bool:
        ps = self.sets[name]
        if ps.config is None or ps.error:
            status.state = STATE_FAILED
            status.message = ps.error
            return False

        config = ps.config
        workspace = Workspace(self.config_dir, config.target)
        try:
            version = await self.hass.async_add_executor_job(workspace.manifest_version)
        except (PatchSetError, OSError) as err:
            _LOGGER.error("Patch set %s: %s", name, err)
            status.state = STATE_FAILED
            status.message = str(err)
            return False
        status.target_version = version
        if version is None:
            status.state = STATE_FAILED
            status.message = f"custom_components/{config.target} is not installed"
            return False
        if not patchset.version_allowed(version, config.versions):
            status.state = STATE_VERSION_MISMATCH
            status.message = f"{config.target} {version} is outside {config.versions}"
            return False

        held = self._held_by_revert(name, version)
        write = write and not held
        try:
            if write:
                evaluation = await self.hass.async_add_executor_job(
                    patchset.apply, workspace, ps.diffs, self.backup_root / name, version
                )
            else:
                evaluation = await self.hass.async_add_executor_job(
                    patchset.evaluate, ps.diffs, workspace.read
                )
        except (PatchSetError, OSError) as err:
            _LOGGER.error("Patch set %s: %s", name, err)
            status.state = STATE_FAILED
            status.message = str(err)
            return False

        status.failure = evaluation.failure
        if evaluation.failure:
            status.state = STATE_FAILED
            status.message = evaluation.failure.describe()
            _LOGGER.error("Patch set %s does not apply: %s", name, status.message)
            return False
        if evaluation.state == "pending" and write:
            status.state = STATE_APPLIED
            self._logbook(name, f"applied {len(ps.diffs)} diff(s) to {config.target} {version}")
            _LOGGER.info("Patch set %s applied to %s %s", name, config.target, version)
            return True
        status.state = evaluation.state
        if held and evaluation.state == "pending":
            status.message = "reverted; call patch_manager.apply to re-apply"
        return False

    def _held_by_revert(self, name: str, version: str) -> bool:
        """A reverted set stays unapplied until it's applied on request or the target changes."""
        if name not in self._stored.reverted:
            return False
        if self._stored.reverted[name] == version:
            return True
        del self._stored.reverted[name]
        self._dirty = True
        return False

    def _plan_restarts(self, wrote: list[str], allow_auto: bool) -> bool:
        """Record which written sets need a restart. Returns True to restart now.

        At most one automatic restart per boot. A set that needs applying again right after
        the restart it triggered (same diffs, same target version) is being undone on every
        boot, so it gets a repair issue instead of another restart.
        """
        boot = self._boot
        restart = False
        for name in wrote:
            ps = self.sets[name]
            assert ps.config is not None
            if not _target_loaded(ps.config.target):
                continue
            fingerprint = f"{ps.fingerprint}:{self.status[name].target_version}"
            if not (allow_auto and ps.config.auto_restart) or boot.restart_requested:
                boot.restarts[name] = ISSUE_RESTART_REQUIRED
            elif self._stored.auto_restart.get(name) == fingerprint:
                _LOGGER.error(
                    "Patch set %s was applied again after the restart it triggered; "
                    "not restarting a second time",
                    name,
                )
                boot.restarts[name] = ISSUE_RESTART_LOOP
            else:
                self._stored.auto_restart[name] = fingerprint
                self._dirty = True
                boot.restarts[name] = _SCHEDULED
                restart = True
        if restart:
            boot.restart_requested = True
        return restart

    def _attach_update_entities(self) -> None:
        self._detach_update_entities()
        self._watched = {}
        for name, ps in self.sets.items():
            if ps.config is None or not ps.config.enabled:
                continue
            entity_id = ps.config.update_entity or self._discover_update_entity(ps.config.target)
            self.status[name].update_entity = entity_id
            if entity_id:
                self._watched.setdefault(entity_id, []).append(name)
            else:
                _LOGGER.debug("No Marketplace update entity found for %s", ps.config.target)
            self._publish(name)
        if not self._watched:
            return
        self._unsub_tracking = async_track_state_change_event(
            self.hass, list(self._watched), self._handle_update_entity_event
        )
        for entity_id in self._watched:
            if state := self.hass.states.get(entity_id):
                self._on_update_state(entity_id, None, state)

    def _detach_update_entities(self) -> None:
        if self._unsub_tracking:
            self._unsub_tracking()
            self._unsub_tracking = None

    def _discover_update_entity(self, target: str) -> str | None:
        """Find the Marketplace's update entity for an integration domain.

        The Marketplace keys update entities by GitHub repository id and doesn't expose
        the integration domain on them, so this reads its repository list. That list is
        internal to the Marketplace; when it changes, set `update_entity` in patch.yaml.
        """
        for entry in self.hass.config_entries.async_loaded_entries(MARKETPLACE_DOMAIN):
            marketplace = getattr(entry, "runtime_data", None)
            repositories = getattr(getattr(marketplace, "repositories", None), "list_all", None)
            for repository in repositories or []:
                data = getattr(repository, "data", None)
                repository_id = getattr(data, "id", None)
                if getattr(data, "domain", None) == target and repository_id:
                    return er.async_get(self.hass).async_get_entity_id(
                        "update", MARKETPLACE_DOMAIN, str(repository_id)
                    )
        return None

    @callback
    def _handle_update_entity_event(self, event: Event[EventStateChangedData]) -> None:
        if new := event.data["new_state"]:
            self._on_update_state(event.data["entity_id"], event.data["old_state"], new)

    @callback
    def _on_update_state(self, entity_id: str, old: State | None, new: State) -> None:
        names = self._watched.get(entity_id, [])
        installed = new.attributes.get("installed_version")
        latest = new.attributes.get("latest_version")
        old_installed = old.attributes.get("installed_version") if old else None
        old_latest = old.attributes.get("latest_version") if old else None

        if old_installed and installed and installed != old_installed:
            self._spawn(self._async_after_update(names, installed), f"update {entity_id}")
        elif latest and latest == installed:
            for name in names:
                self.status[name].preflight = None
                self._publish(name)
        elif latest and latest != old_latest:
            release_url = new.attributes.get("release_url")
            self._spawn(self._async_preflight(names, latest, release_url), f"preflight {latest}")

    async def _async_after_update(self, names: list[str], installed: str) -> None:
        """Wait for the Marketplace's write to land (manifest matches), then check and apply."""
        names = [n for n in names if n in self.sets]
        configs = [self.sets[n].config for n in names]
        targets = {config.target for config in configs if config}
        for target in targets:
            await self._async_wait_for_manifest(Workspace(self.config_dir, target), installed)
        if names:
            await self._async_run(names, write=True)

    async def _async_wait_for_manifest(self, workspace: Workspace, installed: str) -> None:
        if parse_version(installed) is None:
            # A commit hash: nothing in the manifest to compare it with.
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + UPDATE_SETTLE_TIMEOUT
        while True:
            try:
                on_disk = await self.hass.async_add_executor_job(workspace.manifest_version)
            except PatchSetError, OSError:
                return  # the run that follows reports it
            if same_version(on_disk, installed):
                return
            if loop.time() >= deadline:
                _LOGGER.warning(
                    "%s reports %s installed but manifest.json still says %s; checking anyway",
                    workspace.target,
                    installed,
                    on_disk,
                )
                return
            await asyncio.sleep(UPDATE_POLL_INTERVAL)

    async def _async_preflight(
        self, names: list[str], version: str, release_url: str | None
    ) -> None:
        """Dry-run sets against the source of a release the Marketplace is offering.

        Sets that share a repository share one download. A set whose diffs haven't changed
        since it was last tested against this version isn't tested again.
        """
        by_repository: dict[str | None, list[str]] = {}
        for name in names:
            ps = self.sets.get(name)
            if ps is None or ps.config is None or not ps.config.enabled or ps.error:
                continue
            previous = self.status[name].preflight
            if (
                previous
                and previous.version == version
                and previous.fingerprint == ps.fingerprint
                and previous.result != PREFLIGHT_UNKNOWN
            ):
                continue
            repository = ps.config.repository
            if repository is None and release_url and (match := _RELEASE_URL.match(release_url)):
                repository = match.group(1)
            by_repository.setdefault(repository, []).append(name)

        for repository, group in by_repository.items():
            results = await self._async_preflight_group(
                repository, [self.sets[n] for n in group], version
            )
            for name, preflight in results.items():
                if name not in self.status or not self._still_offered(name, version):
                    continue
                self.status[name].preflight = preflight
                if preflight.result == PREFLIGHT_WILL_BREAK:
                    _LOGGER.error(
                        "Patch set %s will not apply to %s: %s", name, version, preflight.message
                    )
                self._publish(name)

    def _still_offered(self, name: str, version: str) -> bool:
        """False once the Marketplace offers something newer than the release just tested."""
        entity_id = self.status[name].update_entity
        state = self.hass.states.get(entity_id) if entity_id else None
        return state is not None and state.attributes.get("latest_version") == version

    async def _async_preflight_group(
        self, repository: str | None, sets: list[PatchSet], version: str
    ) -> dict[str, Preflight]:
        def unknown(message: str) -> dict[str, Preflight]:
            return {
                ps.name: Preflight(version, PREFLIGHT_UNKNOWN, ps.fingerprint, message)
                for ps in sets
            }

        if repository is None:
            return unknown("GitHub repository unknown")
        url = f"https://github.com/{repository}/archive/{quote(version, safe='')}.tar.gz"
        try:
            data = await async_download(
                self.hass, url, max_bytes=PREFLIGHT_MAX_BYTES, seconds=PREFLIGHT_TIMEOUT
            )
            return {
                ps.name: await self.hass.async_add_executor_job(
                    _preflight_from_tarball, ps, data, version
                )
                for ps in sets
            }
        except (aiohttp.ClientError, TimeoutError, PatchSetError) as err:
            _LOGGER.warning("Pre-flight against %s %s failed: %s", repository, version, err)
            return unknown(str(err))

    def describe(self, name: str) -> JsonObjectType:
        """One view of a set, shared by the sensor, service responses and diagnostics."""
        ps = self.sets[name]
        status = self.status[name]
        config = ps.config
        preflight = status.active_preflight
        return {
            "state": status.state,
            "target": config.target if config else None,
            "versions": str(config.versions) if config else None,
            "description": config.description if config else None,
            "enabled": config.enabled if config else None,
            "auto_restart": config.auto_restart if config else None,
            "diffs": [diff.name for diff in ps.diffs],
            "target_version": status.target_version,
            "message": status.message,
            "failure": _failure_json(status.failure),
            "last_run": status.last_run.isoformat() if status.last_run else None,
            "last_action": status.last_action,
            "restart_required": name in self._boot.restarts,
            "update_entity": status.update_entity,
            "preflight": (
                {
                    "version": preflight.version,
                    "result": preflight.result,
                    "message": preflight.message,
                    "failure": _failure_json(preflight.failure),
                }
                if preflight
                else None
            ),
        }

    def _publish(self, name: str) -> None:
        self._sync_issues(name)
        async_dispatcher_send(self.hass, f"{SIGNAL_STATUS_UPDATED}_{name}")

    def _logbook(self, name: str, message: str) -> None:
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{self.entry.entry_id}_{name}"
        )
        self.hass.bus.async_fire(
            EVENT_LOGBOOK_ENTRY,
            {"name": f"Patch {name}", "message": message, "domain": DOMAIN, "entity_id": entity_id},
        )

    def _sync_issues(self, name: str) -> None:
        """Create the issues the set's status calls for and delete the rest."""
        wanted: dict[str, dict[str, str]] = {}
        ps = self.sets.get(name)
        status = self.status.get(name)
        if ps is not None and status is not None:
            target = ps.config.target if ps.config else "?"
            version = status.target_version or "unknown"
            base = {"name": name, "target": target, "version": version}
            if status.state == STATE_FAILED:
                detail = status.failure.describe() if status.failure else str(status.message)
                wanted[ISSUE_FAILED] = {**base, "detail": detail}
            if status.state == STATE_VERSION_MISMATCH and ps.config:
                wanted[ISSUE_VERSION_MISMATCH] = {**base, "versions": str(ps.config.versions)}
            preflight = status.active_preflight
            if preflight and preflight.result == PREFLIGHT_WILL_BREAK:
                wanted[ISSUE_WILL_BREAK] = {
                    **base,
                    "new_version": preflight.version,
                    "detail": preflight.failure.describe()
                    if preflight.failure
                    else str(preflight.message),
                }
            restart = self._boot.restarts.get(name)
            if restart in (ISSUE_RESTART_REQUIRED, ISSUE_RESTART_LOOP):
                wanted[restart] = base

        for suffix in ISSUES:
            issue_id = f"{name}_{suffix}"
            if suffix not in wanted:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=suffix == ISSUE_RESTART_REQUIRED,
                severity=ir.IssueSeverity.WARNING
                if suffix == ISSUE_RESTART_REQUIRED
                else ir.IssueSeverity.ERROR,
                translation_key=suffix,
                translation_placeholders=wanted[suffix],
            )

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        self.entry.async_create_background_task(self.hass, coro, f"{DOMAIN} {name}")


def _failure_json(failure: Failure | None) -> JsonObjectType | None:
    if failure is None:
        return None
    return {
        "diff": failure.diff,
        "file": failure.file,
        "hunk": failure.hunk,
        "header": failure.header,
        "reason": failure.reason,
    }


def _quietly(unsub: Callable[[], None]) -> None:
    # Home Assistant drops an entry's state-change listeners when the entry is removed,
    # after which its unsubscribe callable raises.
    with suppress(AttributeError, ValueError):
        unsub()


def _target_loaded(target: str) -> bool:
    """True if Python already imported the target, so patched files need a restart.

    Checked after writing: an import that starts later reads the new files.
    """
    prefix = f"custom_components.{target}"
    return any(m == prefix or m.startswith(prefix + ".") for m in list(sys.modules))


def _revert_blocker(
    name: str, backups: dict[str, patchset.BackupInfo], reverted: list[str]
) -> str | None:
    """A set applied after this one, still in place, that wrote some of the same files.

    Its changes aren't in this set's backup, so restoring the backup would drop them.
    Overlap comes from what each backup recorded, not from the diffs as they are now.
    """
    mine = backups[name]
    for other, backup in backups.items():
        if (
            other != name
            and other not in reverted
            and backup.restorable
            and backup.applied_at > mine.applied_at
            and backup.files & mine.files
        ):
            return other
    return None


def same_version(a: str | None, b: str | None) -> bool:
    """Compare a Marketplace version (often a tag like "v0.41.0") with a manifest version.

    PEP 440 already ignores a leading "v"; the string fallback covers versions that
    aren't PEP 440 at all.
    """
    if a is None or b is None:
        return False
    va, vb = parse_version(a), parse_version(b)
    if va is not None and vb is not None:
        return va == vb
    return a.removeprefix("v") == b.removeprefix("v")


def _preflight_from_tarball(ps: PatchSet, data: bytes, version: str) -> Preflight:
    files = patchset.read_tarball(data, patchset.preflight_paths(ps))
    result = patchset.preflight(ps, files)
    if result.state == "failed":
        return Preflight(
            version, PREFLIGHT_WILL_BREAK, ps.fingerprint, result.message, result.failure
        )
    return Preflight(version, PREFLIGHT_WILL_APPLY, ps.fingerprint, result.message)


async def async_download(hass: HomeAssistant, url: str, *, max_bytes: int, seconds: int) -> bytes:
    """GET a URL into memory. Raises PatchSetError past `max_bytes`, aiohttp errors otherwise."""
    session = async_get_clientsession(hass)
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=seconds)) as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            data += chunk
            if len(data) > max_bytes:
                raise PatchSetError(f"larger than {max_bytes // (1024 * 1024)} MB")
        return bytes(data)


async def async_forget_ui_sets(hass: HomeAssistant) -> None:
    """Drop the record of UI sets when the config entry is deleted.

    Their folders stay. Without this, adding Patch Manager again would treat them as sets
    whose subentries had been removed, and revert and delete them.
    """
    store: Store[_StoredData] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
    if (data := await store.async_load()) is not None:
        stored = _Stored.from_storage(data)
        stored.managed = []
        await store.async_save(stored.to_storage())


def any_exists(*paths: Path) -> bool:
    return any(path.exists() for path in paths)
