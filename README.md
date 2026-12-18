<img src="assets/icon.svg" width="64" height="64" alt="">

# Patch Manager

A Home Assistant custom integration that keeps local patches applied to custom integrations
installed from the Marketplace. The Marketplace overwrites your edits on every update. Patch Manager re-applies them from
unified diffs, and when an update breaks a diff it stops, writes nothing, and raises a repair
issue that names the failing hunk.

It only touches `/config/custom_components/<target>/`. Home Assistant Core and `site-packages`
are out of scope; [amitfin/patch](https://github.com/amitfin/patch) covers those.

## Install

Requires Home Assistant 2026.11 or newer, which has the Marketplace built in.

1. In Settings → Marketplace, add this repository as a custom repository (category:
   Integration) and install it.
2. Restart Home Assistant.
3. Settings → Devices & services → Add integration → Patch Manager.

## Adding a patch set

On the Patch Manager integration page, choose **Add patch set**. Pick the integration to patch,
then give one of a link, a pasted diff or a diff file (`.diff`, `.patch` or `.txt`).

- **A link** can be a GitHub pull request, commit or compare page, or any URL that serves a
  unified diff. For GitHub pages the `.diff` URL is fetched for you. The link is saved with the
  set but never fetched again on its own: to pick up upstream changes, open the set, choose
  **Reconfigure** and tick **Fetch the link again**.
- **Only files under `custom_components/<target>/` are kept.** Changes to tests, docs or CI in
  the same pull request are dropped, and the next step lists what was left out.
- **Versions** defaults to the installed version, `==<version>`. Widen it if the diff applies to
  more releases.

The set is applied when you save it. Replacing a set's diff reverts the old one first, then
applies the new one. A new diff is dry-run against the installed version first, and refused with
nothing changed if it doesn't apply. Editing only the settings of a set you reverted leaves it
reverted. Pasting or uploading a diff into an existing set clears its link, so a later refetch
can't overwrite it. Deleting the set reverts it and removes its folder; if it can't be reverted
(for example because a newer set changes the same files), the folder stays and a warning is
logged.

Sets added this way are written to `/config/patches/` like the ones below, so you can still edit
them by hand.

## Disable a patch set

To keep a patch for later, edit the set and turn off **Enabled**, or call
`patch_manager.update` with the set's `name` and `enabled: false`. Patch Manager restores
the original files if it has a matching backup. If prompted, restart Home Assistant to
unload the patched code.

The diff and settings stay on disk. Disabled sets skip checks, Marketplace previews and
even explicit apply requests across restarts and upgrades. Turn **Enabled** back on to
apply the patch again, subject to the version and compatibility checks.

For a hand-written set, call `patch_manager.revert` first if you need to undo an applied
patch. Then set `enabled: false` in `patch.yaml` and call `patch_manager.reload`. Reload
alone leaves installed files untouched. To resume, set `enabled: true`, reload and apply.

## Patch sets on disk

Each folder under `/config/patches/` with a `patch.yaml` is one patch set:

```
/config/patches/my_integration/
├── patch.yaml
└── 0001-fix-login.diff
```

```yaml
target: my_integration       # integration domain under custom_components/
versions: ">=1.4,<1.6"       # PEP 440 specifier, checked against the target's manifest.json
description: Retry the login once on a 401
enabled: true                # optional, defaults to true
auto_restart: false          # restart Home Assistant after a successful apply
# Optional overrides when discovery doesn't work:
# update_entity: update.my_integration_update
# repository: someone/my_integration
# Set by the UI for sets added from a link; only fetched when you ask:
# source_url: https://github.com/someone/my_integration/pull/7
```

The `*.diff` files are ordinary `git diff` output with paths relative to `/config`, applied with
`-p1` in filename order. Make one from a git checkout of the integration:

```sh
git diff > /config/patches/my_integration/0001-fix-login.diff
```

The paths must start with `custom_components/<target>/`. Patch Manager refuses renames, mode
changes and binary diffs rather than half-applying them. A diff may edit the target's
`manifest.json`, but not its `version`: the version gate, backups and revert all depend on it.

## How applying works

- The applier is pure Python; no `patch` binary runs. Context has to match exactly. A hunk may
  sit at a different line number than its header says (an offset), but Patch Manager never
  fuzzes context.
- Each set applies in full or not at all. Every diff is applied in memory first, and files are
  written only once all of them fit. If a write fails partway, the files already written are
  restored.
- Before writing, the original files go to `/config/.storage/patch_manager/<name>/`. That
  backup stays until a later apply succeeds on a different target version.
- If a set reverses cleanly, it is already in place: the status is `applied` and nothing is
  written. A set that gained a new diff after the others were applied writes only the new one.
- If the installed version is outside `versions`, the set is skipped with `version_mismatch`.

## When it runs

- **Startup.** Every enabled set is checked and pending ones are applied.
- **After a Marketplace update.** When the target's `update.*` entity reports a new `installed_version`,
  Patch Manager waits until `manifest.json` on disk shows that version (up to 5 minutes), then
  applies.
- **Before a Marketplace update.** When `latest_version` changes, Patch Manager downloads that
  release's source archive from GitHub, dry-runs the set against it in memory, and records
  `will_apply` or `will_break`. A `will_break` result sets the sensor to `will_break` and raises
  a repair issue before you click Update.
- **On demand,** through the services below.

The Marketplace doesn't put the integration domain on its update entities, so Patch Manager
finds the entity by reading the Marketplace's repository list, which is internal to it. If
discovery stops working, set `update_entity` in `patch.yaml`.

## Restarts

Python has already imported most integrations by the time Patch Manager writes, so patched
files usually take effect on the next restart. If the target module is loaded when a set is
written:

- with `auto_restart: true`, Patch Manager calls `homeassistant.restart`, at most once per boot.
  If the same set (same diffs, same target version) needs applying again after the restart it
  triggered, something is undoing the patch on every boot. Patch Manager doesn't restart a
  second time and raises a "keeps being re-applied" repair issue instead.
- otherwise, it raises a "restart needed" repair issue. Submitting the repair restarts Home
  Assistant.

## Status

One sensor per set, `sensor.patch_<name>`, with state `disabled`, `applied`, `pending`, `failed`,
`version_mismatch` or `will_break`. Attributes include the target version, the diffs, the
failing diff/file/hunk, the last run and action, whether a restart is pending, and the latest
pre-flight result.

Repair issues appear for `failed`, `version_mismatch`, `will_break`, restart needed and the
restart loop. Every apply and revert adds a logbook entry.

## Services

| Service | What it does |
| --- | --- |
| `patch_manager.check` | Dry run. Reports status and writes nothing. Returns per-set status as response data. |
| `patch_manager.apply` | Applies pending sets. |
| `patch_manager.revert` | Restores the backed-up originals. See below for when it refuses. |
| `patch_manager.reload` | Re-reads `/config/patches` and checks every set. It doesn't apply anything. |
| `patch_manager.get` | Returns one set's status, settings and diff text. |
| `patch_manager.create` | Adds a set the way the add form does, from `diff` text or a `source_url`, and applies it. |
| `patch_manager.update` | Changes a set's `enabled` flag, diff, link, `versions`, `description` or `auto_restart`. Fields you leave out keep their values. |
| `patch_manager.remove` | Reverts a set and deletes it. |

`check`, `apply` and `revert` take an optional `name` (one or more set folder names); without
it they act on every set. The others take a single `name`. Every service is admin-only.

`create` checks the diff against the installed files before it writes anything, the same as
the form. Without `versions`, the set is pinned to the installed version. Sets it adds show up
under the integration like ones added from the UI. `update` and `remove` only work on those
sets; edit a folder you wrote by hand directly.

Revert rules:

- Without `name`, sets with nothing to revert (never applied, or no backup) are skipped.
  Naming such a set is an error.
- Sets that wrote the same files are undone newest first. Reverting an older one alone is
  refused while a newer one that touched the same files is still applied, because restoring
  the older backup would drop the newer changes.
- If the target was updated since a set was applied, there is nothing to restore and revert
  refuses.
- A reverted set stays reverted across restarts, so startup and Marketplace-update triggers leave it
  alone. It comes back when you call `apply` or when the target's version changes.

## AI agents and MCP

Patch Manager registers an LLM API called "Patch Manager" whose tools call the services above:

- `list_integrations`
- `list_patch_sets`
- `get_patch_set`
- `create_patch_set`
- `update_patch_set`
- `remove_patch_set`
- `apply_patch_sets`
- `revert_patch_sets`

To give an MCP client these tools, open the Model Context Protocol Server integration's
options and select Patch Manager alongside Assist. A conversation agent can use them the
same way. The tools only run for admin users. Applying a set restarts Home Assistant only when
the set has `auto_restart` on, as it does from the UI. In the MCP Server's read-only mode,
clients only see `list_integrations`, `list_patch_sets` and `get_patch_set`.

## Diagnostics

The config entry's diagnostics list each set's metadata, file paths, diff SHA-256 hashes and
status. Diff contents are never included.

## Development

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

`tests/fixtures/acme/` holds two releases of a small made-up integration and a `git diff`
against the newer one. The tests check that the diff produces git's exact post-image on 1.1.0,
reports `applied` on a second run, and fails cleanly on 1.0.0. Ruff excludes that folder because
the tests depend on its bytes.
