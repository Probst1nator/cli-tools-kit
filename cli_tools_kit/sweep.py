"""Shortcuts and aliases whose tool is gone."""

from __future__ import annotations

import os
import shlex
from typing import List, NamedTuple, Optional

from . import host
from . import install
from . import state
from .tool_installer import command_words


# ================= ORPHAN DETECTION =================

class OrphanDesktopFile(NamedTuple):
    """Represents an orphaned .desktop file from a removed tool."""
    path: str          # Full path to the .desktop file
    name: str          # Display name from the desktop file
    tool_path: str     # Path= value (tool directory that no longer exists)
    filename: str      # Just the filename


class OrphanAlias(NamedTuple):
    """Represents an orphaned alias pointing to a missing script."""
    name: str          # Alias name
    command: str       # The command it points to
    script_path: str   # The script path extracted from command


def _exec_script(exec_line: Optional[str]) -> Optional[str]:
    """The absolute ``.py`` path an Exec line starts, or None when it names none.

    The line is split with shlex, as ToolInstaller quotes it:
    ``/usr/bin/python3 /path/main.py --gui``, also behind ``konsole -e``.
    """
    if not exec_line:
        return None
    try:
        words = shlex.split(exec_line)
    except ValueError:
        return None
    return next((w for w in words if w.endswith(".py") and os.path.isabs(w)), None)


def find_orphan_desktop_files() -> List[OrphanDesktopFile]:
    """Find .desktop files from this installer whose tools no longer exist.

    Identifies our desktop files by the identity marker, e.g. the default
    Keywords=probable.work;ai;tool; — a third-party org's installer carries its
    own slug there and so never sweeps another org's shortcuts.
    Then checks that the script the Exec= line names still exists.

    Several installer trees (tools/, AutomatedAlchemy/, …) can coexist on one
    host, each writing its own self-shortcut via cli_install_self() with the
    'installer-self' keyword. A self-shortcut is never a "tool" in the
    Path/main.py sense, so it must never be orphan-swept by ANY installer —
    not just the one whose SELF_DESKTOP_FILE matches this filename. Before
    2026-07, the check only skipped `filename == SELF_DESKTOP_FILE`, so each
    installer's orphan cleanup deleted every *other* installer's shortcut
    (its Path= is an org root with no main.py) on every run.

    Returns:
        List of OrphanDesktopFile entries for shortcuts pointing to removed tools.
    """
    orphans = []

    if not os.path.exists(state.APPS_DIR):
        return orphans

    for filename in os.listdir(state.APPS_DIR):
        if not filename.endswith('.desktop'):
            continue

        desktop_path = os.path.join(state.APPS_DIR, filename)
        tool_path = None
        exec_line = None
        is_ours = False
        is_installer_self = False
        name = filename.replace('.desktop', '')

        try:
            with open(desktop_path, 'r') as f:
                for line in f:
                    line = line.strip()
                    if line.startswith('Keywords='):
                        # Whole keywords, not substrings: a short slug such as
                        # "ai" must not claim another app's "mail;tools".
                        words = set(line.split('=', 1)[1].split(';'))
                        if state.IDENTITY.marker_token in words and {'ai', 'tool'} <= words:
                            is_ours = True
                            if 'installer-self' in words:
                                is_installer_self = True
                    elif line.startswith('Path='):
                        tool_path = line.split('=', 1)[1]
                    elif line.startswith('Exec='):
                        exec_line = line.split('=', 1)[1]
                    elif line.startswith('Name='):
                        name = line.split('=', 1)[1]
        except (IOError, OSError):
            continue

        if not is_ours:
            continue

        # Skip any installer's own desktop file — this instance's (by
        # filename, for shortcuts written before the marker existed) and
        # every other installer's (by the 'installer-self' marker).
        if filename == state.SELF_DESKTOP_FILE or is_installer_self:
            continue

        # The script the shortcut starts is the one its Exec line names. The
        # tool's directory is Path=, else the script's own directory.
        script = _exec_script(exec_line)
        if not tool_path and script:
            tool_path = os.path.dirname(script)

        # A shortcut is orphaned when that script is gone, whatever it is
        # called: main.py, <dirname>.py or anything else ToolInstaller was
        # given. An Exec line that names no script cannot be judged and stays.
        if script and tool_path and not os.path.exists(script):
            orphans.append(OrphanDesktopFile(
                path=desktop_path,
                name=name,
                tool_path=tool_path,
                filename=filename
            ))

    return orphans


def find_orphan_aliases() -> List[OrphanAlias]:
    """Find aliases in ~/.tools_aliases pointing to scripts that no longer exist.

    Returns:
        List of OrphanAlias entries for aliases pointing to removed tools.
    """
    orphans = []

    if not host.IS_WINDOWS and not os.path.exists(state.ALIASES_FILE):
        return orphans

    aliases = install._load_aliases()

    for alias_name, cmd in aliases.items():
        # Extract script path from command
        # Format is typically: /usr/bin/python3 "/path/to/script.py" [args]
        # or: /path/to/python "/path/to/script.py" [args]
        script_path = next((w for w in command_words(cmd)
                            if w.endswith('.py') and os.path.isabs(w)), None)

        if script_path and not os.path.exists(script_path):
            orphans.append(OrphanAlias(
                name=alias_name,
                command=cmd,
                script_path=script_path
            ))

    return orphans


def remove_orphan_desktop_file(orphan: OrphanDesktopFile) -> tuple[bool, str]:
    """Remove an orphaned desktop file.

    Returns:
        (success, message)
    """
    try:
        os.remove(orphan.path)
        return True, f"Removed {orphan.filename}"
    except OSError as e:
        return False, f"Failed to remove {orphan.filename}: {e}"


def remove_orphan_alias(orphan: OrphanAlias) -> tuple[bool, str]:
    """Remove an orphaned alias from ~/.tools_aliases.

    Returns:
        (success, message)
    """
    try:
        aliases = install._load_aliases()
        if orphan.name in aliases:
            del aliases[orphan.name]
            install._save_aliases(aliases)
            return True, f"Removed alias '{orphan.name}'"
        return True, f"Alias '{orphan.name}' already removed"
    except Exception as e:
        return False, f"Failed to remove alias '{orphan.name}': {e}"


def shortcut_script(path: str, identity=None) -> Optional[str]:
    """The absolute script a shortcut of this installer starts, or None.

    A ``.desktop`` file counts only when it carries the installer's marker
    keyword; a symlink (an autostart entry) is read through. A Windows
    ``.lnk`` names the script in its arguments.
    """
    identity = identity if identity is not None else state.IDENTITY
    if path.endswith('.lnk'):
        if not host.IS_WINDOWS:
            return None
        words = command_words(host.shortcut_arguments(path) or "")
        return next((w for w in words if w.endswith('.py') and os.path.isabs(w)), None)
    exec_line, keywords = None, set()
    try:
        with open(path, 'r') as fh:
            for line in fh:
                if line.startswith('Exec='):
                    exec_line = line.strip().split('=', 1)[1]
                elif line.startswith('Keywords='):
                    keywords = set(line.strip().split('=', 1)[1].split(';'))
    except OSError:
        return None
    if identity.marker_token not in keywords:
        return None
    return _exec_script(exec_line)


def installed_scripts(identity=None) -> set:
    """The absolute scripts that an installed shortcut or alias of this installer runs.

    Read from the files on the host only (our ``.desktop`` files, Windows
    ``.lnk`` arguments, the alias file or shims), never by running a tool. This
    is how the installer tells which repos the user has installed from.
    ``identity`` is the installer whose shortcuts and aliases count; the
    default is the engine's own.
    """
    identity = identity if identity is not None else state.IDENTITY
    scripts = set()
    apps = state.APPS_DIR
    try:
        names = os.listdir(apps)
    except OSError:
        names = []
    for filename in names:
        path = os.path.join(apps, filename)
        if filename.endswith('.lnk') and host.IS_WINDOWS:
            words = command_words(host.shortcut_arguments(path) or "")
        elif filename.endswith('.desktop'):
            exec_line, keywords = None, set()
            try:
                with open(path, 'r') as fh:
                    for line in fh:
                        if line.startswith('Exec='):
                            exec_line = line.strip().split('=', 1)[1]
                        elif line.startswith('Keywords='):
                            keywords = set(line.strip().split('=', 1)[1].split(';'))
            except OSError:
                continue
            if identity.marker_token not in keywords:
                continue
            words = [_exec_script(exec_line)] if exec_line else []
        else:
            continue
        scripts.update(w for w in words if w and w.endswith('.py') and os.path.isabs(w))
    for cmd in install._load_aliases(identity).values():
        scripts.update(w for w in command_words(cmd) if w.endswith('.py') and os.path.isabs(w))
    return scripts
