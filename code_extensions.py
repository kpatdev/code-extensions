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

#: `publisher.name` as printed by `--list-extensions`, optionally `@version`.
EXTENSION_LINE_RE = re.compile(r"^[A-Za-z0-9][\w-]*\.[\w.-]+(?:@[\w.+-]+)?$")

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

    @property
    def extensions_dir(self) -> Path:
        return Path.home() / self.data_folder / "extensions"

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
            ),
        )

    for key, cli_path in (extra or {}).items():
        cli = Path(os.path.expanduser(cli_path))
        if not cli.is_file():
            raise SystemExit(f"error: --editor {key}: no such CLI: {cli}")
        data_folder = _data_folder_near(cli) or f".{key}"
        editors[key] = Editor(key=key, name=key, cli=cli, data_folder=data_folder)

    return dict(sorted(editors.items()))


def _data_folder_near(cli: Path) -> str | None:
    """Best-effort product.json lookup for a manually supplied CLI path."""
    for parent in cli.resolve().parents:
        candidate = parent / "product.json"
        if candidate.is_file():
            try:
                return json.loads(candidate.read_text(encoding="utf-8")).get(
                    "dataFolderName"
                )
            except (OSError, json.JSONDecodeError):
                return None
    return None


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
        target-platform suffix), and only the registered one is used.
        """
        names: set[str] = set()
        for entry in self.registry.values():
            relative = entry.get("relativeLocation")
            if not relative:
                path = (entry.get("location") or {}).get("path")
                relative = Path(path).name if path else None
            if relative:
                names.add(relative)
        return names

    @property
    def all_folders(self) -> list[str]:
        every = [f for names in self.folders.values() for f in names]
        return sorted(every + self.unparsed_folders)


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


def read_registry(editor: Editor) -> dict[str, dict]:
    """Parse `extensions.json`, the editor's own record of what it installed."""
    path = editor.extensions_dir / "extensions.json"
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        print(C.yellow(f"warning: could not read {path}: {exc}"), file=sys.stderr)
        return {}

    registry: dict[str, dict] = {}
    for entry in entries if isinstance(entries, list) else []:
        ext_id = (entry.get("identifier") or {}).get("id", "").lower()
        if ext_id:
            registry[ext_id] = entry
    return registry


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
    return ExtensionState(
        editor=editor,
        cli_versions=versions,
        registry=read_registry(editor),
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

    ok        installed, registered, and present on disk with a manifest
    ghost     the editor reports it, but no usable folder backs it
    orphan    a folder is sitting on disk that the editor does not use
    broken    registered in extensions.json, but its folder is missing/invalid
    """
    buckets: dict[str, list[str]] = {"ok": [], "ghost": [], "orphan": [], "broken": []}
    editor = state.editor
    all_ids = set(state.cli_versions) | set(state.registry) | set(state.folders)

    for ext_id in sorted(all_ids):
        in_cli = ext_id in state.cli_versions
        in_registry = ext_id in state.registry
        usable = any(has_manifest(editor, f) for f in state.folders.get(ext_id, []))

        if in_cli and usable:
            buckets["ok"].append(ext_id)
        elif in_cli:
            buckets["ghost"].append(ext_id)
        elif in_registry:
            buckets["broken"].append(ext_id)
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

    unregistered = set(state.cli_versions) - set(state.registry)
    if unregistered:
        sample = ", ".join(sorted(unregistered)[:3])
        return f"extensions.json disagrees with the CLI about {len(unregistered)} extension(s): {sample}"

    missing = state.live_folders - set(state.all_folders)
    if missing and len(missing) == len(state.live_folders):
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
            in_use = sorted(f for f in live if f.startswith(f"{ext_id}-"))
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
            tmp = path.with_suffix(".obsolete.tmp")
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
    total = sum(_folder_size(editor.extensions_dir / r.folder) for r in removable)
    print(f"  {len(removable)} unused folder(s), {_human(total)}")
    for item in removable:
        print(f"    {C.yellow('-')} {item.folder} {C.dim('(' + item.reason + ')')}")

    if dry_run:
        return 0, 0
    if not confirm(f"  Delete {len(removable)} folder(s) from {editor.name}?", assume_yes):
        print("  Skipped.")
        return 0, 0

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
        print(f"  {C.green('Removed')} {len(removed)} folder(s), freed {_human(total)}")
    return len(removed), failed


def _folder_size(path: Path) -> int:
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


def gallery_preset(name: str, editors: dict[str, Editor]) -> dict[str, str]:
    """
    Build the gallery block for a preset.

    For `vscode`, prefer copying the block out of a real VS Code install so the
    URLs always match what that version actually ships.
    """
    if name == "vscode":
        vscode = editors.get("vscode") or editors.get("vscode-insiders")
        path = product_json_path(vscode) if vscode else None
        if path:
            try:
                product, _ = read_product(path)
                source = product.get("extensionsGallery") or {}
                copied = {k: source[k] for k in GALLERY_KEYS if source.get(k)}
                if copied.get("serviceUrl"):
                    return copied
            except (OSError, json.JSONDecodeError):
                pass
    return dict(GALLERY_PRESETS[name])


def backup_path(path: Path) -> Path:
    return path.with_name("product.json.orig")


def write_gallery(
    path: Path, gallery: dict[str, str] | None, dry_run: bool
) -> str | None:
    """
    Replace `extensionsGallery` in product.json, keeping a one-time backup.

    Passing gallery=None restores the original file. Writes go through a temp
    file and an atomic replace so a crash cannot leave a truncated product.json.
    """
    backup = backup_path(path)

    if gallery is None:
        if not backup.is_file():
            return "no backup found; nothing to restore"
        if dry_run:
            return None
        try:
            path.write_text(backup.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError as exc:
            return str(exc)
        return None

    try:
        product, indent = read_product(path)
    except (OSError, json.JSONDecodeError) as exc:
        return str(exc)

    product["extensionsGallery"] = gallery
    if dry_run:
        return None

    try:
        if not backup.is_file():  # Only ever capture the factory original.
            backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        tmp = path.with_name("product.json.tmp")
        tmp.write_text(json.dumps(product, indent=indent) + "\n", encoding="utf-8")
        tmp.replace(path)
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
    targets = (
        [resolve_editor(t, editors) for t in args.editors]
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

    changes: list[tuple[Editor, Path, dict | None]] = []
    for editor in targets:
        path = product_json_path(editor)
        if path is None:
            print(C.red(f"{editor.key}: product.json not found; skipping"))
            continue
        gallery = None if args.restore else gallery_preset(args.set, editors)
        changes.append((editor, path, gallery))

    if not changes:
        return 1

    label = "factory default" if args.restore else f"the {args.set} marketplace"
    heading(f"Repointing {len(changes)} editor(s) to {label}")
    for editor, path, gallery in changes:
        print(f"\n{C.bold(editor.name)}")
        print(C.dim(f"  {path}"))
        if args.restore:
            state = "restore from product.json.orig"
            print(f"  {C.green('->')} {state}")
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
        return 0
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
    return 1 if failed else 0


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
    """Split ids into (kept, filtered_out) using glob patterns."""
    kept: set[str] = set()
    dropped: set[str] = set()
    for ext_id in ids:
        if include and not any(fnmatch.fnmatch(ext_id, p.lower()) for p in include):
            dropped.add(ext_id)
        elif any(fnmatch.fnmatch(ext_id, p.lower()) for p in exclude):
            dropped.add(ext_id)
        elif skip_native and is_native(ext_id):
            dropped.add(ext_id)
        else:
            kept.add(ext_id)
    return kept, dropped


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
        [resolve_editor(t, editors) for t in args.editors]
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
                version = state.cli_versions.get(ext_id, "?")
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
        [resolve_editor(t, editors) for t in args.editors]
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

    if args.targets == ["all"]:
        targets = [e for e in editors.values() if e.key != source.key]
    else:
        targets = [resolve_editor(t, editors) for t in args.targets]
    targets = [t for t in targets if t.key != source.key]

    if not targets:
        raise SystemExit("error: no target editors (targets cannot equal the source)")

    source_state = inspect(source)
    if not source_state.cli_ok:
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
    wanted, filtered = apply_filters(
        source_state.installed, include, exclude, not args.include_native
    )

    heading(f"Source: {source.name}")
    print(f"  {len(source_state.installed)} installed extensions")
    if filtered:
        # Enumerate only when the list is short enough to be worth reading.
        detail = ", ".join(sorted(filtered)) if len(filtered) <= 10 else "use --dry-run to inspect"
        print(f"  {len(filtered)} filtered out {C.dim('(' + detail + ')')}")

    plans: list[tuple[Editor, ExtensionState, list[str], list[str]]] = []
    for target in targets:
        target_state = inspect(target)
        missing = sorted(wanted - target_state.installed)
        extra = sorted(target_state.installed - source_state.installed)
        if not args.include_native:
            extra = [e for e in extra if not is_native(e)]
        plans.append((target, target_state, missing, extra))

        heading(f"Target: {target.name}")
        if not target_state.cli_ok:
            print(C.red(f"  CLI failed: {target_state.cli_error} -- cannot sync"))
            continue
        print(f"  {len(target_state.installed)} installed, {len(missing)} to install")
        for ext_id in missing:
            print(f"    {C.green('+')} {ext_id} {C.dim(source_state.cli_versions.get(ext_id, ''))}")
        if args.prune and extra:
            print(f"  {len(extra)} to remove {C.dim('(--prune)')}")
            for ext_id in extra:
                print(f"    {C.red('-')} {ext_id}")

    total_install = sum(len(p[2]) for p in plans if p[1].cli_ok)
    total_prune = sum(len(p[3]) for p in plans if p[1].cli_ok) if args.prune else 0

    if not total_install and not total_prune:
        print(C.green("\nEverything is already in sync."))
        return 0

    if args.dry_run:
        print(C.dim(f"\nDry run: {total_install} install(s), {total_prune} removal(s). "
                    "Re-run without --dry-run to apply."))
        if args.clean:
            for target, target_state, _, _ in plans:
                if not clean_blocker(target_state):
                    clean_editor(target_state, dry_run=True, assume_yes=False,
                                 quiet_when_clean=True)
        return 0

    action = f"Install {total_install} extension(s)"
    if total_prune:
        action += f" and {C.red(f'uninstall {total_prune}')}"
    if args.clean:
        action += ", then delete leftover folders"
    if not confirm(f"\n{action}?", args.yes):
        print("Aborted.")
        return 1

    failures: list[tuple[str, str, str]] = []
    for target, target_state, missing, extra in plans:
        if not target_state.cli_ok:
            continue
        heading(f"Syncing {target.name}")

        for ext_id in missing:
            failures += _apply(target, "--install-extension", ext_id, args.pre_release)
        if args.prune:
            for ext_id in extra:
                failures += _apply(target, "--uninstall-extension", ext_id, False)

        _verify_after_sync(target, missing, extra if args.prune else [], failures)

        if args.clean:
            # Uninstalling leaves the folder behind, so sweep after verifying.
            clean_editor(inspect(target), dry_run=False, assume_yes=True,
                         quiet_when_clean=True)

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
        return 1

    print(C.green("\nSync complete."))
    return 0


def _apply(
    editor: Editor, flag: str, ext_id: str, pre_release: bool
) -> list[tuple[str, str, str]]:
    """Run one install/uninstall, returning a failure record if it did not work."""
    verb = "Installing" if flag == "--install-extension" else "Uninstalling"
    print(f"  {verb} {ext_id} ... ", end="", flush=True)

    cmd = [flag, ext_id]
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
) -> None:
    """Re-query the CLI so success is confirmed by the editor, not by exit codes."""
    if not installed and not removed:
        return
    print(f"  {C.dim('Verifying against ' + editor.cli.name + ' --list-extensions ...')}")

    state = inspect(editor)
    if not state.cli_ok:
        print(C.yellow(f"  could not verify: {state.cli_error}"))
        return

    buckets = classify(state)
    ok = set(buckets["ok"])
    already_failed = {ext for key, ext, _ in failures if key == editor.key}

    for ext_id in installed:
        if ext_id in already_failed:
            continue
        if ext_id in ok:
            print(f"  {C.green('OK')}  {ext_id} {C.dim(state.cli_versions.get(ext_id, ''))}")
        else:
            reason = (
                "installed but no usable folder on disk"
                if ext_id in state.cli_versions
                else "not reported as installed after install succeeded"
            )
            print(f"  {C.red('!!')}  {ext_id} {C.dim(reason)}")
            failures.append((editor.key, ext_id, reason))

    for ext_id in removed:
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
    p_gallery.add_argument("editors", nargs="*", help="editors to act on (default: all)")
    p_gallery.add_argument(
        "--set",
        choices=sorted(GALLERY_PRESETS),
        help="repoint the editor at this marketplace",
    )
    p_gallery.add_argument(
        "--restore", action="store_true", help="restore the original product.json"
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
