"""Constants for Patch Manager."""

from typing import Final

DOMAIN: Final = "patch_manager"
MARKETPLACE_DOMAIN: Final = "marketplace"

PATCHES_FOLDER: Final = "patches"
STORAGE_KEY: Final = f"{DOMAIN}.state"
STORAGE_VERSION: Final = 1

STATE_APPLIED: Final = "applied"
STATE_DISABLED: Final = "disabled"
STATE_PENDING: Final = "pending"
STATE_FAILED: Final = "failed"
STATE_VERSION_MISMATCH: Final = "version_mismatch"
STATE_WILL_BREAK: Final = "will_break"
STATES: Final = [
    STATE_APPLIED,
    STATE_DISABLED,
    STATE_PENDING,
    STATE_FAILED,
    STATE_VERSION_MISMATCH,
    STATE_WILL_BREAK,
]

PREFLIGHT_WILL_APPLY: Final = "will_apply"
PREFLIGHT_WILL_BREAK: Final = "will_break"
PREFLIGHT_UNKNOWN: Final = "unknown"

SERVICE_CHECK: Final = "check"
SERVICE_APPLY: Final = "apply"
SERVICE_REVERT: Final = "revert"
SERVICE_RELOAD: Final = "reload"
SERVICE_GET: Final = "get"
SERVICE_CREATE: Final = "create"
SERVICE_UPDATE: Final = "update"
SERVICE_REMOVE: Final = "remove"
ATTR_NAME: Final = "name"

SUBENTRY_PATCH_SET: Final = "patch_set"
CONF_SOURCE_URL: Final = "source_url"
CONF_DIFF: Final = "diff"
CONF_DIFF_FILE: Final = "diff_file"
CONF_REFETCH: Final = "refetch"
CONF_VERSIONS: Final = "versions"
CONF_AUTO_RESTART: Final = "auto_restart"

SIGNAL_SETS_CHANGED: Final = f"{DOMAIN}_sets_changed"
SIGNAL_STATUS_UPDATED: Final = f"{DOMAIN}_status_updated"

# Issue ids are f"{set name}_{suffix}".
ISSUE_FAILED: Final = "failed"
ISSUE_VERSION_MISMATCH: Final = "version_mismatch"
ISSUE_WILL_BREAK: Final = "will_break"
ISSUE_RESTART_REQUIRED: Final = "restart_required"
ISSUE_RESTART_LOOP: Final = "restart_loop"
ISSUES: Final = (
    ISSUE_FAILED,
    ISSUE_VERSION_MISMATCH,
    ISSUE_WILL_BREAK,
    ISSUE_RESTART_REQUIRED,
    ISSUE_RESTART_LOOP,
)

# After the Marketplace reports a new installed_version, how long to wait for the manifest
# on disk to catch up before giving up.
UPDATE_SETTLE_TIMEOUT: Final = 300
UPDATE_POLL_INTERVAL: Final = 2

PREFLIGHT_MAX_BYTES: Final = 50 * 1024 * 1024
PREFLIGHT_TIMEOUT: Final = 60

FETCH_MAX_BYTES: Final = 5 * 1024 * 1024
FETCH_TIMEOUT: Final = 30
