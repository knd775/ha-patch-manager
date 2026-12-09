"""Runs patch sets inside Home Assistant: triggers, status, repairs, restarts."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
import logging
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import quote

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from packaging.version import InvalidVersion, Version

from . import patchset
from .const import (
    DOMAIN,
    EVENT_LOGBOOK_ENTRY,
    ISSUE_FAILED,
    ISSUE_RESTART_LOOP,
    ISSUE_RESTART_REQUIRED,
    ISSUE_VERSION_MISMATCH,
    ISSUE_WILL_BREAK,
    PATCHES_FOLDER,
    PREFLIGHT_MAX_BYTES,
    PREFLIGHT_TIMEOUT,
    PREFLIGHT_UNKNOWN,
    PREFLIGHT_WILL_APPLY,
    PREFLIGHT_WILL_BREAK,
    SIGNAL_SETS_CHANGED,
    SIGNAL_STATUS_UPDATED,
    STATE_APPLIED,
    STATE_FAILED,
    STATE_PENDING,
    STATE_VERSION_MISMATCH,
    STATE_WILL_BREAK,
    STORAGE_KEY,
    STORAGE_VERSION,
    UPDATE_POLL_INTERVAL,
    UPDATE_SETTLE_TIMEOUT,
)
from .patchset import Failure, PatchSet, PatchSetError, Workspace

_LOGGER = logging.getLogger(__name__)

# hass.data outlives a config entry reload but not a Home Assistant restart, which makes it
# the right scope for "at most one automatic restart per boot".
BOOT_KEY = f"{DOMAIN}_boot"

_RELEASE_URL = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/")


@dataclass
class Preflight:
    version: str
    result: str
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
    restart_required: bool = False
    restart_issue: str | None = None
    update_entity: str | None = None
    preflight: Preflight | None = None

    @property
    def display_state(self) -> str:
        if self.preflight and self.preflight.result == PREFLIGHT_WILL_BREAK:
            return STATE_WILL_BREAK
        return self.state

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.display_state,
            "target_version": self.target_version,
            "message": self.message,
            "failure": self.failure.as_dict() if self.failure else None,
            "last_run": self.last_run.isoformat() if self.last_run else None,
            "last_action": self.last_action,
            "restart_required": self.restart_required,
            "update_entity": self.update_entity,
            "preflight": (
                {
                    "version": self.preflight.version,
                    "result": self.preflight.result,
                    "message": self.preflight.message,
                    "failure": self.preflight.failure.as_dict() if self.preflight.failure else None,
                }
                if self.preflight
                else None
            ),
        }


@dataclass
class _Stored:
    # set name -> fingerprint of the apply that last triggered an automatic restart
    auto_restart: dict[str, str] = field(default_factory=dict)
    # set name -> target version it was reverted on; automatic applies skip it until then
    reverted: dict[str, str | None] = field(default_factory=dict)


class PatchManager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.config_dir = Path(hass.config.config_dir)
        self.patches_dir = self.config_dir / PATCHES_FOLDER
        self.backup_root = self.config_dir / ".storage" / DOMAIN
        self.sets: dict[str, PatchSet] = {}
        self.status: dict[str, SetStatus] = {}
        self._lock = asyncio.Lock()
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._stored = _Stored()
        self._unsub_tracking: list[Any] = []
        self._unsub_started: Any = None
        self._unsub_restart: Any = None
        self._tasks: set[asyncio.Task[None]] = set()

    # Lifecycle

    async def async_setup(self) -> None:
        if data := await self._store.async_load():
            self._stored = _Stored(
                auto_restart=dict(data.get("auto_restart", {})),
                reverted=dict(data.get("reverted", {})),
            )
        # A boot happened since any of these were raised; they are recomputed below.
        registry = ir.async_get(self.hass)
        for domain, issue_id in list(registry.issues):
            if domain == DOMAIN:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)

        await self._async_load_sets()

    async def async_start(self) -> None:
        """Apply pending sets and start watching for updates. Runs after sensors exist."""
        await self.async_run(None, write=True, trigger="startup")

        # HACS may set up after this integration, so its entities are looked up once
        # Home Assistant has started.
        if self.hass.state is CoreState.running:
            self._attach_update_entities()
        else:
            self._unsub_started = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._async_on_started
            )

    async def _async_on_started(self, _event: Event) -> None:
        self._unsub_started = None
        self._attach_update_entities()

    async def async_unload(self) -> None:
        for unsub in (self._unsub_started, self._unsub_restart):
            if unsub:
                unsub()
        self._detach_update_entities()
        for task in self._tasks:
            task.cancel()

    # Operations

    async def async_reload(self) -> None:
        async with self._lock:
            await self._async_load_sets()
        self._attach_update_entities()
        await self.async_run(None, write=False, trigger="reload")

    async def async_run(
        self, names: Iterable[str] | None, *, write: bool, trigger: str
    ) -> dict[str, SetStatus]:
        async with self._lock:
            selected = list(names) if names is not None else list(self.sets)
            wrote = [n for n in selected if await self._async_process(n, write, trigger)]
            await self._async_handle_restarts(wrote)
            for name in selected:
                self._publish(name)
            return {n: self.status[n] for n in selected}

    async def async_revert(self, names: Iterable[str] | None) -> dict[str, SetStatus]:
        errors = []
        async with self._lock:
            selected = list(names) if names is not None else list(self.sets)
            for name in selected:
                ps = self.sets[name]
                if ps.config is None:
                    errors.append(f"{name}: {ps.error}")
                    continue
                workspace = Workspace(self.config_dir, ps.config.target)
                try:
                    files = await self.hass.async_add_executor_job(
                        patchset.revert, workspace, self.backup_root / name
                    )
                    version = await self.hass.async_add_executor_job(workspace.manifest_version)
                except (PatchSetError, OSError) as err:
                    errors.append(f"{name}: {err}")
                    continue
                self._logbook(name, f"reverted {len(files)} file(s) in {ps.config.target}")
                self._stored.reverted[name] = version
                status = self.status[name]
                if self._target_loaded(ps.config.target):
                    status.restart_required = True
                    status.restart_issue = ISSUE_RESTART_REQUIRED
                await self._async_process(name, False, "revert")
                status.last_action = "revert"
            await self._async_save()
            for name in selected:
                self._publish(name)
        if errors:
            raise HomeAssistantError("; ".join(errors))
        return {n: self.status[n] for n in selected}

    # Internals

    async def _async_load_sets(self) -> None:
        loaded = await self.hass.async_add_executor_job(patchset.load_patch_sets, self.patches_dir)
        new = {ps.name: ps for ps in loaded}
        for name in set(self.sets) - set(new):
            self.status.pop(name, None)
            self._sync_issues(name, None)
        self.sets = new
        for name in new:
            self.status.setdefault(name, SetStatus())
        async_dispatcher_send(self.hass, SIGNAL_SETS_CHANGED)

    async def _async_process(self, name: str, write: bool, trigger: str) -> bool:
        """Check or apply one set and record its status. Returns True if files were written."""
        ps = self.sets[name]
        status = self.status[name]
        status.last_run = dt_util.utcnow()
        status.last_action = "apply" if write else "check"
        status.failure = None
        status.message = None
        wrote = False

        if ps.config is None or ps.error:
            status.state = STATE_FAILED
            status.message = ps.error
            self._sync_issues(name, ps)
            return False

        config = ps.config
        workspace = Workspace(self.config_dir, config.target)
        version = await self.hass.async_add_executor_job(
            lambda: workspace.manifest_version() if workspace.exists() else None
        )
        status.target_version = version
        if status.preflight and _same_version(status.preflight.version, version):
            status.preflight = None

        if version is None:
            status.state = STATE_FAILED
            status.message = f"custom_components/{config.target} is not installed"
        elif not patchset.version_allowed(version, config.versions):
            status.state = STATE_VERSION_MISMATCH
            status.message = f"{config.target} {version} is outside {config.versions}"
        else:
            if name in self._stored.reverted and self._stored.reverted[name] != version:
                del self._stored.reverted[name]
                await self._async_save()
            held = trigger in ("startup", "update") and name in self._stored.reverted
            if trigger == "service" and write and name in self._stored.reverted:
                del self._stored.reverted[name]
                await self._async_save()
            try:
                if write and not held:
                    evaluation = await self.hass.async_add_executor_job(
                        patchset.apply, workspace, ps.diffs, self.backup_root / name
                    )
                else:
                    evaluation = await self.hass.async_add_executor_job(
                        patchset.evaluate, ps.diffs, workspace.read
                    )
            except (PatchSetError, OSError) as err:
                _LOGGER.error("Patch set %s: %s", name, err)
                status.state = STATE_FAILED
                status.message = str(err)
            else:
                status.failure = evaluation.failure
                if evaluation.state == "pending" and write and not held:
                    wrote = True
                    status.state = STATE_APPLIED
                    self._logbook(
                        name,
                        f"applied {len(ps.diffs)} diff(s) to {config.target} {version}",
                    )
                    _LOGGER.info("Patch set %s applied to %s %s", name, config.target, version)
                    status.restart_required = self._target_loaded(config.target)
                else:
                    status.state = evaluation.state
                if held and evaluation.state == "pending":
                    status.message = "reverted; call patch_manager.apply to re-apply"
                if evaluation.failure:
                    status.message = evaluation.failure.describe()
                    _LOGGER.error("Patch set %s does not apply: %s", name, status.message)
                # Applied and intact after a boot, so the restart loop guard can reset.
                if (
                    trigger == "startup"
                    and evaluation.state == "applied"
                    and self._stored.auto_restart.pop(name, None)
                ):
                    await self._async_save()

        self._sync_issues(name, ps)
        return wrote

    async def _async_handle_restarts(self, names: list[str]) -> None:
        boot = self.hass.data.setdefault(BOOT_KEY, {"restarted": False})
        restart = False
        for name in names:
            status = self.status[name]
            config = self.sets[name].config
            if not status.restart_required or config is None:
                continue
            fingerprint = f"{self.sets[name].fingerprint}:{status.target_version}"
            if not config.auto_restart or boot["restarted"]:
                status.restart_issue = ISSUE_RESTART_REQUIRED
            elif self._stored.auto_restart.get(name) == fingerprint:
                _LOGGER.error(
                    "Patch set %s was applied again after the restart it triggered; "
                    "not restarting a second time",
                    name,
                )
                status.restart_issue = ISSUE_RESTART_LOOP
            else:
                self._stored.auto_restart[name] = fingerprint
                status.restart_issue = None
                restart = True
            self._sync_issues(name, self.sets[name])

        if not restart:
            return
        boot["restarted"] = True
        await self._async_save()
        _LOGGER.warning("Restarting Home Assistant to load patched files")
        if self.hass.state is CoreState.running:
            self._spawn(self._async_restart(), "restart")
        else:
            self._unsub_restart = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._async_restart
            )

    async def _async_restart(self, _event: Event | None = None) -> None:
        self._unsub_restart = None
        await self.hass.services.async_call("homeassistant", "restart", blocking=False)

    @staticmethod
    def _target_loaded(target: str) -> bool:
        """True if Python already imported the target, so patched files need a restart.

        Checked after writing: an import that starts later reads the new files.
        """
        prefix = f"custom_components.{target}"
        return any(m == prefix or m.startswith(prefix + ".") for m in list(sys.modules))

    # HACS update entities

    def _attach_update_entities(self) -> None:
        self._detach_update_entities()
        by_entity: dict[str, list[str]] = {}
        for name, ps in self.sets.items():
            if ps.config is None:
                continue
            entity_id = ps.config.update_entity or self._discover_update_entity(ps.config.target)
            self.status[name].update_entity = entity_id
            if entity_id:
                by_entity.setdefault(entity_id, []).append(name)
            else:
                _LOGGER.debug("No HACS update entity found for %s", ps.config.target)
            self._publish(name)
        if not by_entity:
            return
        self._unsub_tracking.append(
            async_track_state_change_event(
                self.hass, list(by_entity), self._handle_update_entity_event
            )
        )
        for entity_id, names in by_entity.items():
            if (state := self.hass.states.get(entity_id)) is None:
                continue
            installed = state.attributes.get("installed_version")
            latest = state.attributes.get("latest_version")
            if latest and installed and latest != installed:
                for name in names:
                    self._start_preflight(name, latest, state.attributes.get("release_url"))

    def _detach_update_entities(self) -> None:
        while self._unsub_tracking:
            self._unsub_tracking.pop()()

    def _discover_update_entity(self, target: str) -> str | None:
        """Find HACS's update entity for an integration domain.

        HACS keys update entities by GitHub repository id and doesn't expose the
        integration domain on them, so this reads HACS's repository list. That's internal
        to HACS; when it changes, set `update_entity` in patch.yaml instead.
        """
        hacs = self.hass.data.get("hacs")
        repositories = getattr(getattr(hacs, "repositories", None), "list_all", None) or []
        for repository in repositories:
            data = getattr(repository, "data", None)
            if getattr(data, "domain", None) == target and getattr(data, "id", None):
                return er.async_get(self.hass).async_get_entity_id("update", "hacs", str(data.id))
        return None

    @callback
    def _handle_update_entity_event(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new is None:
            return
        entity_id = event.data["entity_id"]
        new_installed = new.attributes.get("installed_version")
        new_latest = new.attributes.get("latest_version")
        old_installed = old.attributes.get("installed_version") if old else None
        old_latest = old.attributes.get("latest_version") if old else None

        for name, status in self.status.items():
            if status.update_entity != entity_id:
                continue
            if old_installed and new_installed and new_installed != old_installed:
                self._spawn(self._async_after_update(name, new_installed), f"update {name}")
            elif new_latest and new_latest != old_latest:
                if new_latest == new_installed:
                    status.preflight = None
                    self._publish(name)
                else:
                    self._start_preflight(name, new_latest, new.attributes.get("release_url"))

    async def _async_after_update(self, name: str, installed: str) -> None:
        """Wait for HACS's write to land (manifest matches), then check and apply."""
        ps = self.sets.get(name)
        if ps is None or ps.config is None:
            return
        workspace = Workspace(self.config_dir, ps.config.target)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + UPDATE_SETTLE_TIMEOUT
        while _parse_version(installed) is not None:
            on_disk = await self.hass.async_add_executor_job(workspace.manifest_version)
            if _same_version(on_disk, installed):
                break
            if loop.time() >= deadline:
                _LOGGER.warning(
                    "%s reports %s installed but manifest.json still says %s; checking anyway",
                    ps.config.target,
                    installed,
                    on_disk,
                )
                break
            await asyncio.sleep(UPDATE_POLL_INTERVAL)
        if name in self.status:
            self.status[name].preflight = None
            await self.async_run([name], write=True, trigger="update")

    def _start_preflight(self, name: str, version: str, release_url: str | None) -> None:
        self._spawn(self._async_preflight(name, version, release_url), f"preflight {name}")

    async def _async_preflight(self, name: str, version: str, release_url: str | None) -> None:
        """Dry-run the set against the source of a release HACS is offering."""
        ps = self.sets.get(name)
        if ps is None or ps.config is None or ps.error:
            return
        repository = ps.config.repository
        if repository is None and release_url and (match := _RELEASE_URL.match(release_url)):
            repository = match.group(1)

        if repository is None:
            preflight = Preflight(version, PREFLIGHT_UNKNOWN, "GitHub repository unknown")
        else:
            try:
                data = await self._async_download(
                    f"https://github.com/{repository}/archive/{quote(version, safe='')}.tar.gz"
                )
                preflight = await self.hass.async_add_executor_job(
                    _preflight_from_tarball, ps, data, version
                )
            except (aiohttp.ClientError, TimeoutError, PatchSetError) as err:
                _LOGGER.warning("Pre-flight for %s %s failed: %s", name, version, err)
                preflight = Preflight(version, PREFLIGHT_UNKNOWN, str(err))

        status = self.status.get(name)
        if status is None:
            return
        status.preflight = preflight
        if preflight.result == PREFLIGHT_WILL_BREAK:
            _LOGGER.error(
                "Patch set %s will not apply to %s %s: %s",
                name,
                ps.config.target,
                version,
                preflight.message,
            )
        self._sync_issues(name, ps)
        self._publish(name)

    async def _async_download(self, url: str) -> bytes:
        session = async_get_clientsession(self.hass)
        timeout = aiohttp.ClientTimeout(total=PREFLIGHT_TIMEOUT)
        async with session.get(url, timeout=timeout) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data += chunk
                if len(data) > PREFLIGHT_MAX_BYTES:
                    raise PatchSetError(f"release archive larger than {PREFLIGHT_MAX_BYTES} bytes")
            return bytes(data)

    # Status surface

    def _publish(self, name: str) -> None:
        async_dispatcher_send(self.hass, f"{SIGNAL_STATUS_UPDATED}_{name}")

    def _logbook(self, name: str, message: str) -> None:
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{self.entry.entry_id}_{name}"
        )
        self.hass.bus.async_fire(
            EVENT_LOGBOOK_ENTRY,
            {"name": f"Patch {name}", "message": message, "domain": DOMAIN, "entity_id": entity_id},
        )

    def _sync_issues(self, name: str, ps: PatchSet | None) -> None:
        """Create the issues the set's status calls for and delete the rest."""
        status = self.status.get(name)
        wanted: dict[str, dict[str, str]] = {}
        if ps is not None and status is not None:
            target = ps.config.target if ps.config else "?"
            base = {"name": name, "target": target, "version": str(status.target_version)}
            if status.state == STATE_FAILED:
                detail = status.failure.describe() if status.failure else str(status.message)
                wanted[ISSUE_FAILED] = {**base, "detail": detail}
            if status.state == STATE_VERSION_MISMATCH and ps.config:
                wanted[ISSUE_VERSION_MISMATCH] = {**base, "versions": str(ps.config.versions)}
            if status.preflight and status.preflight.result == PREFLIGHT_WILL_BREAK:
                pf = status.preflight
                detail = pf.failure.describe() if pf.failure else str(pf.message)
                wanted[ISSUE_WILL_BREAK] = {**base, "new_version": pf.version, "detail": detail}
            if status.restart_issue:
                wanted[status.restart_issue] = base

        for suffix in (
            ISSUE_FAILED,
            ISSUE_VERSION_MISMATCH,
            ISSUE_WILL_BREAK,
            ISSUE_RESTART_REQUIRED,
            ISSUE_RESTART_LOOP,
        ):
            issue_id = f"{name}_{suffix}"
            if suffix in wanted:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING
                    if suffix == ISSUE_RESTART_REQUIRED
                    else ir.IssueSeverity.ERROR,
                    translation_key=suffix,
                    translation_placeholders=wanted[suffix],
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def _async_save(self) -> None:
        await self._store.async_save(
            {"auto_restart": self._stored.auto_restart, "reverted": self._stored.reverted}
        )

    def _spawn(self, coro: Any, name: str) -> None:
        task = self.entry.async_create_background_task(self.hass, coro, f"{DOMAIN} {name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


def _parse_version(value: str | None) -> Version | None:
    if value is None:
        return None
    try:
        return Version(value)
    except InvalidVersion:
        return None


def _same_version(a: str | None, b: str | None) -> bool:
    """Compare a HACS version (often a tag like "v0.41.0") with a manifest version."""
    if a is None or b is None:
        return False
    va, vb = _parse_version(a), _parse_version(b)
    if va is not None and vb is not None:
        return va == vb
    return a.removeprefix("v") == b.removeprefix("v")


def _preflight_from_tarball(ps: PatchSet, data: bytes, version: str) -> Preflight:
    assert ps.config is not None
    files = patchset.read_tarball(data, patchset.preflight_paths(ps))
    result = patchset.preflight(ps, files)
    if result.state == "failed":
        return Preflight(version, PREFLIGHT_WILL_BREAK, result.message, result.failure)
    return Preflight(version, PREFLIGHT_WILL_APPLY, result.message)
