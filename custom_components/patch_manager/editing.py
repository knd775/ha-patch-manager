"""Checks and steps shared by the patch set forms and the services that edit sets."""

import codecs

import aiohttp
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from . import patchset
from .const import (
    CONF_DIFF_FILE,
    CONF_SOURCE_URL,
    CONF_VERSIONS,
    DOMAIN,
    FETCH_MAX_BYTES,
    FETCH_TIMEOUT,
    SUBENTRY_PATCH_SET,
)
from .diff import DiffError
from .manager import DiffDoesNotApply, NameTaken, PatchManager, any_exists, async_download
from .patchset import PreparedDiff


class EditError(ServiceValidationError):
    """An edit refused before anything was written.

    The forms show `key` as an error on `field`; the services raise it as is, translated
    from the `exceptions` strings.
    """

    def __init__(self, key: str, field: str = "base", detail: str = "") -> None:
        super().__init__(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"detail": detail},
        )
        self.key = key
        self.field = field
        self.detail = detail


def ui_subentry(manager: PatchManager, name: str) -> ConfigSubentry | None:
    """The subentry of a set added from the UI or a service; None for one written by hand."""
    return next(
        (
            sub
            for sub in manager.entry.subentries.values()
            if sub.subentry_type == SUBENTRY_PATCH_SET and sub.data.get(CONF_NAME) == name
        ),
        None,
    )


async def async_check_new_name(manager: PatchManager, name: str) -> None:
    if not patchset.valid_name(name):
        raise EditError("invalid_name", CONF_NAME)
    taken = {sub.unique_id for sub in manager.entry.subentries.values()}
    if (
        name in manager.sets
        or name in taken
        or await manager.hass.async_add_executor_job(
            any_exists, manager.patches_dir / name, manager.backup_root / name
        )
    ):
        raise EditError("name_exists", CONF_NAME)


async def async_load_diff(
    hass: HomeAssistant,
    target: str,
    *,
    url: str | None = None,
    pasted: str = "",
    file_id: str = "",
) -> PreparedDiff:
    """Fetch `url`, or take the pasted or uploaded diff, keeping the parts for `target`."""
    if (bool(url) + bool(pasted) + bool(file_id)) > 1:
        raise EditError("one_source")
    if url:
        text = await async_fetch(hass, url)
    elif pasted:
        text = pasted
    elif file_id:
        text = await hass.async_add_executor_job(_read_upload, hass, file_id)
    else:
        raise EditError("no_source")
    try:
        return await hass.async_add_executor_job(patchset.prepare_diff, text, target)
    except patchset.NothingForTarget as err:
        raise EditError("no_target_changes", detail=f"custom_components/{target}/") from err
    except (DiffError, patchset.PathRefused) as err:
        raise EditError("invalid_diff", detail=str(err)) from err


async def async_save(
    manager: PatchManager,
    name: str,
    updates: dict[str, object | None],
    diff: str | None,
    *,
    new: bool = False,
) -> None:
    """Write and apply a set. Keys missing from `updates` keep their current values."""
    if CONF_VERSIONS in updates:
        versions = updates[CONF_VERSIONS]
        if not isinstance(versions, str) or not patchset.valid_versions(versions):
            raise EditError("invalid_versions", CONF_VERSIONS)
    try:
        await manager.async_save_set(name, updates, diff, new=new)
    except NameTaken as err:
        raise EditError("name_exists") from err
    except DiffDoesNotApply as err:
        raise EditError("does_not_apply", detail=str(err)) from err
    except HomeAssistantError as err:
        raise EditError("save_failed", detail=str(err)) from err


async def async_fetch(hass: HomeAssistant, url: str) -> str:
    if not url.startswith(("https://", "http://")):
        raise EditError("cannot_fetch", CONF_SOURCE_URL, "only http and https links work")
    try:
        data = await async_download(
            hass, patchset.github_diff_url(url), max_bytes=FETCH_MAX_BYTES, seconds=FETCH_TIMEOUT
        )
    except (aiohttp.ClientError, TimeoutError, patchset.PatchSetError) as err:
        raise EditError("cannot_fetch", CONF_SOURCE_URL, str(err) or type(err).__name__) from err
    return patchset.decode_diff(data)


def _read_upload(hass: HomeAssistant, file_id: str) -> str:
    try:
        with process_uploaded_file(hass, file_id) as path, path.open("rb") as handle:
            # Twice the limit, for UTF-16; checked on the text below.
            data = handle.read(2 * FETCH_MAX_BYTES + 1)
    except (ValueError, OSError) as err:
        raise EditError("cannot_read_file", CONF_DIFF_FILE, str(err)) from err
    utf16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    if len(data) > (2 if utf16 else 1) * FETCH_MAX_BYTES:
        raise EditError(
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


def discard_upload(hass: HomeAssistant, file_id: str) -> None:
    try:
        with process_uploaded_file(hass, file_id):
            pass
    except ValueError, OSError:
        pass  # Already read or never existed; otherwise file_upload clears it on stop.
