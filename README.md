# code-extensions

Two scripts for managing extensions across VS Code and its forks.

| Script | Purpose |
| --- | --- |
| `code_extensions.py` | Everything: list, verify, clean, sync, and marketplace switching |
| `legacy_cleaner.py` | The original cleaner, kept for reference. Superseded by `code_extensions.py clean`, which matches folders against `extensions.json` instead of extension ids |

## Setup

```sh
uv venv
```

No dependencies — everything is stdlib. Run with:

```sh
uv run code_extensions.py <command>
```

The script also carries PEP 723 metadata, so `uv run code_extensions.py` works
from any directory without the venv.

## Editor detection

Forks are discovered automatically by reading each app's `product.json`, which
supplies the CLI name (`applicationName`) and user-data folder (`dataFolderName`).
Nothing is hardcoded, so new forks are picked up without editing the script.

```sh
uv run code_extensions.py list
```

```
antigravity        Antigravity IDE
                   /Applications/Antigravity IDE.app/.../bin/antigravity-ide
                   /Users/you/.antigravity-ide/extensions
                   39 installed
devin              Devin
                   /Users/you/.devin/extensions
                   28 installed, 14 orphan
vscode             Visual Studio Code
                   /Users/you/.vscode/extensions
                   44 installed
```

Anything not auto-detected can be registered manually:

```sh
uv run code_extensions.py --editor myfork=/path/to/bin/myfork list
```

## Verifying what is actually installed

Presence of a folder in the extensions directory does **not** mean an extension is
installed. `verify` cross-checks three sources — the editor's `--list-extensions`
output, its `extensions.json` registry, and the folders on disk:

```sh
uv run code_extensions.py verify           # every editor
uv run code_extensions.py verify devin --show-ok
```

| Bucket | Meaning |
| --- | --- |
| `ok` | Reported by the editor, registered, and backed by a folder with a `package.json` |
| `ghost` | The editor reports it, but no usable folder backs it |
| `broken` | In `extensions.json`, but the folder is missing or has no `package.json` |
| `unused` | Folders on disk the editor does not load — what `clean` removes |

Exit code is non-zero if anything other than `ok` is found.

## Cleaning

```sh
uv run code_extensions.py clean --dry-run     # every editor
uv run code_extensions.py clean devin         # one editor
```

A folder is in use **only** if it is some `extensions.json` entry's
`relativeLocation`. That is stricter than matching on extension id, and catches
two cases id-level matching misses:

- **stale versions** of a still-installed extension
  (`charliermarsh.ruff-2026.68.0` lingering beside `…-2026.70.0`)
- **duplicate folders for the same version** that differ only by target-platform
  suffix (`ms-python.python-2026.4.0-universal` beside `…-darwin-arm64`)

Each folder is reported with why it is dead — `uninstalled, pending deletion`
(the editor's own `.obsolete` ledger), `superseded by <folder>`, or
`not installed`. Deleted folders are also dropped from `.obsolete` so that
ledger does not grow forever.

To sync and sweep in one pass:

```sh
uv run code_extensions.py sync --from vscode --to devin --prune --clean
```

### Safety

Cleaning is driven by `extensions.json`. If that evidence is unreliable every
folder would look unused, so the script **refuses to delete anything** when:

- the editor CLI cannot be run (installed state unconfirmable)
- `extensions.json` is missing, empty, or unparseable
- `extensions.json` disagrees with the CLI about what is installed
- an `extensions.json` entry does not name its folder
- none of the registered folders exist on disk
- another profile's `extensions.json` cannot be read, or the editor's settings
  folder (where profiles live) cannot be found. `VSCODE_APPDATA` is honored

Profiles share one extensions directory, so folders registered by any profile
(`User/profiles/*/extensions.json`) count as in use.

It also only ever deletes plain folder names resolving to a direct child of the
extensions directory — absolute paths, `..`, and separators are rejected — and
unlinks symlinks rather than following them.

## Marketplace gallery

Forks ship their own marketplace — Devin uses `marketplace.windsurf.com`,
Antigravity uses Open VSX, Cursor uses `marketplace.cursorapi.com` — which is why
some extensions cannot be installed when syncing from VS Code. The `gallery`
command repoints a fork at Microsoft's marketplace by rewriting
`extensionsGallery` in its `product.json`.

```sh
uv run code_extensions.py gallery                              # show current (all editors)
uv run code_extensions.py gallery devin --set vscode --dry-run
uv run code_extensions.py gallery devin antigravity --set vscode
uv run code_extensions.py gallery devin --restore              # undo
```

The whole `extensionsGallery` block is **replaced**, not merged — leaving a
fork's own `resourceUrlTemplate` or `controlUrl` behind would keep routing
downloads through its vendor CDN. For `--set vscode` the URLs are copied from
your actual VS Code install when present, so they match the version you run,
falling back to built-in defaults otherwise.

`--set` and `--restore` need explicit editor names, and `--set vscode` never
patches a Microsoft build (VS Code, Insiders, Exploration), recognized by its
`applicationName` whatever name it was registered under. A dry run runs the
same checks as the real write.

The first write saves `product.json.orig` next to the original. It is replaced
only when the app has updated since (a different `commit`), so it always holds
the current build's factory file. `--restore` puts that file back byte for
byte (restoring the code signature), then deletes the backup. If the app has
updated since, `product.json` is already factory, so only the stale backup is
removed. Writes are atomic and preserve the file's tab
indentation.

### Caveats

- **Terms of use.** Microsoft's Marketplace terms limit access to Microsoft's own
  products, and Microsoft has cut off forks before (Cursor and Windsurf, 2025).
- **Some extensions still will not work.** Pylance, C/C++, and Remote-SSH check
  at runtime that they are running in genuine VS Code and refuse to load in a
  fork regardless of which gallery served them.
- **Editing a signed app bundle invalidates its code signature.** Both Devin and
  Antigravity ship valid Developer ID signatures; after patching, `codesign
  --verify` fails. The app still launches, but Gatekeeper may object if it ever
  re-evaluates.
- **App updates overwrite `product.json`.** Re-run the command after an update.
- Fully quit and reopen the editor for a change to take effect.

## Syncing

Only genuinely installed extensions are synced; stale folders are never propagated.

```sh
# Preview first — always safe
uv run code_extensions.py sync --from vscode --to devin --dry-run

# Multiple targets, or every other detected editor
uv run code_extensions.py sync --from vscode --to devin antigravity
uv run code_extensions.py sync --from vscode --to all

# Filter what moves
uv run code_extensions.py sync --from cursor --to vscode --include 'ms-python.*'
uv run code_extensions.py sync --from vscode --to devin --exclude '*theme*'

# Make the target's extension list match the source (uninstalls extras)
uv run code_extensions.py sync --from vscode --to devin --prune

# Install the source's exact versions instead of the latest
uv run code_extensions.py sync --from cursor --to vscode --pin-versions
```

By default the target's marketplace picks the version, usually the latest, and
extensions already installed on the target are left at their version. The plan
shows the source version for reference.

Notable flags:

- `--dry-run` — print the plan and exit
- `-y/--yes` — skip the confirmation prompt (required in non-interactive shells)
- `--prune` — uninstall target extensions the source does not have, within the
  same `--include`/`--exclude` scope. Refused if the source CLI cannot be run
- `--clean` — delete leftover folders on the targets afterwards (asks per editor
  unless `--yes`); runs even when nothing needs installing
- `--include-native` — also sync fork-native publishers (`codeium`, `anysphere`, …),
  which are skipped by default because they only exist in one fork's marketplace.
  An explicit `--include` match also overrides the skip
- `--pre-release` — prefer pre-release versions
- `--pin-versions` — install `id@version` from the source and verify the version.
  Extensions whose source version is unknown fail rather than install unpinned.
  Cannot be combined with `--pre-release`

The exit code is non-zero if any target's CLI fails, any install, removal or
verification fails, or cleanup does not complete.

After every sync the target's CLI is re-queried, so success is confirmed by the
editor itself rather than inferred from exit codes:

```
  Installing mikestead.dotenv ... done
  Verifying against devin-desktop --list-extensions ...
  OK  mikestead.dotenv 1.0.1
```

Forks commonly use Open VSX, which does not carry every Microsoft-published
extension. Those installs fail and are listed at the end of the run.

## Tests

```sh
uv run python -m unittest discover tests
```
