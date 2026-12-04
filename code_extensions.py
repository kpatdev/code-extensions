#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""
VS Code Extension Sync

Syncs *installed* extensions between VS Code and any VS Code fork
(Cursor, Devin, Antigravity, VSCodium, Windsurf, Trae, ...).

Forks are discovered automatically by reading each app's `product.json`,
which supplies the CLI name (`applicationName`) and the user-data folder
(`dataFolderName`), so new forks work without touching this file.

"Installed" is verified against the editor's own CLI and its
`extensions.json` registry -- not merely by the presence of a folder in the
extensions directory. The `clean` command deletes the folders left behind,
matching on each registry entry's `relativeLocation` so that stale versions and
duplicate target-platform folders are caught too.

Usage:
    uv run code_extensions.py list
    uv run code_extensions.py verify
    uv run code_extensions.py verify vscode --show-ok
    uv run code_extensions.py clean --dry-run
    uv run code_extensions.py gallery devin --set vscode --dry-run
    uv run code_extensions.py sync --from vscode --to devin --dry-run
    uv run code_extensions.py sync --from vscode --to all
    uv run code_extensions.py sync --from devin --to vscode --prune --clean

Author:
    KSP (companion to legacy_cleaner.py by Lakshit Somani)
"""

from __future__ import annotations

import argparse
import fnmatch
import glob
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

#: `publisher.name@version` as printed by `--list-extensions --show-versions`.
#: The version is required so stray dotted log lines (`app.asar`) do not parse.
EXTENSION_LINE_RE = re.compile(r"^[A-Za-z0-9][\w-]*\.[\w.-]+@[\w.+-]+$")

#: Extension folder names look like `publisher.name-1.2.3` or
#: `publisher.name-1.2.3-universal` (target-platform suffix).
FOLDER_RE = re.compile(r"^(?P<id>.+?)-(?P<version>\d+\.\d+\.\d+.*)$")

#: Editor-native extensions that only exist in that fork's own marketplace.
#: Skipped when syncing unless --include-native is passed.
NATIVE_PUBLISHERS = frozenset(
    {"codeium", "windsurf", "anysphere", "cursor", "devin", "antigravity", "google"}
)

#: Friendlier keys for the forks people actually name out loud.
KEY_ALIASES = {
    "code": "vscode",
    "code-insiders": "vscode-insiders",
    "code-exploration": "vscode-exploration",
    "codium": "vscodium",
    "antigravity-ide": "antigravity",
    "devin-desktop": "devin",
}

#: Where app bundles / installs live, per platform.
APP_SEARCH_GLOBS = {
    "darwin": [
        "/Applications/*.app",
        "~/Applications/*.app",
        "/Applications/*/*.app",
    ],
    "linux": [
        "/usr/share/*/resources/app",
        "/opt/*/resources/app",
        "/usr/lib/*/resources/app",
        "~/.local/share/*/resources/app",
    ],
    "win32": [
        "~/AppData/Local/Programs/*/resources/app",
        "C:/Program Files/*/resources/app",
    ],
}

LIST_TIMEOUT = 120
INSTALL_TIMEOUT = 600


# --------------------------------------------------------------------------- #
# Terminal helpers
# --------------------------------------------------------------------------- #


class C:
    """ANSI colours, blanked out when stdout is not a TTY or NO_COLOR is set."""

    enabled = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    @classmethod
    def _w(cls, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if cls.enabled else text

    @classmethod
    def bold(cls, t: str) -> str:
        return cls._w("1", t)

    @classmethod
    def dim(cls, t: str) -> str:
        return cls._w("2", t)

    @classmethod
    def green(cls, t: str) -> str:
        return cls._w("32", t)

    @classmethod
    def yellow(cls, t: str) -> str:
        return cls._w("33", t)

    @classmethod
    def red(cls, t: str) -> str:
        return cls._w("31", t)

    @classmethod
    def cyan(cls, t: str) -> str:
        return cls._w("36", t)


def heading(text: str) -> None:
    print(f"\n{C.bold(text)}\n{C.dim('-' * len(text))}")


# --------------------------------------------------------------------------- #
# Editor discovery
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Editor:
    """A VS Code-family editor installed on this machine."""

    key: str
    name: str
    cli: Path
    data_folder: str
    #: Settings folder (`~/Library/Application Support/Code` etc), when known.
    user_data_dir: Path | None = None
    product_json: Path | None = None
    #: Overrides `~/<data_folder>/extensions`; used by tests.
    extensions_root: Path | None = None

    @property
    def extensions_dir(self) -> Path:
        if self.extensions_root is not None:
            return self.extensions_root
        return Path.home() / self.data_folder / "extensions"

    @property
    def profiles_dir(self) -> Path | None:
        return self.user_data_dir / "User" / "profiles" if self.user_data_dir else None

    def __str__(self) -> str:
        return f"{self.name} ({self.key})"


def _app_roots() -> list[Path]:
    """Candidate directories that may contain a `product.json`."""
    patterns = APP_SEARCH_GLOBS.get(sys.platform, APP_SEARCH_GLOBS["linux"])
    roots: list[Path] = []
    for pattern in patterns:
        try:
            roots.extend(sorted(map(Path, glob.glob(os.path.expanduser(pattern)))))
        except OSError:
            continue
    return roots


def _product_json_for(root: Path) -> Path | None:
    """Locate product.json inside an app bundle or install root."""
    for candidate in (
        root / "Contents" / "Resources" / "app" / "product.json",  # macOS bundle
        root / "product.json",  # Linux/Windows resources/app
        root / "resources" / "app" / "product.json",
    ):
        if candidate.is_file():
            return candidate
    return None


def _cli_for(product_json: Path, application_name: str) -> Path | None:
    """Find the `bin/<applicationName>` launcher next to product.json."""
    app_dir = product_json.parent
    names = [application_name]
    if sys.platform == "win32":
        names = [f"{application_name}.cmd", f"{application_name}.exe", application_name]

    for name in names:
        for candidate in (app_dir / "bin" / name, app_dir.parent / "bin" / name):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate

    # Fall back to whatever is on PATH under that name.
    from shutil import which

    found = which(application_name)
    return Path(found) if found else None


def _user_data_dir(name_short: str | None) -> Path | None:
    """Where the editor keeps settings and profiles, named after `nameShort`."""
    if not name_short:
        return None
    if os.environ.get("VSCODE_APPDATA"):  # VS Code's own override of the base.
        base = Path(os.environ["VSCODE_APPDATA"])
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / name_short


def _slugify(application_name: str) -> str:
    return KEY_ALIASES.get(application_name, application_name.lower())


def discover_editors(extra: dict[str, str] | None = None) -> dict[str, Editor]:
    """
    Find every installed VS Code-family editor.

    Each editor is identified by its own `product.json`, so forks that did not
    exist when this script was written are picked up automatically.
    """
    editors: dict[str, Editor] = {}

    for root in _app_roots():
        product_json = _product_json_for(root)
        if product_json is None:
            continue
        try:
            product = json.loads(product_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue

        application_name = product.get("applicationName")
        data_folder = product.get("dataFolderName")
        if not application_name or not data_folder:
            continue  # Not a VS Code-family editor.

        cli = _cli_for(product_json, application_name)
        if cli is None:
            continue

        key = _slugify(application_name)
        editors.setdefault(
            key,
            Editor(
                key=key,
                name=product.get("nameLong") or application_name,
                cli=cli,
                data_folder=data_folder,
                user_data_dir=_user_data_dir(product.get("nameShort")),
                product_json=product_json,
            ),
        )

    for key, cli_path in (extra or {}).items():
        cli = Path(os.path.expanduser(cli_path))
        if not cli.is_file():
            raise SystemExit(f"error: --editor {key}: no such CLI: {cli}")
        product_json, product = _product_near(cli)
        editors[key] = Editor(
            key=key,
            name=key,
            cli=cli,
            data_folder=product.get("dataFolderName") or f".{key}",
            user_data_dir=_user_data_dir(product.get("nameShort")),
            product_json=product_json,
        )

    return dict(sorted(editors.items()))


def _product_near(cli: Path) -> tuple[Path | None, dict]:
    """Best-effort product.json lookup for a manually supplied CLI path."""
    for parent in cli.resolve().parents:
        for candidate in (parent / "product.json", parent / "resources" / "app" / "product.json"):
            if candidate.is_file():
                try:
                    return candidate, json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    return candidate, {}
    return None, {}


def resolve_editor(token: str, editors: dict[str, Editor]) -> Editor:
    """Resolve a user-supplied name to an editor, tolerating partial matches."""
    token = token.strip().lower()
    if token in editors:
        return editors[token]

    matches = [
        editor
        for editor in editors.values()
        if token in (editor.key, editor.name.lower(), editor.cli.name)
        or editor.key.startswith(token)
        or token in editor.name.lower().replace(" ", "")
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(m.key for m in matches)
        raise SystemExit(f"error: '{token}' is ambiguous; matches: {names}")

    known = ", ".join(editors) or "none detected"
    raise SystemExit(f"error: unknown editor '{token}'. Detected: {known}")


# --------------------------------------------------------------------------- #
# Extension state
# --------------------------------------------------------------------------- #


@dataclass
class ExtensionState:
    """Cross-checked view of one editor's extensions."""

    editor: Editor
    cli_versions: dict[str, str] = field(default_factory=dict)
    registry: dict[str, dict] = field(default_factory=dict)
    #: Every entry in the default extensions.json, duplicates included.
    registry_entries: list[dict] = field(default_factory=list)
    #: Entries from other profiles' extensions.json. Profiles share the
    #: extensions directory, so their folders are in use too.
    profile_entries: list[dict] = field(default_factory=list)
    profile_error: str = ""
    folders: dict[str, list[str]] = field(default_factory=dict)
    unparsed_folders: list[str] = field(default_factory=list)
    obsolete: set[str] = field(default_factory=set)
    cli_ok: bool = True
    cli_error: str = ""

    @property
    def installed(self) -> set[str]:
        """
        Extension ids that are genuinely installed.

        The CLI is authoritative; extensions.json is the fallback for when the
        CLI cannot be run (editor mid-update, sandboxed, etc).
        """
        return set(self.cli_versions) if self.cli_ok else set(self.registry)

    @property
    def live_folders(self) -> set[str]:
        """
        Folder names the editor actually loads.

        `relativeLocation` is the only authoritative answer: an extension can
        have several folders on disk for the same version (differing only by
        target-platform suffix), and only the registered one is used. Every
        profile's registry counts, since profiles share the directory.
        """
        names = {entry_folder(e) for e in self.registry_entries + self.profile_entries}
        names.discard(None)
        return names  # type: ignore[return-value]

    @property
    def unresolved_entries(self) -> list[str]:
        """Registry entries whose folder cannot be determined."""
        return [
            (e.get("identifier") or {}).get("id") or "?"
            for e in self.registry_entries + self.profile_entries
            if entry_folder(e) is None
        ]

    def registered_folder(self, ext_id: str) -> str | None:
        entry = self.registry.get(ext_id)
        return entry_folder(entry) if entry else None

    def source_version(self, ext_id: str) -> str:
        if ext_id in self.cli_versions:
            return self.cli_versions[ext_id]
        return str((self.registry.get(ext_id) or {}).get("version") or "")

    @property
    def all_folders(self) -> list[str]:
        every = [f for names in self.folders.values() for f in names]
        return sorted(every + self.unparsed_folders)


def entry_folder(entry: dict) -> str | None:
    """The folder name an extensions.json entry points at, if it names one."""
    relative = entry.get("relativeLocation")
    if isinstance(relative, str) and relative:
        return relative
    location = entry.get("location")
    if isinstance(location, dict):
        location = location.get("fsPath") or location.get("path")
    if isinstance(location, str) and location:
        return Path(location).name or None
    return None


def run_cli(editor: Editor, args: list[str], timeout: int) -> subprocess.CompletedProcess:
    """
    Invoke an editor CLI.

    stderr is captured separately because some forks (Antigravity) write
    service-registration warnings there on every run.
    """
    return subprocess.run(
        [str(editor.cli), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def read_cli_extensions(editor: Editor) -> tuple[dict[str, str], str]:
    """Return {extension_id: version} from `--list-extensions --show-versions`."""
    try:
        proc = run_cli(editor, ["--list-extensions", "--show-versions"], LIST_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {}, f"timed out after {LIST_TIMEOUT}s"
    except OSError as exc:
        return {}, str(exc)

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        return {}, detail[-1] if detail else f"exit code {proc.returncode}"

    versions: dict[str, str] = {}
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if not EXTENSION_LINE_RE.match(line):
            continue  # Drop fork logging noise interleaved with real output.
        ext_id, _, version = line.partition("@")
        versions[ext_id.lower()] = version
    return versions, ""


def _read_entries(path: Path) -> list[dict]:
    """Parse one extensions.json. Raises OSError/ValueError if unusable."""
    entries = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError("not a JSON list")
    return [e for e in entries if isinstance(e, dict)]


def read_registry(editor: Editor) -> list[dict]:
    """Parse `extensions.json`, the editor's own record of what it installed."""
    path = editor.extensions_dir / "extensions.json"
    try:
        return _read_entries(path)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        print(C.yellow(f"warning: could not read {path}: {exc}"), file=sys.stderr)
        return []


def index_registry(entries: list[dict]) -> dict[str, dict]:
    registry: dict[str, dict] = {}
    for entry in entries:
        ext_id = str((entry.get("identifier") or {}).get("id") or "").lower()
        if ext_id:
            registry[ext_id] = entry
    return registry


#: Profile subfolders that hold extension data, never a profile registry.
PROFILE_SKIP_DIRS = frozenset({"globalStorage", "workspaceStorage", "snippets", "History"})


def _subdirs(path: Path) -> list[Path]:
    """
    Child directories of path. Raises OSError rather than hiding it.

    Symlinks are followed (a profile may live elsewhere; depth is capped at
    two levels, so a loop cannot recurse). A dangling link raises, since its
    profile's extensions cannot be checked.
    """
    found: list[Path] = []
    with os.scandir(path) as it:
        for e in it:
            if e.name in PROFILE_SKIP_DIRS:
                continue
            if e.is_symlink():
                os.stat(e.path)  # FileNotFoundError for a dangling link
            if e.is_dir():
                found.append(Path(e.path))
    return sorted(found)


def read_profile_entries(editor: Editor) -> tuple[list[dict], str]:
    """
    Collect extensions.json entries from every non-default profile.

    Profiles live at `User/profiles/<id>/` (or one level deeper, such as
    `builtin/agents`). Only those two levels are checked, so files extensions
    write under globalStorage are never mistaken for a registry. Any folder
    that cannot be scanned is an error, so cleaning fails closed.

    Returns (entries, error). A profile without its own extensions.json uses
    the default profile's extensions and contributes nothing.
    """
    root = editor.profiles_dir
    if root is None or editor.user_data_dir is None:
        return [], "settings folder unknown; cannot check other profiles' extensions"
    # If the settings folder itself is missing, the guess is wrong (portable
    # mode, --user-data-dir, ...) and profiles could be anywhere.
    user = editor.user_data_dir / "User"
    try:
        user.stat()
    except OSError:
        return [], f"settings folder {user} not found; cannot check other profiles' extensions"
    try:
        root.stat()
    except FileNotFoundError:
        if root.is_symlink():  # Dangling link: the profiles exist somewhere.
            return [], f"profiles folder {root} is a broken symlink"
        return [], ""
    except OSError as exc:
        return [], f"could not scan profiles in {root}: {exc}"

    entries: list[dict] = []
    try:
        for profile in _subdirs(root):
            _read_profile_registry(profile / "extensions.json", entries)
            for nested in _subdirs(profile):
                _read_profile_registry(nested / "extensions.json", entries)
    except (OSError, ValueError) as exc:
        return [], f"could not read profiles in {root}: {exc}"
    return entries, ""


def _read_profile_registry(path: Path, entries: list[dict]) -> bool:
    """Append a registry's entries. False if absent; raises if unreadable."""
    try:
        entries.extend(_read_entries(path))
    except FileNotFoundError:
        return False
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return True


def read_folders(editor: Editor) -> tuple[dict[str, list[str]], list[str]]:
    """Map extension id -> folder names present on disk."""
    folders: dict[str, list[str]] = {}
    unparsed: list[str] = []
    try:
        children = sorted(editor.extensions_dir.iterdir())
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return folders, unparsed

    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        match = FOLDER_RE.match(child.name)
        if match:
            folders.setdefault(match.group("id").lower(), []).append(child.name)
        else:
            unparsed.append(child.name)
    return folders, unparsed


def read_obsolete(editor: Editor) -> set[str]:
    """
    Parse `.obsolete`: folders the editor has uninstalled but not yet deleted.

    Keyed by folder name, not extension id.
    """
    path = editor.extensions_dir / ".obsolete"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return set()
    return {name for name, flag in data.items() if flag} if isinstance(data, dict) else set()


def inspect(editor: Editor) -> ExtensionState:
    """Gather CLI, registry, and on-disk views of one editor's extensions."""
    versions, error = read_cli_extensions(editor)
    folders, unparsed = read_folders(editor)
    entries = read_registry(editor)
    profile_entries, profile_error = read_profile_entries(editor)
    return ExtensionState(
        editor=editor,
        cli_versions=versions,
        registry=index_registry(entries),
        registry_entries=entries,
        profile_entries=profile_entries,
        profile_error=profile_error,
        folders=folders,
        unparsed_folders=unparsed,
        obsolete=read_obsolete(editor),
        cli_ok=not error,
        cli_error=error,
    )


def has_manifest(editor: Editor, folder: str) -> bool:
    """An extension folder is only usable if it carries a package.json."""
    return (editor.extensions_dir / folder / "package.json").is_file()


def classify(state: ExtensionState) -> dict[str, list[str]]:
    """
    Sort every extension id into a health bucket.

    ok        installed, and the folder the editor loads has a manifest
    ghost     the editor reports it, but no usable folder backs it
    orphan    a folder is sitting on disk that the editor does not use
    broken    registered in extensions.json, but its folder is missing/invalid

    Only the registered folder (`relativeLocation`) counts: a stale older
    version on disk does not make an extension healthy. When the CLI cannot
    be run, extensions.json is the record of what is installed.
    """
    buckets: dict[str, list[str]] = {"ok": [], "ghost": [], "orphan": [], "broken": []}
    editor = state.editor
    installed = state.installed
    all_ids = installed | set(state.registry) | set(state.folders)

    live = state.live_folders
    for ext_id in sorted(all_ids):
        if ext_id in state.registry:
            # A registry entry that names no folder is unhealthy; never fall
            # back to whatever same-id folder happens to be on disk.
            registered = state.registered_folder(ext_id)
            usable = registered is not None and has_manifest(editor, registered)
        else:
            usable = any(has_manifest(editor, f) for f in state.folders.get(ext_id, []))

        if ext_id in installed and usable:
            buckets["ok"].append(ext_id)
        elif state.cli_ok and ext_id in installed:
            buckets["ghost"].append(ext_id)
        elif ext_id in state.registry:
            buckets["broken"].append(ext_id)
        elif any(f in live for f in state.folders.get(ext_id, [])):
            continue  # Installed in another profile, not an orphan.
        else:
            buckets["orphan"].append(ext_id)
    return buckets


# --------------------------------------------------------------------------- #
# Cleaning
# --------------------------------------------------------------------------- #


@dataclass
class Removable:
    """A folder on disk that the editor does not load."""

    folder: str
    ext_id: str
    reason: str


def clean_blocker(state: ExtensionState) -> str | None:
    """
    Decide whether it is safe to delete anything for this editor.

    Deletion is driven by `extensions.json`. If that file is unreadable or
    disagrees with the CLI, every folder would look unused and a naive pass
    would wipe the whole directory -- so refuse instead.
    """
    if not state.cli_ok:
        return f"CLI unavailable ({state.cli_error}); cannot confirm what is installed"
    if not state.registry:
        return "extensions.json is missing or empty; cannot tell which folders are in use"
    if state.profile_error:
        return state.profile_error

    unregistered = set(state.cli_versions) - set(state.registry)
    if unregistered:
        sample = ", ".join(sorted(unregistered)[:3])
        return f"extensions.json disagrees with the CLI about {len(unregistered)} extension(s): {sample}"

    unresolved = state.unresolved_entries
    if unresolved:
        sample = ", ".join(sorted(unresolved)[:3])
        return f"{len(unresolved)} extensions.json entry(s) name no folder: {sample}"

    live = state.live_folders
    if not live:
        return "extensions.json names no folders; cannot tell which folders are in use"
    if not live & set(state.all_folders):
        return "no registered folder exists on disk; the extensions directory looks wrong"
    return None


def find_removable(state: ExtensionState) -> list[Removable]:
    """
    List folders the editor does not load, with the reason each is dead.

    A folder is in use only if it is some registry entry's `relativeLocation`.
    That catches cases id-level matching misses: stale versions of a still
    installed extension, and duplicate folders for the same version that differ
    only by target-platform suffix.
    """
    live = state.live_folders
    installed = state.installed
    removable: list[Removable] = []

    for folder in state.all_folders:
        if folder in live:
            continue

        match = FOLDER_RE.match(folder)
        ext_id = match.group("id").lower() if match else folder

        if folder in state.obsolete:
            reason = "uninstalled, pending deletion"
        elif ext_id in installed:
            in_use = sorted(f for f in live if f.lower().startswith(f"{ext_id}-"))
            current = in_use[0] if in_use else "another folder"
            reason = f"superseded by {current}"
        else:
            reason = "not installed"
        removable.append(Removable(folder=folder, ext_id=ext_id, reason=reason))

    return removable


def delete_folder(editor: Editor, folder: str) -> str | None:
    """
    Delete one extension folder. Returns an error string, or None on success.

    Refuses to touch anything that resolves outside the extensions directory,
    and unlinks symlinks rather than following them.
    """
    import shutil

    root = editor.extensions_dir.resolve()

    # Reject anything that is not a plain folder name before touching the disk.
    separators = {os.path.sep, os.path.altsep} - {None}
    if (
        not folder
        or folder in {".", ".."}
        or os.path.isabs(folder)
        or any(sep in folder for sep in separators)
    ):
        return "refusing to delete unexpected path"

    target = editor.extensions_dir / folder

    if target.is_symlink():
        try:
            target.unlink()
            return None
        except OSError as exc:
            return str(exc)

    try:
        resolved = target.resolve()
    except OSError as exc:
        return str(exc)

    if resolved.parent != root:
        return f"refusing to delete outside {root}"
    if not resolved.is_dir():
        return "not a directory"

    try:
        shutil.rmtree(resolved)
    except OSError as exc:
        return str(exc)
    return None


def prune_obsolete_entries(editor: Editor, deleted: set[str]) -> None:
    """Drop deleted folders from `.obsolete` so the ledger does not grow forever."""
    path = editor.extensions_dir / ".obsolete"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return

    remaining = {k: v for k, v in data.items() if k not in deleted}
    if remaining == data:
        return

    try:
        if remaining:
            tmp = path.with_name(".obsolete.tmp")
            tmp.write_text(json.dumps(remaining), encoding="utf-8")
            tmp.replace(path)
        else:
            path.unlink()
    except OSError as exc:
        print(C.yellow(f"  warning: could not update .obsolete: {exc}"), file=sys.stderr)


def clean_editor(
    state: ExtensionState, dry_run: bool, assume_yes: bool, quiet_when_clean: bool = False
) -> tuple[int, int]:
    """Clean one editor. Returns (removed_count, failed_count)."""
    editor = state.editor
    blocker = clean_blocker(state)
    if blocker:
        heading(f"{editor.name}  [{editor.key}]")
        print(C.red(f"  Skipping cleanup: {blocker}"))
        return 0, 1

    removable = find_removable(state)
    if not removable:
        if not quiet_when_clean:
            heading(f"{editor.name}  [{editor.key}]")
            print(C.green("  Nothing to clean."))
        return 0, 0

    heading(f"{editor.name}  [{editor.key}]")
    print(C.dim(f"  {editor.extensions_dir}"))
    sizes = {r.folder: _folder_size(editor.extensions_dir / r.folder) for r in removable}
    print(f"  {len(removable)} unused folder(s), {_human(sum(sizes.values()))}")
    for item in removable:
        print(f"    {C.yellow('-')} {item.folder} {C.dim('(' + item.reason + ')')}")

    if dry_run:
        return 0, 0
    if not confirm(f"  Delete {len(removable)} folder(s) from {editor.name}?", assume_yes):
        print("  Skipped.")
        # A refusal for lack of a TTY is a failure, not a user's choice.
        return 0, (0 if sys.stdin.isatty() else 1)

    removed: set[str] = set()
    failed = 0
    for item in removable:
        error = delete_folder(editor, item.folder)
        if error:
            print(f"  {C.red('x')} {item.folder} {C.dim(error)}")
            failed += 1
        else:
            removed.add(item.folder)

    if removed:
        prune_obsolete_entries(editor, removed)
        freed = sum(sizes[f] for f in removed)
        print(f"  {C.green('Removed')} {len(removed)} folder(s), freed {_human(freed)}")
    return len(removed), failed


def _folder_size(path: Path) -> int:
    if path.is_symlink():
        return 0  # delete_folder only unlinks it.
    total = 0
    try:
        for root, _, files in os.walk(path, onerror=lambda _: None):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


# --------------------------------------------------------------------------- #
# Marketplace gallery
# --------------------------------------------------------------------------- #

#: Gallery keys worth copying between products. Anything else in a fork's
#: block (galleryId, vendor control URLs) must be dropped, not merged, or the
#: fork keeps resolving downloads through its own CDN.
GALLERY_KEYS = (
    "serviceUrl",
    "itemUrl",
    "publisherUrl",
    "resourceUrlTemplate",
    "extensionUrlTemplate",
    "controlUrl",
    "nlsBaseUrl",
)

GALLERY_PRESETS: dict[str, dict[str, str]] = {
    "vscode": {
        "serviceUrl": "https://marketplace.visualstudio.com/_apis/public/gallery",
        "itemUrl": "https://marketplace.visualstudio.com/items",
        "publisherUrl": "https://marketplace.visualstudio.com/publishers",
        "resourceUrlTemplate":
            "https://{publisher}.vscode-unpkg.net/{publisher}/{name}/{version}/{path}",
        "controlUrl": "https://main.vscode-cdn.net/extensions/marketplace.json",
    },
    "openvsx": {
        "serviceUrl": "https://open-vsx.org/vscode/gallery",
        "itemUrl": "https://open-vsx.org/vscode/item",
        "resourceUrlTemplate":
            "https://open-vsx.org/vscode/unpkg/{publisher}/{name}/{version}/{path}",
    },
}


def product_json_path(editor: Editor) -> Path | None:
    """Locate the product.json backing an editor's CLI."""
    if editor.product_json and editor.product_json.is_file():
        return editor.product_json
    for parent in editor.cli.resolve().parents:
        candidate = parent / "product.json"
        if candidate.is_file():
            return candidate
    return None


def read_product(path: Path) -> tuple[dict, str]:
    """Load product.json, returning the parsed document and its indent style."""
    text = path.read_text(encoding="utf-8")
    indent = "\t" if "\n\t" in text else "  "
    return json.loads(text), indent


#: Microsoft's own builds. They already use the Microsoft marketplace, and
#: --set vscode would only strip their extra gallery keys and break signing.
OFFICIAL_VSCODE_KEYS = ("vscode", "vscode-insiders", "vscode-exploration")


def gallery_preset(name: str, editors: dict[str, Editor]) -> tuple[dict[str, str], Path | None]:
    """
    Build the gallery block for a preset.

    For `vscode`, prefer copying the block out of a real VS Code install so the
    URLs always match what that version actually ships. If that install was
    itself repointed by this script, its factory backup is read instead.
    Returns the block and the product.json it came from, which must never be
    patched.
    """
    if name == "vscode":
        for key in OFFICIAL_VSCODE_KEYS:
            vscode = editors.get(key)
            path = product_json_path(vscode) if vscode else None
            if not path:
                continue
            try:
                product, _ = read_product(path)
            except (OSError, json.JSONDecodeError):
                continue
            # The live file first; the backup only if VS Code was repointed
            # and has not updated since (an older build's URLs may be stale).
            candidates = [product]
            backup = backup_path(path)
            try:
                original, _ = read_product(backup)
                if _build_id(original) == _build_id(product):
                    candidates.append(original)
            except (OSError, json.JSONDecodeError):
                pass
            for candidate in candidates:
                source = candidate.get("extensionsGallery") or {}
                copied = {k: source[k] for k in GALLERY_KEYS if source.get(k)}
                if "marketplace.visualstudio.com" in copied.get("serviceUrl", ""):
                    return copied, path.resolve()
    return dict(GALLERY_PRESETS[name]), None


def is_official_vscode(product: dict) -> bool:
    """True for Microsoft's own builds, whatever key they were registered under."""
    return _slugify(str(product.get("applicationName") or "")) in OFFICIAL_VSCODE_KEYS


def restore_is_stale(path: Path) -> bool:
    """True if the app updated since the backup, so restore only drops it."""
    try:
        return _build_id(read_product(backup_path(path))[0]) != _build_id(read_product(path)[0])
    except (OSError, json.JSONDecodeError):
        return False


def backup_path(path: Path) -> Path:
    return path.with_name("product.json.orig")


def _atomic_write_json(path: Path, data: dict, indent: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=indent, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _build_id(product: dict) -> tuple:
    return (product.get("commit"), product.get("version"))


def backup_status(path: Path) -> str | None:
    """None if a restorable backup exists, otherwise why it cannot be restored."""
    backup = backup_path(path)
    if backup.is_symlink() or (backup.exists() and not backup.is_file()):
        return f"{backup} is not a regular file; fix or remove it first"
    if not backup.is_file():
        return "no backup found; nothing to restore"
    try:
        read_product(backup)
    except (OSError, json.JSONDecodeError) as exc:
        return f"backup unreadable: {exc}"
    return None


def write_gallery(
    path: Path, gallery: dict[str, str] | None, dry_run: bool
) -> str | None:
    """
    Replace `extensionsGallery` in product.json, keeping a backup of the original.

    Passing gallery=None restores the backup byte for byte, then removes it.
    If the app updated since the backup (different commit/version), the
    current file is already factory, so only the stale backup is removed. Writes go through a temp file and an
    atomic replace so a crash cannot leave a truncated product.json.
    """
    backup = backup_path(path)
    try:
        product, indent = read_product(path)
    except (OSError, json.JSONDecodeError) as exc:
        return str(exc)

    if gallery is None:
        problem = backup_status(path)
        if problem:
            return problem
        original, _ = read_product(backup)
        if dry_run:
            return None
        try:
            if _build_id(original) != _build_id(product):
                # The app updated since --set, so product.json is already the
                # new factory file. Copying the old block back would regress it.
                backup.unlink()
                return None
            # Same build: put the factory bytes back exactly, so the original
            # file (and a code signature over it) is fully restored.
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(backup.read_bytes())
            tmp.replace(path)
            backup.unlink()
        except OSError as exc:
            return f"{exc} (try again with sudo, or the app may be read-only)"
        return None

    # Capture the factory file once. If the app has updated since the last
    # backup, the current file is the new factory original. An unreadable
    # backup is an error: overwriting it could lose the only factory copy.
    # This script never creates a symlink here, so any link (even a dangling
    # one, which exists() misses) is unexpected.
    if backup.is_symlink() or (backup.exists() and not backup.is_file()):
        return f"{backup} is not a regular file; fix or remove it first"
    refresh = not backup.is_file()
    if not refresh:
        try:
            refresh = _build_id(read_product(backup)[0]) != _build_id(product)
        except (OSError, json.JSONDecodeError) as exc:
            return f"backup {backup} is unreadable ({exc}); fix or remove it first"
    if dry_run:
        return None

    try:
        if refresh:
            # Bytes, not text: line endings must survive for an exact restore.
            tmp = backup.with_name(backup.name + ".tmp")
            tmp.write_bytes(path.read_bytes())
            tmp.replace(backup)
        product["extensionsGallery"] = gallery
        _atomic_write_json(path, product, indent)
    except OSError as exc:
        return f"{exc} (try again with sudo, or the app may be read-only)"
    return None


def describe_gallery(gallery: dict | None) -> list[str]:
    if not gallery:
        return [C.dim("  (no extensionsGallery configured)")]
    return [
        f"  {key:<22} {gallery[key]}"
        for key in ("serviceUrl", "itemUrl", "resourceUrlTemplate", "controlUrl")
        if gallery.get(key)
    ]


def cmd_gallery(args: argparse.Namespace, editors: dict[str, Editor]) -> int:
    if (args.set or args.restore) and not args.editors:
        raise SystemExit("error: name the editor(s) to change, e.g. `gallery devin --set vscode`")
    targets = (
        _unique([resolve_editor(t, editors) for t in args.editors])
        if args.editors
        else list(editors.values())
    )

    if not args.set and not args.restore:
        for editor in targets:
            heading(f"{editor.name}  [{editor.key}]")
            path = product_json_path(editor)
            if path is None:
                print(C.red("  product.json not found"))
                continue
            try:
                product, _ = read_product(path)
            except (OSError, json.JSONDecodeError) as exc:
                print(C.red(f"  could not read product.json: {exc}"))
                continue
            print(C.dim(f"  {path}"))
            for line in describe_gallery(product.get("extensionsGallery")):
                print(line)
            if backup_path(path).is_file():
                print(C.yellow("  modified by this script (backup present)"))
        return 0

    skipped = 0
    changes: list[tuple[Editor, Path, dict | None]] = []
    for editor in targets:
        path = product_json_path(editor)
        if path is None:
            print(C.red(f"{editor.key}: product.json not found; skipping"))
            skipped += 1
            continue
        try:
            product = read_product(path)[0]
        except (OSError, json.JSONDecodeError) as exc:
            print(C.red(f"{editor.key}: could not read product.json: {exc}; skipping"))
            skipped += 1
            continue
        if args.restore:
            gallery = None
        else:
            gallery, source_path = gallery_preset(args.set, editors)
            if args.set == "vscode" and (
                editor.key in OFFICIAL_VSCODE_KEYS
                or is_official_vscode(product)
                or path.resolve() == source_path
            ):
                print(C.yellow(f"{editor.key}: is a Microsoft VS Code build; skipping"))
                continue
            if product.get("extensionsGallery") == gallery:
                print(C.dim(f"{editor.key}: already uses the {args.set} marketplace"))
                continue
        # The same checks the real write runs, so a dry run cannot pass
        # where applying would fail.
        problem = write_gallery(path, gallery, dry_run=True)
        if problem:
            print(C.red(f"{editor.key}: {problem}; skipping"))
            skipped += 1
            continue
        changes.append((editor, path, gallery))

    if not changes:
        return 1 if skipped else 0

    label = "factory default" if args.restore else f"the {args.set} marketplace"
    heading(f"Repointing {len(changes)} editor(s) to {label}")
    for editor, path, gallery in changes:
        print(f"\n{C.bold(editor.name)}")
        print(C.dim(f"  {path}"))
        if args.restore and restore_is_stale(path):
            print(f"  {C.green('->')} app updated since --set; product.json is already "
                  "factory, only the stale product.json.orig is removed")
        elif args.restore:
            original = read_product(backup_path(path))[0].get("extensionsGallery")
            print(f"  {C.green('->')} restore product.json byte for byte from product.json.orig")
            for line in describe_gallery(original):
                print(f"  {C.green('->')}{line}")
        else:
            for line in describe_gallery(gallery):
                print(f"  {C.green('->')}{line}")

    if not args.restore:
        print(
            C.yellow(
                "\n  Note: editing a signed app bundle invalidates its code signature,"
                "\n  and app updates will overwrite product.json (re-run to reapply)."
            )
        )

    if args.dry_run:
        print(C.dim("\nDry run: nothing was written."))
        return 1 if skipped else 0
    if not confirm(f"\nWrite {len(changes)} product.json file(s)?", args.yes):
        print("Aborted.")
        return 1

    failed = 0
    for editor, path, gallery in changes:
        error = write_gallery(path, gallery, dry_run=False)
        if error:
            print(f"  {C.red('x')} {editor.key}: {error}")
            failed += 1
        else:
            print(f"  {C.green('ok')} {editor.key}")

    if failed != len(changes):
        print(C.dim("\nFully quit and reopen the editor for this to take effect."))
    return 1 if failed or skipped else 0


# --------------------------------------------------------------------------- #
# Filtering
# --------------------------------------------------------------------------- #


def is_native(ext_id: str) -> bool:
    """True for extensions that only exist in one fork's own marketplace."""
    publisher = ext_id.split(".", 1)[0]
    return publisher in NATIVE_PUBLISHERS


def apply_filters(
    ids: set[str], include: list[str], exclude: list[str], skip_native: bool
) -> tuple[set[str], set[str]]:
    """
    Split ids into (kept, filtered_out) using glob patterns.

    An --include pattern that names a native publisher literally overrides the
    native skip, so `--include google.geminicodeassist` works without
    --include-native. Wildcard publishers (`*remote*`) never do.
    """
    kept: set[str] = set()
    dropped: set[str] = set()
    for ext_id in ids:
        included = any(fnmatch.fnmatch(ext_id, p.lower()) for p in include)
        if include and not included:
            dropped.add(ext_id)
        elif any(fnmatch.fnmatch(ext_id, p.lower()) for p in exclude):
            dropped.add(ext_id)
        elif skip_native and is_native(ext_id) and not _names_publisher(ext_id, include):
            dropped.add(ext_id)
        else:
            kept.add(ext_id)
    return kept, dropped


def _names_publisher(ext_id: str, include: list[str]) -> bool:
    """True if some include pattern matches ext_id and spells out its publisher."""
    publisher = ext_id.split(".", 1)[0]
    for pattern in include:
        p = pattern.lower()
        prefix, dot, _ = p.partition(".")
        if dot and prefix == publisher and fnmatch.fnmatch(ext_id, p):
            return True
    return False


def _unique(editors: list[Editor]) -> list[Editor]:
    seen: dict[str, Editor] = {}
    for editor in editors:
        seen.setdefault(editor.key, editor)
    return list(seen.values())


def confirm(prompt: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        print(C.yellow("Refusing to proceed without confirmation (no TTY). Use --yes."))
        return False
    return input(f"{prompt} [y/N] ").strip().lower() in {"y", "yes"}


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def cmd_list(args: argparse.Namespace, editors: dict[str, Editor]) -> int:
    heading(f"Detected {len(editors)} VS Code-family editor(s)")
    for editor in editors.values():
        state = inspect(editor)
        buckets = classify(state)
        counts = (
            f"{len(buckets['ok'])} installed"
            f"{', ' + C.yellow(str(len(buckets['orphan'])) + ' orphan') if buckets['orphan'] else ''}"
            f"{', ' + C.red(str(len(buckets['broken'])) + ' broken') if buckets['broken'] else ''}"
        )
        if not state.cli_ok:
            counts = C.red(f"CLI unavailable: {state.cli_error}")
        print(f"{C.bold(editor.key.ljust(18))} {editor.name}")
        print(f"{' ' * 19}{C.dim(str(editor.cli))}")
        print(f"{' ' * 19}{C.dim(str(editor.extensions_dir))}")
        print(f"{' ' * 19}{counts}")
    return 0


def cmd_verify(args: argparse.Namespace, editors: dict[str, Editor]) -> int:
    targets = (
        _unique([resolve_editor(t, editors) for t in args.editors])
        if args.editors
        else list(editors.values())
    )
    exit_code = 0

    for editor in targets:
        state = inspect(editor)
        buckets = classify(state)
        heading(f"{editor.name}  [{editor.key}]")
        print(C.dim(f"extensions dir: {editor.extensions_dir}"))

        if not state.cli_ok:
            print(C.red(f"  CLI failed: {state.cli_error}"))
            print(C.dim("  Falling back to extensions.json for installed state."))
            exit_code = 1

        print(f"  {C.green('ok')}      {len(buckets['ok'])}  installed and intact")
        if args.show_ok:
            for ext_id in buckets["ok"]:
                version = state.source_version(ext_id) or "?"
                print(f"            {ext_id} {C.dim(version)}")

        for bucket, colour, note in (
            ("ghost", C.yellow, "reported by the editor but no usable folder on disk"),
            ("broken", C.red, "in extensions.json but folder missing or has no package.json"),
        ):
            ids = buckets[bucket]
            if not ids:
                continue
            exit_code = 1
            print(f"  {colour(bucket.ljust(7))} {len(ids)}  {C.dim(note)}")
            for ext_id in ids:
                detail = ", ".join(state.folders.get(ext_id, [])) or "no folder"
                print(f"            {ext_id} {C.dim(detail)}")

        # Folder-level, so stale versions of installed extensions show up too.
        blocker = clean_blocker(state)
        if blocker:
            print(f"  {C.dim('unused'.ljust(7))} ?  {C.dim('cannot determine: ' + blocker)}")
        else:
            removable = find_removable(state)
            if removable:
                exit_code = 1
                size = sum(_folder_size(editor.extensions_dir / r.folder) for r in removable)
                print(f"  {C.yellow('unused'.ljust(7))} {len(removable)}  "
                      f"{C.dim(f'folders the editor does not load ({_human(size)})')}")
                for item in removable:
                    print(f"            {item.folder} {C.dim('(' + item.reason + ')')}")

    if exit_code:
        print(C.dim("\nTip: run `clean` to delete unused folders."))
    return exit_code


def cmd_clean(args: argparse.Namespace, editors: dict[str, Editor]) -> int:
    targets = (
        _unique([resolve_editor(t, editors) for t in args.editors])
        if args.editors
        else list(editors.values())
    )

    removed = failed = 0
    for editor in targets:
        got, bad = clean_editor(inspect(editor), args.dry_run, args.yes)
        removed += got
        failed += bad

    if args.dry_run:
        print(C.dim("\nDry run: nothing was deleted. Re-run without --dry-run to apply."))
    elif removed:
        print(C.green(f"\nRemoved {removed} folder(s)."))
    return 1 if failed else 0


def cmd_sync(args: argparse.Namespace, editors: dict[str, Editor]) -> int:
    source = resolve_editor(args.source, editors)
    if args.pin_versions and args.pre_release:
        raise SystemExit("error: --pin-versions and --pre-release cannot be combined")

    if "all" in args.targets:
        named = [t for t in args.targets if t != "all"]
        if named:
            raise SystemExit("error: use either 'all' or editor names with --to, not both")
        targets = [e for e in editors.values() if e.key != source.key]
    else:
        targets = [resolve_editor(t, editors) for t in args.targets]
    targets = _unique([t for t in targets if t.key != source.key])

    if not targets:
        raise SystemExit("error: no target editors (targets cannot equal the source)")

    source_state = inspect(source)
    if not source_state.cli_ok:
        if args.prune:
            raise SystemExit(
                f"error: {source.name} CLI failed ({source_state.cli_error}); "
                "refusing to --prune without confirmed source state"
            )
        print(
            C.yellow(
                f"warning: {source.name} CLI failed ({source_state.cli_error}); "
                "using extensions.json instead"
            ),
            file=sys.stderr,
        )
    if not source_state.installed:
        raise SystemExit(f"error: no installed extensions found for {source.name}")

    include = [p.lower() for p in args.include]
    exclude = [p.lower() for p in args.exclude]
    skip_native = not args.include_native
    wanted, filtered = apply_filters(source_state.installed, include, exclude, skip_native)

    heading(f"Source: {source.name}")
    print(f"  {len(source_state.installed)} installed extensions")
    if filtered:
        # Enumerate only when the list is short enough to be worth reading.
        if len(filtered) <= 10 or args.dry_run:
            detail = ", ".join(sorted(filtered))
        else:
            detail = "use --dry-run to list them"
        print(f"  {len(filtered)} filtered out {C.dim('(' + detail + ')')}")

    plans: list[tuple[Editor, ExtensionState, list[str], list[str]]] = []
    unusable: list[str] = []
    plan_failures: list[tuple[str, str, str]] = []
    for target in targets:
        target_state = inspect(target)
        missing = set(wanted - target_state.installed)
        if args.pin_versions:
            # Present but at a different version also needs installing.
            missing |= {
                e for e in wanted & target_state.installed
                if source_state.source_version(e)
                and target_state.source_version(e) != source_state.source_version(e)
            }
        missing = sorted(missing)
        unpinnable: list[str] = []
        if args.pin_versions:
            # Never fall back to an unpinned install when a pin was asked for.
            # Checked across everything requested, including extensions the
            # target already has, so an unknown version is never "in sync".
            unpinnable = sorted(e for e in wanted if not source_state.source_version(e))
            missing = [e for e in missing if e not in unpinnable]
        # Prune within the same scope as the install (--include/--exclude).
        # A target's own native extensions are never pruned without
        # --include-native, whatever --include says.
        candidates, _ = apply_filters(
            target_state.installed - source_state.installed, include, exclude, skip_native
        )
        extra = sorted(e for e in candidates if args.include_native or not is_native(e))

        heading(f"Target: {target.name}")
        if not target_state.cli_ok:
            print(C.red(f"  CLI failed: {target_state.cli_error} -- cannot sync"))
            unusable.append(target.key)
            continue
        plans.append((target, target_state, missing, extra))
        for ext_id in unpinnable:
            print(f"    {C.red('x')} {ext_id} {C.dim('(source version unknown; cannot pin)')}")
            plan_failures.append((target.key, ext_id, "source version unknown; cannot pin"))

        print(f"  {len(target_state.installed)} installed, {len(missing)} to install")
        for ext_id in missing:
            version = source_state.source_version(ext_id)
            have = target_state.cli_versions.get(ext_id, "")
            if args.pin_versions and version and have:
                note = f"@{version} (target has {have})"
            elif args.pin_versions and version:
                note = f"@{version}"
            elif version:
                note = f"(source {version}; installs the target marketplace's latest)"
            else:
                note = ""
            print(f"    {C.green('+')} {ext_id} {C.dim(note)}")
        if args.prune and extra:
            print(f"  {len(extra)} to remove {C.dim('(--prune)')}")
            for ext_id in extra:
                print(f"    {C.red('-')} {ext_id}")

    total_install = sum(len(p[2]) for p in plans)
    total_prune = sum(len(p[3]) for p in plans) if args.prune else 0

    if args.dry_run:
        if total_install or total_prune:
            print(C.dim(f"\nDry run: {total_install} install(s), {total_prune} removal(s). "
                        "Re-run without --dry-run to apply."))
        elif plans:
            print(C.green("\nNothing to install or remove."))
        clean_failed = 0
        if args.clean:
            for _, target_state, _, _ in plans:
                _, bad = clean_editor(target_state, dry_run=True, assume_yes=False,
                                      quiet_when_clean=True)
                clean_failed += bad
        return _sync_exit(unusable, plan_failures, clean_failed)

    if not total_install and not total_prune and not args.clean:
        if not unusable and not plan_failures:
            print(C.green("\nEverything is already in sync."))
        return _sync_exit(unusable, plan_failures, 0)

    if total_install or total_prune:
        action = f"Install {total_install} extension(s)"
        if total_prune:
            action += f" and {C.red(f'uninstall {total_prune}')}"
        if not confirm(f"\n{action}?", args.yes):
            print("Aborted.")
            return 1

    failures: list[tuple[str, str, str]] = list(plan_failures)
    clean_failed = 0
    for target, target_state, missing, extra in plans:
        removing = extra if args.prune else []
        if missing or removing:
            heading(f"Syncing {target.name}")
        pins = {e: source_state.source_version(e) for e in missing} if args.pin_versions else {}

        for ext_id in missing:
            failures += _apply(target, "--install-extension", ext_id, args.pre_release,
                               pins.get(ext_id, ""))
        for ext_id in removing:
            failures += _apply(target, "--uninstall-extension", ext_id, False)

        _verify_after_sync(target, missing, removing, failures, pins)

        if args.clean:
            # Uninstalling leaves the folder behind, so sweep after verifying.
            # clean_editor shows the folder list and asks unless --yes.
            _, bad = clean_editor(inspect(target), dry_run=False, assume_yes=args.yes,
                                  quiet_when_clean=True)
            clean_failed += bad

    if failures:
        heading("Failures")
        for key, ext_id, reason in failures:
            print(f"  {C.red('x')} {key}: {ext_id}")
            print(f"      {C.dim(reason)}")
        print(
            C.dim(
                "\nForks often use Open VSX, which does not carry every "
                "Microsoft-published extension. Those failures are expected."
            )
        )

    code = _sync_exit(unusable, failures, clean_failed)
    if code == 0:
        print(C.green("\nSync complete."))
    return code


def _sync_exit(unusable: list[str], failures: list, clean_failed: int) -> int:
    """Non-zero when any target, install, removal, or cleanup did not succeed."""
    if unusable:
        print(C.red(f"\nSkipped {len(unusable)} target(s) whose CLI failed: {', '.join(unusable)}"))
    if clean_failed:
        print(C.red(f"\nCleanup did not complete for {clean_failed} target(s) or folder(s)."))
    return 1 if unusable or failures or clean_failed else 0


def _apply(
    editor: Editor, flag: str, ext_id: str, pre_release: bool, version: str = ""
) -> list[tuple[str, str, str]]:
    """Run one install/uninstall, returning a failure record if it did not work."""
    verb = "Installing" if flag == "--install-extension" else "Uninstalling"
    label = f"{ext_id}@{version}" if version else ext_id
    print(f"  {verb} {label} ... ", end="", flush=True)

    cmd = [flag, label]
    if flag == "--install-extension":
        cmd.append("--force")
        if pre_release:
            cmd.append("--pre-release")

    try:
        proc = run_cli(editor, cmd, INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        print(C.red("timeout"))
        return [(editor.key, ext_id, f"timed out after {INSTALL_TIMEOUT}s")]
    except OSError as exc:
        print(C.red("error"))
        return [(editor.key, ext_id, str(exc))]

    if proc.returncode == 0:
        print(C.green("done"))
        return []

    print(C.red("failed"))
    detail = [ln for ln in (proc.stderr or proc.stdout).splitlines() if ln.strip()]
    return [(editor.key, ext_id, detail[-1] if detail else f"exit {proc.returncode}")]


def _verify_after_sync(
    editor: Editor,
    installed: list[str],
    removed: list[str],
    failures: list[tuple[str, str, str]],
    pins: dict[str, str] | None = None,
) -> None:
    """Re-query the CLI so success is confirmed by the editor, not by exit codes."""
    if not installed and not removed:
        return
    print(f"  {C.dim('Verifying against ' + editor.cli.name + ' --list-extensions ...')}")

    state = inspect(editor)
    if not state.cli_ok:
        reason = f"could not verify: {state.cli_error}"
        print(C.yellow(f"  {reason}"))
        failures.append((editor.key, "(verification)", reason))
        return

    buckets = classify(state)
    ok = set(buckets["ok"])
    already_failed = {ext for key, ext, _ in failures if key == editor.key}
    pins = pins or {}

    for ext_id in installed:
        if ext_id in already_failed:
            continue
        got = state.cli_versions.get(ext_id, "")
        wanted = pins.get(ext_id)
        if ext_id in ok and wanted and got != wanted:
            reason = f"installed {got}, expected {wanted}"
            print(f"  {C.red('!!')}  {ext_id} {C.dim(reason)}")
            failures.append((editor.key, ext_id, reason))
        elif ext_id in ok:
            print(f"  {C.green('OK')}  {ext_id} {C.dim(got)}")
        else:
            reason = (
                "installed but no usable folder on disk"
                if ext_id in state.cli_versions
                else "not reported as installed after install succeeded"
            )
            print(f"  {C.red('!!')}  {ext_id} {C.dim(reason)}")
            failures.append((editor.key, ext_id, reason))

    for ext_id in removed:
        if ext_id in already_failed:
            continue
        if ext_id in state.installed:
            reason = "still reported as installed after uninstall"
            print(f"  {C.red('!!')}  {ext_id} {C.dim(reason)}")
            failures.append((editor.key, ext_id, reason))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def parse_editor_overrides(values: list[str]) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for value in values:
        key, sep, path = value.partition("=")
        if not sep or not key or not path:
            raise SystemExit(f"error: --editor expects NAME=/path/to/cli, got '{value}'")
        overrides[key.strip().lower()] = path.strip()
    return overrides


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code_extensions.py",
        description="Manage extensions across VS Code and its forks.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  %(prog)s list\n"
            "  %(prog)s verify devin --show-ok\n"
            "  %(prog)s clean --dry-run\n"
            "  %(prog)s gallery devin --set vscode --dry-run\n"
            "  %(prog)s sync --from vscode --to antigravity devin --dry-run\n"
            "  %(prog)s sync --from vscode --to all --yes\n"
            "  %(prog)s sync --from devin --to vscode --prune --clean\n"
        ),
    )
    parser.add_argument(
        "--editor",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="register a fork that was not auto-detected (repeatable)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="show detected editors and extension counts")
    p_list.set_defaults(func=cmd_list)

    p_verify = sub.add_parser(
        "verify", help="check that extensions are really installed, not just on disk"
    )
    p_verify.add_argument("editors", nargs="*", help="editors to check (default: all)")
    p_verify.add_argument(
        "--show-ok", action="store_true", help="also list healthy extensions"
    )
    p_verify.set_defaults(func=cmd_verify)

    p_clean = sub.add_parser(
        "clean", help="delete extension folders the editor no longer loads"
    )
    p_clean.add_argument("editors", nargs="*", help="editors to clean (default: all)")
    p_clean.add_argument("--dry-run", action="store_true", help="show what would go")
    p_clean.add_argument("-y", "--yes", action="store_true", help="skip confirmation")
    p_clean.set_defaults(func=cmd_clean)

    p_gallery = sub.add_parser(
        "gallery", help="show or change which marketplace an editor uses"
    )
    p_gallery.add_argument(
        "editors", nargs="*",
        help="editors to act on (default: show all; required with --set/--restore)",
    )
    gallery_action = p_gallery.add_mutually_exclusive_group()
    gallery_action.add_argument(
        "--set",
        choices=sorted(GALLERY_PRESETS),
        help="repoint the editor at this marketplace",
    )
    gallery_action.add_argument(
        "--restore", action="store_true", help="restore the original marketplace"
    )
    p_gallery.add_argument("--dry-run", action="store_true", help="show the change only")
    p_gallery.add_argument("-y", "--yes", action="store_true", help="skip confirmation")
    p_gallery.set_defaults(func=cmd_gallery)

    p_sync = sub.add_parser("sync", help="copy installed extensions between editors")
    p_sync.add_argument("--from", dest="source", required=True, metavar="EDITOR")
    p_sync.add_argument(
        "--to",
        dest="targets",
        required=True,
        nargs="+",
        metavar="EDITOR",
        help="one or more targets, or 'all'",
    )
    p_sync.add_argument("--dry-run", action="store_true", help="show the plan only")
    p_sync.add_argument("-y", "--yes", action="store_true", help="skip confirmation")
    p_sync.add_argument(
        "--prune",
        action="store_true",
        help="also uninstall target extensions the source does not have",
    )
    p_sync.add_argument(
        "--clean",
        action="store_true",
        help="delete leftover folders on the targets once syncing is done",
    )
    p_sync.add_argument(
        "--include", action="append", default=[], metavar="GLOB",
        help="only sync ids matching this glob (repeatable)",
    )
    p_sync.add_argument(
        "--exclude", action="append", default=[], metavar="GLOB",
        help="skip ids matching this glob (repeatable)",
    )
    p_sync.add_argument(
        "--include-native",
        action="store_true",
        help=f"do not skip fork-native publishers ({', '.join(sorted(NATIVE_PUBLISHERS))})",
    )
    p_sync.add_argument(
        "--pre-release", action="store_true", help="prefer pre-release versions"
    )
    p_sync.add_argument(
        "--pin-versions",
        action="store_true",
        help="install the source's exact versions (default: target marketplace's latest)",
    )
    p_sync.set_defaults(func=cmd_sync)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    editors = discover_editors(parse_editor_overrides(args.editor))
    if not editors:
        raise SystemExit(
            "error: no VS Code-family editors found. "
            "Register one with --editor NAME=/path/to/cli."
        )
    return args.func(args, editors)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(130)
