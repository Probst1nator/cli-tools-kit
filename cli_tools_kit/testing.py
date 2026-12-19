"""Check a tool's ``--advertise`` answer against PROTOCOL.md, in the tool's own tests.

    from cli_tools_kit.testing import assert_advertises

    def test_advertise():
        assert_advertises("main.py")

A tool that breaks the protocol does not crash anything: the parent installer
skips the entry or the whole script, and the tool silently disappears from the
list. This turns that into a failing test in the tool's repo.

Fields the table below does not know are allowed, because the schema only
grows (README § Stability).

``assert_repo_named_after_tool`` checks the other half of being found: that the
repo is named after its tool, so a fresh clone is found and answers to the name
the parent lists it under.
"""

from __future__ import annotations

import json
import ntpath
import os
import posixpath
import subprocess
import sys
from typing import List, Optional, Set

from . import claude_hooks, discovery, host

# field -> (type, required). Mirrors PROTOCOL.md § Metadata schema.
FIELDS = {
    "name": (str, True),
    "desktop_file": (str, True),
    "icon": (str, True),
    "desc": (str, True),
    "terminal": (bool, False),
    "args": (list, False),
    "tags": (list, False),
    "alias": (str, False),
    "categories": (str, False),
    "skill_name": (str, False),
    "skill_status": (str, False),
    "alias_args": (list, False),
    "capability": (str, False),
    "domain": (str, False),
    "category": (str, False),
    "default_autostart": (bool, False),
    "cron_schedule": (str, False),
    "cron_args": (list, False),
    "autostart_conditions": (list, False),
    "claude_plugin": (str, False),
    "claude_marketplace": (str, False),
    "mcp_name": (str, False),
    "mcp_command": (list, False),
    "claude_hooks": (list, False),
    "replaces": (list, False),
}
TAGS = {"GUI", "CLI", "Icon", "Plugin"}
SKILL_STATUSES = {"absent", "current", "stale"}
AUTOSTART_CONDITIONS = {"time_window", "network"}
PROBE_TIMEOUT = 5.0   # what the parent installer allows


def validate_advertise(data) -> List[str]:
    """Every way ``data`` (the parsed JSON) breaks the protocol; empty if none."""
    if isinstance(data, dict):
        data = [data]   # parents tolerate a single object
    if not isinstance(data, list) or not data:
        return ["the answer must be a JSON list of one or more objects"]
    errors: List[str] = []
    for i, entry in enumerate(data):
        where = f"entry {i}"
        if not isinstance(entry, dict):
            errors.append(f"{where}: not an object")
            continue
        where = f"entry {i} ({entry.get('name', '?')})"
        for field, (kind, required) in FIELDS.items():
            if field not in entry:
                if required:
                    errors.append(f"{where}: missing required field '{field}'")
                continue
            value = entry[field]
            if not isinstance(value, kind):
                errors.append(f"{where}: '{field}' must be {kind.__name__}, "
                              f"got {type(value).__name__}")
            elif (kind is list and field != "claude_hooks"
                  and not all(isinstance(v, str) for v in value)):
                errors.append(f"{where}: '{field}' must be a list of strings")
            elif kind is str and required and not value.strip():
                errors.append(f"{where}: '{field}' is empty")
        tags = entry.get("tags", ["GUI", "Icon"])
        if isinstance(tags, list):
            unknown = sorted(set(tags) - TAGS)
            if unknown:
                errors.append(f"{where}: unknown tags {unknown}; allowed {sorted(TAGS)}")
            if "Icon" not in tags and not entry.get("alias") and not entry.get("claude_plugin"):
                errors.append(f"{where}: 'alias' is required when 'Icon' is not in tags")
        if entry.get("claude_plugin") and not entry.get("claude_marketplace"):
            errors.append(f"{where}: 'claude_marketplace' is required with 'claude_plugin'")
        if bool(entry.get("mcp_name")) != bool(entry.get("mcp_command")):
            errors.append(f"{where}: 'mcp_name' and 'mcp_command' go together")
        command = entry.get("mcp_command")
        if isinstance(command, list) and all(isinstance(v, str) for v in command):
            if any(not v.strip() for v in command):
                errors.append(f"{where}: mcp_command has an empty argument")
            # The harness starts the server from its own working directory.
            # Either platform's form counts: the check can run on another OS.
            relative = [v for i, v in enumerate(command)
                        if (i == 0 or v.endswith(".py")) and v.strip()
                        and not (posixpath.isabs(v) or ntpath.isabs(v))]
            if relative:
                errors.append(f"{where}: mcp_command needs absolute paths, got {relative}")
        hooks = entry.get("claude_hooks")
        if isinstance(hooks, list):
            for j, item in enumerate(hooks):
                for problem in claude_hooks.spec_errors(item):
                    errors.append(f"{where}: claude_hooks[{j}]: {problem}")
        status = entry.get("skill_status")
        if isinstance(status, str) and status and status not in SKILL_STATUSES:
            errors.append(f"{where}: skill_status must be one of {sorted(SKILL_STATUSES)}")
        conditions = entry.get("autostart_conditions")
        if isinstance(conditions, list):
            unknown = sorted(set(conditions) - AUTOSTART_CONDITIONS)
            if unknown:
                errors.append(f"{where}: unknown autostart_conditions {unknown}")
        replaces = entry.get("replaces")
        if isinstance(replaces, list):
            # The installer ignores what it cannot use as a former name.
            bad = [v for v in replaces
                   if not (isinstance(v, str) and discovery._FORMER_NAME.fullmatch(v))]
            if bad:
                errors.append(f"{where}: replaces holds what is no single name: {bad}")
    return errors


def advertise_errors(script: str, python: Optional[str] = None,
                     timeout: float = PROBE_TIMEOUT) -> List[str]:
    """Run ``python script --advertise`` the way a parent does; list what is wrong."""
    script = os.path.abspath(script)
    try:
        result = subprocess.run(
            [python or sys.executable, script, "--advertise"],
            cwd=os.path.dirname(script), capture_output=True, encoding="utf-8",
            errors="replace", timeout=timeout, env=host.child_env(),
        )
    except subprocess.TimeoutExpired:
        return [f"--advertise took longer than {timeout:g}s; the parent gives up "
                "at 5s, so answer before any heavy import"]
    if result.returncode != 0:
        return [f"--advertise exited {result.returncode}: {result.stderr.strip()[-500:]}"]
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return [f"--advertise printed no valid JSON ({exc}); stdout must hold only "
                f"the JSON: {result.stdout.strip()[:200]!r}"]
    return validate_advertise(data)


def assert_advertises(script: str, python: Optional[str] = None,
                      timeout: float = PROBE_TIMEOUT) -> None:
    """Fail with every protocol problem of ``script``'s ``--advertise``."""
    errors = advertise_errors(script, python=python, timeout=timeout)
    if errors:
        raise AssertionError(f"{script} --advertise:\n  " + "\n  ".join(errors))


def _git(path: str, *args: str) -> str:
    """``git -C path args`` stripped, or "" when git is missing or fails."""
    try:
        result = subprocess.run(["git", "-C", path, *args], capture_output=True,
                                encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def repo_name(path: str) -> Optional[str]:
    """The name of the GitHub repo that *path* is a checkout of, or None.

    ``GITHUB_REPOSITORY`` (set in GitHub Actions) wins. Otherwise it is the last
    part of the ``origin`` URL, so a clone that still points at a repo's old
    name reports the old name.
    """
    url = os.environ.get("GITHUB_REPOSITORY", "").strip() or _git(path, "remote", "get-url", "origin")
    name = url.rstrip("/").replace(":", "/").rsplit("/", 1)[-1]
    if name.endswith(".git"):
        name = name[:-len(".git")]
    return name or None


def _tool_names(entry: discovery.ToolEntry) -> Set[str]:
    """Every name a parent matches a row by (tui_installer._matches)."""
    desktop = entry.desktop_file
    if desktop.endswith(".desktop"):
        desktop = desktop[:-len(".desktop")]
    names = {entry.alias, entry.name, entry.skill_name, entry.mcp_name, desktop,
             entry.claude_plugin.split("@", 1)[0]}
    return names - {""}


def repo_name_errors(path: str, repo: Optional[str] = None) -> List[str]:
    """List why a fresh clone of the repo holding *path* would not carry its tool's name.

    A parent lists a repo that is not cloned yet under the repo's name and an
    installed tool under the tool's own names (alias, name, skill, ``.desktop``
    stem, MCP server, plugin), so the two must agree for the window and
    ``--apply`` to mean one tool. A clone lands in a directory named after the
    repo, where the walk finds a tool only as ``main.py`` or ``<repo>.py``
    (dashes as underscores). A repo of several tools is held to the first rule
    by none of them, since no one name fits them all.

    *repo* defaults to :func:`repo_name`. Outside a git checkout and with no
    *repo* there is nothing to compare, and the list is empty.
    """
    start = os.path.abspath(path if os.path.isdir(path) else os.path.dirname(path))
    top = _git(start, "rev-parse", "--show-toplevel")
    if not top and repo is None:
        return []
    top = os.path.abspath(top or start)
    repo = repo or repo_name(top)
    if not repo:
        return []

    errors: List[str] = []
    found = [entry for entry, _category in discovery._walk_tools_discoverer(top)]
    below = [entry for entry in found if os.path.dirname(entry) != top]
    at_top = next((entry for entry in found if os.path.dirname(entry) == top), None)
    own = repo.replace("-", "_") + ".py"
    as_cloned = None
    if os.path.isfile(os.path.join(top, "requirements.txt")):
        as_cloned = next((os.path.join(top, name) for name in ("main.py", own)
                          if os.path.isfile(os.path.join(top, name))), None)
    if at_top and not as_cloned:
        errors.append(
            f"a clone of {repo} lands in a directory named {repo}, where the kit looks "
            f"for main.py or {own}; this repo's script is {os.path.basename(at_top)}, "
            "so no installer would find a fresh clone. Name the script after the repo "
            "or the repo after the script.")
    tools = below + [entry for entry in (as_cloned or at_top,) if entry]
    if not tools:
        errors.append(f"no tool in {top}: a tool directory holds requirements.txt "
                      "next to main.py or <directory>.py")
        return errors
    if len(tools) > 1:
        return errors

    entries = discovery.get_metadata_native(tools[0], "")
    names: Set[str] = set()
    for entry in entries:
        names |= _tool_names(entry)
    if not names:
        errors.append(f"{tools[0]} --advertise names no tool")
    elif repo not in names:
        errors.append(
            f"the repo is named {repo!r}, but its tool answers to {sorted(names)}. "
            "Name the repo after the tool or the tool after the repo; a clone that "
            "still points at a repo's old name needs `git remote set-url origin <new URL>`.")
    return errors


def assert_repo_named_after_tool(path: str, repo: Optional[str] = None) -> None:
    """Fail when a fresh clone of the repo holding *path* would not carry its tool's name."""
    errors = repo_name_errors(path, repo=repo)
    if errors:
        raise AssertionError(f"{path}:\n  " + "\n  ".join(errors))
