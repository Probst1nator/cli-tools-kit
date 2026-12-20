"""Curses installer for terminals without a display.

The tkinter engine in :mod:`gui_installer` needs an X or Wayland session and
the ``python3-tk`` package. A lab PC reached over SSH, WSL without a display
server, or a minimal server image has neither, so ``installer.py`` falls back
to this screen: the same rows (install / skill / status) and the same Apply
step, drawn with the stdlib ``curses`` module.

    installer.py --tui        force this screen
    installer.py --gui        force tkinter
    installer.py              tkinter when it can open a window, else this

Everything that touches the host goes through :mod:`gui_installer`'s
primitives, looked up on that module at call time, so a wrapper that replaced
them (FAU-WW3-Tools routes each tool through its own venv) is honoured here
as well.

Skill and MCP targets
---------------------
A tool that advertises ``skill_name`` can register its skill with more than
one agent harness. :func:`claude_target` writes ``~/.claude/skills/<name>/``
through the tool's own ``--install-skill``; :func:`opencode_target` makes the
skill visible to opencode. A wrapper replaces the list via
``run(skill_targets=[...])``. A tool that advertises ``mcp_name`` and
``mcp_command`` likewise registers its MCP server with the harnesses in
:func:`mcp_servers.targets`. The screen lists the targets the host has, the
first of each kind ticked, and the user picks which ones the Apply step writes
to. Skill targets the user left unticked are not touched. The MCP target line
only chooses where a newly ticked server is added: like the window, Apply
updates an outdated command and removes an unticked server on every harness
that has the name. A skill directory that a tool's own ``--install`` creates
in ``~/.claude/skills`` is removed again when the claude target is not chosen
for that tool. A tool that advertises ``claude_hooks`` gets a Hook box that
works like the MCP box, with the targets in :func:`claude_hooks.targets`; the
line under the description shows the commands the hooks run.

Keys
----
``Up``/``Down`` or ``j``/``k`` move, ``Space`` ticks Install, ``s`` ticks
Skill, ``m`` ticks MCP, ``h`` ticks Hook, ``1``..``9`` tick a target, ``a``/``n`` tick all/none,
``Enter`` applies, ``q`` quits.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

from . import gui_installer as gi
from . import claude_hooks, host, mcp_servers, skills, state, upgrade
from .gui_installer import ToolEntry


class SkillTarget(NamedTuple):
    """One place a tool's Claude Code skill can be registered."""
    key: str                                            # "claude" — also the tick label
    label: str                                          # shown in the target line
    installed: Callable[[ToolEntry], bool]              # is the skill there already?
    install: Callable[[ToolEntry], Tuple[bool, str]]    # (ok, output)
    uninstall: Callable[[ToolEntry], Tuple[bool, str]]  # (ok, output)
    stale: Callable[[ToolEntry], bool] = lambda tool: False  # reinstall even if present
    available: Callable[[], bool] = lambda: True            # does this host have the harness?
    # Remove the copy registered under a former name (the tool's ``replaces``).
    # Without it the target is not told about renames: the old copy stays.
    retire: Optional[Callable[[ToolEntry, str], Tuple[bool, str]]] = None


def claude_target() -> SkillTarget:
    """The default target: ``~/.claude/skills/<name>/`` via ``--install-skill``."""
    return SkillTarget(
        key="claude",
        label="Claude Code (~/.claude/skills)",
        installed=lambda tool: gi._skill_installed(tool.skill_name),
        install=lambda tool: gi.install_skill_for_tool(tool),
        uninstall=lambda tool: gi.uninstall_skill_for_tool(tool),
        stale=lambda tool: tool.skill_status == "stale",
        retire=lambda tool, old: gi.retire_skill(tool, old),
    )


# opencode loads SKILL.md files from its own config dir and, unless an
# environment flag turns that off, from ~/.claude/skills and ~/.agents/skills.

def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true")


def _checked_skill_name(name: str) -> str:
    """*name*, or ValueError when it could name more than one directory.

    A skill name is a single directory name. A path separator, ``.``, ``..``,
    an absolute path or a NUL would send the copy and the removal below
    outside ``<config>/skills`` (``..`` deletes the whole opencode config).
    """
    if (not isinstance(name, str) or not name or name in (".", "..")
            or any(c in name for c in ("/", "\\", "\x00")) or os.path.isabs(name)):
        raise ValueError(f"{name!r} is not a usable skill name")
    return name


def _opencode_own_dir(tool: ToolEntry) -> str:
    return os.path.join(str(mcp_servers.opencode_config_dir()), "skills",
                        _checked_skill_name(tool.skill_name))


def _opencode_shared_dirs(tool: ToolEntry) -> List[str]:
    """The skill directories outside its own config that opencode reads."""
    _checked_skill_name(tool.skill_name)
    if _env_flag("OPENCODE_DISABLE_EXTERNAL_SKILLS"):
        return []
    out = []
    if not (_env_flag("OPENCODE_DISABLE_CLAUDE_CODE")
            or _env_flag("OPENCODE_DISABLE_CLAUDE_CODE_SKILLS")):
        out.append(os.path.join(gi.CLAUDE_SKILLS_DIR, tool.skill_name))
    out.append(os.path.join(os.path.expanduser("~"), ".agents", "skills", tool.skill_name))
    return out


# opencode's own copy has no tool-side freshness check, so the tool's
# signature at copy time is kept here. The key is the tool's script and the skill
# name, so a second tool that advertises the same skill name does not own the copy
# of the first. The file lives in the config directory, which a cache clean keeps.
OPENCODE_MARKS_NAME = "opencode-skills.json"


def _opencode_marks_file() -> str:
    return os.path.join(state.IDENTITY.config_path, OPENCODE_MARKS_NAME)


def _opencode_legacy_marks_file() -> str:
    """Where older versions kept the marks, in the cache directory."""
    return os.path.join(state.IDENTITY.cache_path, OPENCODE_MARKS_NAME)


def _read_marks(path: str) -> Dict[str, str]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}


def _mark_key(tool: ToolEntry) -> str:
    return f"{os.path.realpath(tool.script_path)}\t{tool.skill_name}"


def _opencode_marks() -> Dict[str, str]:
    """The marks, moving an older cache-directory file here the first time."""
    path = _opencode_marks_file()
    if not os.path.exists(path):
        legacy = _opencode_legacy_marks_file()
        if os.path.isfile(legacy):
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                os.replace(legacy, path)
            except OSError:
                return _read_marks(legacy)
    return _read_marks(path)


def _write_marks(marks: Dict[str, str]) -> None:
    path = _opencode_marks_file()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(marks, fh)
        os.replace(path + ".tmp", path)
    except OSError:
        pass   # without a mark the copy counts as stale and is written again


def _opencode_mark(tool: ToolEntry, signature: Optional[str]) -> None:
    """Store the signature for this tool's copy, or forget it (None)."""
    marks = _opencode_marks()
    marks.pop(tool.skill_name, None)   # an older mark by skill name alone
    if signature is None:
        marks.pop(_mark_key(tool), None)
    else:
        marks[_mark_key(tool)] = signature
    _write_marks(marks)


def _skill_name_is_unique(tool: ToolEntry) -> bool:
    """Does no other discovered tool of this host advertise this skill name?

    False when discovery has not run, so nothing is adopted on a guess.
    """
    found = state.DISCOVERED_TOOLS
    if found is None:
        return False
    here = os.path.realpath(tool.script_path)
    return all(os.path.realpath(other.script_path) == here
               for other in found if other.skill_name == tool.skill_name)


def _opencode_owned(tool: ToolEntry) -> bool:
    """Did this installer copy the skill of *this* tool?

    An older version kept the mark under the skill name alone, with the
    signature of the tool that made the copy. This tool takes that mark over
    when its signature is the same, or when it is the only discovered tool with
    that skill name. A tool that changed since the copy has another signature,
    so the name has to be unique. Where several tools share the name, none
    takes it.
    """
    marks = _opencode_marks()
    if _mark_key(tool) in marks:
        return True
    legacy = marks.get(tool.skill_name)
    if legacy is not None and ((legacy and legacy == _tool_signature(tool))
                               or _skill_name_is_unique(tool)):
        marks[_mark_key(tool)] = legacy
        marks.pop(tool.skill_name, None)
        _write_marks(marks)
        return True
    return False


def _not_ours(tool: ToolEntry, own: str, what: str) -> str:
    """Why the copy at *own* is left alone."""
    if tool.skill_name in _opencode_marks():
        why = (f"several tools advertise the skill name '{tool.skill_name}'"
               if state.DISCOVERED_TOOLS is not None
               else "no tool discovery has run in this process")
        return (f"{own} is a copy an older version of the installer made, and "
                f"{why}, so the installer cannot tell whose it is. Delete the "
                f"folder by hand to continue")
    return f"{own} {what}; left as it is"


def _tool_signature(tool: ToolEntry) -> str:
    """A hash over the tool's .py and .md files ("" for a very large directory).

    The skill comes from those; state files a tool writes next to its script
    would otherwise mark the copy stale after every run.
    """
    from . import discovery
    sig = discovery._tree_signature(os.path.dirname(tool.script_path),
                                    discovery._FINGERPRINT_MAX_FILES)
    if sig is None:
        return ""
    code = [entry for entry in sig if entry[0].endswith((".py", ".md"))]
    return hashlib.sha256(json.dumps(code).encode()).hexdigest()


def _opencode_installed(tool: ToolEntry) -> bool:
    try:
        dirs = [_opencode_own_dir(tool)] + _opencode_shared_dirs(tool)
    except ValueError:
        return False
    return any(os.path.isfile(os.path.join(d, "SKILL.md")) for d in dirs)


def _opencode_install(tool: ToolEntry) -> Tuple[bool, str]:
    try:
        own = _opencode_own_dir(tool)
        shared = [d for d in _opencode_shared_dirs(tool)
                  if os.path.isfile(os.path.join(d, "SKILL.md"))]
    except ValueError as exc:
        return False, str(exc)
    if shared and not os.path.lexists(own):
        return True, f"opencode reads {shared[0]}"
    # A skill of that name the kit did not copy (one the user wrote) is not replaced.
    if os.path.lexists(own) and not _opencode_owned(tool):
        return False, _not_ours(tool, own, "exists and was not installed by this installer")
    # Copy what --install-skill writes to ~/.claude/skills. A copy that was not
    # there before is removed again, so the Claude Code target stays as it was.
    claude_dir = os.path.join(gi.CLAUDE_SKILLS_DIR, tool.skill_name)
    had_claude = os.path.lexists(claude_dir)
    ok, out = gi.install_skill_for_tool(tool)
    if not ok:
        return False, out
    try:
        if not os.path.isfile(os.path.join(claude_dir, "SKILL.md")):
            return False, f"{tool.name} --install-skill did not write {claude_dir}/SKILL.md"
        if os.path.islink(own) or os.path.isfile(own):
            os.unlink(own)
        elif os.path.isdir(own):
            shutil.rmtree(own)
        shutil.copytree(claude_dir, own, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    finally:
        if not had_claude:
            gi.uninstall_skill_for_tool(tool)
    _opencode_mark(tool, _tool_signature(tool))
    return True, f"copied the skill to {own}"


def _opencode_uninstall(tool: ToolEntry) -> Tuple[bool, str]:
    try:
        own = _opencode_own_dir(tool)
        shared_dirs = _opencode_shared_dirs(tool)
    except ValueError as exc:
        return False, str(exc)
    if os.path.lexists(own) and not _opencode_owned(tool):
        return False, _not_ours(tool, own, "was not installed by this installer")
    if os.path.islink(own):
        os.unlink(own)
        done = f"removed {own}"
    elif os.path.isdir(own):
        shutil.rmtree(own)
        done = f"removed {own}"
    else:
        done = f"{own} is not there"
    _opencode_mark(tool, None)
    for shared in shared_dirs:
        if os.path.isfile(os.path.join(shared, "SKILL.md")):
            return False, f"{done}, but opencode still loads the skill from {shared}"
    return True, done


def _opencode_stale(tool: ToolEntry) -> bool:
    """opencode's own copy may be older than the tool's skill.

    With a copy in ~/.claude/skills to compare against, it is stale when the
    two differ or the tool reports that copy stale. Without one, it is stale
    when a .py or .md file of the tool changed since the copy was made.
    """
    try:
        own = skills.read_installed_skill(tool.skill_name,
                                          os.path.dirname(_opencode_own_dir(tool)))
    except ValueError:
        return False
    if own is None:
        return False
    marks = _opencode_marks()
    stored = marks.get(_mark_key(tool))
    if stored is None:
        legacy = marks.get(tool.skill_name)     # a mark an older version wrote
        # Only a tool that _opencode_owned would take it over for can have it.
        if legacy is not None and ((legacy and legacy == _tool_signature(tool))
                                   or _skill_name_is_unique(tool)):
            stored = legacy
    if stored is None:
        return False                            # not the kit's skill: never stale
    claude = skills.read_installed_skill(tool.skill_name, gi.CLAUDE_SKILLS_DIR)
    if claude is not None:
        return own != claude or tool.skill_status == "stale"
    return stored != _tool_signature(tool)


def _opencode_retire(tool: ToolEntry, old: str) -> Tuple[bool, str]:
    """Remove opencode's own copy under a former skill name, if the kit made it.

    A copy in ~/.claude/skills that opencode also reads is the claude target's
    to retire, not this one's.
    """
    former = tool._replace(skill_name=old)
    try:
        own = _opencode_own_dir(former)
    except ValueError as exc:
        return False, str(exc)
    if not os.path.lexists(own):
        _opencode_mark(former, None)
        return True, f"{own} is not there"
    if not _opencode_owned(former):
        return False, _not_ours(former, own, "was not installed by this installer")
    if os.path.islink(own):
        os.unlink(own)
    else:
        shutil.rmtree(own)
    _opencode_mark(former, None)
    return True, f"skill {old} retired from {own}"


def opencode_target() -> SkillTarget:
    """opencode: it reads ``~/.claude/skills``; else its own copy in its config dir."""
    return SkillTarget(
        key="opencode",
        label="opencode",
        installed=_opencode_installed,
        install=_opencode_install,
        uninstall=_opencode_uninstall,
        stale=_opencode_stale,
        available=mcp_servers.opencode_available,
        retire=_opencode_retire,
    )


def _former_skills(target: SkillTarget, tool: ToolEntry) -> List[str]:
    """The former skill names of *tool* that *target* still has a copy under."""
    if target.retire is None or not tool.skill_name:
        return []
    found = []
    for old in gi.former_names(tool):
        if old == tool.skill_name:
            continue
        try:
            former = tool._replace(skill_name=_checked_skill_name(old))
            # ~/.claude/skills/<old> counts only when it names itself <old>:
            # a skill of that name someone else wrote is no former copy.
            # opencode retires only its own copy, so only that one counts;
            # a copy in the shared directories is the claude target's.
            if target.key == "claude":
                there = gi.former_skill_installed(tool, old)
            elif target.key == "opencode":
                there = (os.path.isfile(os.path.join(_opencode_own_dir(former), "SKILL.md"))
                         and _opencode_owned(former))
            else:
                there = target.installed(former)
            if there:
                found.append(old)
        except (ValueError, OSError):
            continue
    return found


def with_replaces(target: SkillTarget) -> SkillTarget:
    """*target*, told about renamed skills (PROTOCOL.md § Renaming a tool).

    A copy under a former name counts as the skill being there but stale, so
    every screen and ``--check`` refresh it. Installing writes the new name
    and then retires the old ones; removing removes both. A target without
    ``retire`` is returned as it is.
    """
    if target.retire is None or getattr(target.install, "_with_replaces", False):
        return target

    def installed(tool: ToolEntry) -> bool:
        return target.installed(tool) or bool(_former_skills(target, tool))

    def stale(tool: ToolEntry) -> bool:
        return bool(_former_skills(target, tool)) or target.stale(tool)

    def _retire_all(tool: ToolEntry, ok: bool, out: str) -> Tuple[bool, str]:
        lines = [out] if out else []
        for old in _former_skills(target, tool):
            done, msg = target.retire(tool, old)
            ok = ok and done
            if msg:
                lines.append(msg)
        return ok, "\n".join(lines)

    def install(tool: ToolEntry) -> Tuple[bool, str]:
        ok, out = target.install(tool)
        return _retire_all(tool, ok, out) if ok else (ok, out)

    def uninstall(tool: ToolEntry) -> Tuple[bool, str]:
        if target.installed(tool):
            ok, out = target.uninstall(tool)
        else:
            ok, out = True, ""
        return _retire_all(tool, ok, out)

    install._with_replaces = True   # type: ignore[attr-defined]
    return target._replace(installed=installed, stale=stale, install=install,
                           uninstall=uninstall)


def default_targets() -> List[SkillTarget]:
    return [with_replaces(claude_target()), with_replaces(opencode_target())]


def skill_targets() -> List[SkillTarget]:
    """The wrapper's ``run(skill_targets=...)``, else the built-in ones."""
    chosen = gi.SKILL_TARGETS
    return [with_replaces(t) for t in chosen] if chosen is not None else default_targets()


def present(targets: List) -> List:
    """The skill or MCP targets whose harness this host has."""
    return mcp_servers.present(targets)


def prefer_tui(*, force_tui: bool = False, force_gui: bool = False,
               have_tk: bool = True, environ: Optional[Dict[str, str]] = None) -> bool:
    """Decide between this screen and tkinter.

    Explicit flags win. Without them, tkinter runs only when it is importable
    and a display is reachable (``DISPLAY`` or ``WAYLAND_DISPLAY`` set).

    Windows has no DISPLAY variable and ships tkinter with Python, so there the
    answer is just whether ``--tui`` was passed.
    """
    if force_tui:
        return True
    if force_gui:
        return False
    if host.IS_WINDOWS:
        return force_tui
    if not have_tk:
        return True
    env = os.environ if environ is None else environ
    return not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))


@dataclass
class Row:
    tool: ToolEntry
    install: bool
    skill: bool
    mcp: bool = False
    mcp_was: bool = False   # the MCP box's state at the start (or after the last Apply)
    hook: bool = False
    hook_was: bool = False  # the same for the Hook box

    @property
    def has_skill(self) -> bool:
        return bool(self.tool.skill_name)

    @property
    def has_mcp(self) -> bool:
        return bool(self.tool.mcp_name and self.tool.mcp_command)

    @property
    def has_hook(self) -> bool:
        return bool(self.tool.claude_hooks)


def default_rows(tools: List[ToolEntry], preselect: Optional[bool] = None,
                 skill_installed: Optional[Callable[[ToolEntry], bool]] = None,
                 mcp_targets: Optional[List[mcp_servers.McpTarget]] = None,
                 hook_targets: Optional[List[claude_hooks.HookTarget]] = None) -> List[Row]:
    """Initial tick state.

    ``preselect=None`` ticks everything on a host where none of the tools is
    installed yet (a first run) and otherwise mirrors what is installed.
    ``True`` always ticks everything, ``False`` always mirrors the host.
    A Claude Code plugin row always mirrors the host: several rows can name
    one plugin, and installing one disables the others. MCP always mirrors
    the host (any of *mcp_targets*): a registered server starts with every
    session of its harness, so nothing ticks it by default. ``mcp_was``
    records that state for :func:`plan`. Hook does the same with
    *hook_targets*: a hook runs in every session.
    """
    installed = [gi.is_installed(t) for t in tools]
    if preselect is None:
        preselect = not any(installed)
    if skill_installed is None:
        skill_installed = lambda tool: gi._skill_installed(tool.skill_name)  # noqa: E731
    rows = []
    for tool, is_in in zip(tools, installed):
        want = True if preselect and not tool.claude_plugin and not tool.source_repo else is_in
        skill = bool(tool.skill_name) and (want if preselect else skill_installed(tool))
        mcp = (bool(tool.mcp_name and tool.mcp_command)
               and bool(mcp_servers.registered_with(tool.mcp_name, mcp_targets or [],
                                                tool.mcp_command)))
        hook = bool(tool.claude_hooks) and bool(
            claude_hooks.installed_with(tool.name, hook_targets or []))
        rows.append(Row(tool, want, skill, mcp, mcp_was=mcp, hook=hook, hook_was=hook))
    return rows


class Step(NamedTuple):
    kind: str       # install | update | remove | skill_install | skill_remove | mcp_install | mcp_remove | mcp_foreign | hook_*
    tool: ToolEntry
    target: Optional[object] = None     # a SkillTarget, McpTarget for mcp_*, HookTarget for hook_*
    add_missing: bool = True            # hook_*: may a target without the hooks get them?


def plan(rows: List[Row], targets: List[SkillTarget], active: Set[str],
         mcp_targets: Optional[List[mcp_servers.McpTarget]] = None,
         mcp_active: Optional[Set[str]] = None,
         hook_targets: Optional[List[claude_hooks.HookTarget]] = None,
         hook_active: Optional[Set[str]] = None) -> List[Step]:
    """What Apply would do, in order: tools, then skills per active target, then
    MCP servers, then hooks.

    An MCP server is added to the active targets only when its box was ticked
    since the start (``row.mcp_was`` false), as in the window. An outdated
    command is replaced, and an unticked server removed, on every target that
    has the name. A box that started unticked and still is changes nothing.
    Hooks follow the same rules (:func:`claude_hooks.needs_change`).
    """
    steps: List[Step] = []
    for row in rows:
        current = gi.is_installed(row.tool)
        if row.install and not current:
            steps.append(Step("install", row.tool))
        elif row.install and current and gi.needs_update(row.tool):
            steps.append(Step("update", row.tool))
        elif not row.install and current:
            steps.append(Step("remove", row.tool))
    for row in rows:
        if not row.has_skill:
            continue
        for target in targets:
            if target.key not in active:
                continue
            have = target.installed(row.tool)
            if row.skill and row.install and (not have or target.stale(row.tool)):
                steps.append(Step("skill_install", row.tool, target))
            elif not row.skill and have:
                steps.append(Step("skill_remove", row.tool, target))
    for row in rows:
        if not row.has_mcp or (row.mcp and not row.install) or not (row.mcp or row.mcp_was):
            continue
        argv = [str(a) for a in row.tool.mcp_command]
        for target in mcp_targets or []:
            try:
                have = target.registered().get(row.tool.mcp_name)
            except Exception:  # an unreadable config is left alone
                continue
            add_missing = not row.mcp_was and target.key in (mcp_active or set())
            ours = have is None or mcp_servers.is_ours(target.key, row.tool.mcp_name, have, argv)
            todo = mcp_servers.action(have, argv, row.mcp, add_missing, ours)
            if todo in ("install", "remove", "foreign"):
                steps.append(Step(f"mcp_{todo}", row.tool, target))
    for row in rows:
        if not row.has_hook or (row.hook and not row.install) or not (row.hook or row.hook_was):
            continue
        for target in hook_targets or []:
            add_missing = not row.hook_was and target.key in (hook_active or set())
            try:
                todo = claude_hooks.needs_change(row.tool.name, row.tool.claude_hooks,
                                                 row.hook, target, add_missing)
            except Exception:  # an unreadable config is left alone
                continue
            if todo:
                steps.append(Step("hook_install" if row.hook else "hook_remove", row.tool,
                                  target, add_missing))
    return steps


_HINT_RE = re.compile(r"^(?:Run|run):\s*(.+)$")


def _hint(output: str) -> Optional[str]:
    """The ``Run: ...`` line a tool prints after installing, if any."""
    for line in output.splitlines():
        match = _HINT_RE.match(line.strip())
        if match:
            return match.group(1).strip()
    return None


def _removed_something(result: Dict[str, object]) -> bool:
    """A tool, skill or MCP server was removed: a listed repo may be unused now."""
    return bool(result.get("remove") or result.get("skill_remove") or result.get("mcp_remove"))


def execute(steps: List[Step], log: Callable[[str], None]) -> Dict[str, object]:
    """Run the steps, logging one line per action plus the tool's own output."""
    counts: Counter = Counter()
    hint = None
    failed: Set[str] = set()   # script paths whose install or update failed
    # Script paths whose skill this Apply writes to ~/.claude/skills.
    claude_skill = {s.tool.script_path for s in steps if s.kind == "skill_install"
                    and s.target is not None and s.target.key == "claude"}
    for step in steps:
        tool, target = step.tool, step.target
        if step.kind == "skill_install" and tool.script_path in failed:
            # A skill tells the agent to run the tool; without the tool it misleads.
            log(f"Skill {tool.skill_name} skipped: {tool.name} did not install")
            continue
        if step.kind == "mcp_install" and tool.script_path in failed:
            log(f"MCP server {tool.mcp_name} skipped: {tool.name} did not install")
            continue
        if step.kind == "hook_install" and tool.script_path in failed:
            log(f"Hooks of {tool.name} skipped: {tool.name} did not install")
            continue
        # PROTOCOL.md lets a tool's --install write ~/.claude/skills/<name> by
        # itself. When that directory did not exist before and no step asks for
        # the claude target, the copy is removed after the install.
        stray = (step.kind in ("install", "update") and bool(tool.skill_name)
                 and tool.script_path not in claude_skill
                 and not os.path.lexists(os.path.join(gi.CLAUDE_SKILLS_DIR, tool.skill_name)))
        if step.kind == "install":
            log(f"Installing {tool.name}")
            ok, out = gi.install_row(tool)
        elif step.kind == "update":
            log(f"Updating {tool.name}")
            old_alias = gi._find_alias_for_script(tool.script_path)
            if old_alias and old_alias != tool.alias:
                aliases = gi._load_aliases()
                if old_alias in aliases:
                    del aliases[old_alias]
                    gi._save_aliases(aliases)
                log(f"  alias {old_alias} -> {tool.alias}")
            ok, out = gi.install_row(tool)
        elif step.kind == "remove":
            log(f"Removing {tool.name}")
            if gi.is_autostart_enabled(tool):
                gi.disable_autostart(tool)
            ok, out = gi.remove_row(tool)
        elif step.kind in ("skill_install", "skill_remove") and target is not None:
            adding = step.kind == "skill_install"
            log(f"Skill {tool.skill_name} {'->' if adding else 'removed from'} {target.key}")
            try:
                ok, out = target.install(tool) if adding else target.uninstall(tool)
            except Exception as exc:  # e.g. a copy into a config dir that is not writable
                ok, out = False, str(exc)
        elif step.kind == "mcp_foreign" and target is not None:
            # Nothing runs: the server is not ours. Say why, as the window does.
            try:
                have = target.registered().get(tool.mcp_name)
            except Exception:
                have = None
            log(mcp_servers.foreign_message(tool.mcp_name, target, have,
                                            [str(a) for a in tool.mcp_command]))
            continue
        elif step.kind in ("mcp_install", "mcp_remove") and target is not None:
            adding = step.kind == "mcp_install"
            log(f"MCP server {tool.mcp_name} {'->' if adding else 'removed from'} {target.key}")
            try:
                ok, out = (mcp_servers.install_on(target, tool.mcp_name, tool.mcp_command)
                           if adding else mcp_servers.uninstall_on(target, tool.mcp_name))
            except (mcp_servers.McpError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                ok, out = False, str(exc)
        elif step.kind in ("hook_install", "hook_remove") and target is not None:
            adding = step.kind == "hook_install"
            log(f"Hooks of {tool.name} {'->' if adding else 'removed from'} {target.key}")
            try:
                ok, out = claude_hooks.apply_target(tool.name, tool.claude_hooks, adding,
                                                    target, step.add_missing)
            except (claude_hooks.HookError, OSError, ValueError) as exc:
                ok, out = False, str(exc)
        else:  # pragma: no cover - plan() never emits anything else
            continue
        counts[step.kind if ok else "errors"] += 1
        if not ok and step.kind in ("install", "update"):
            failed.add(tool.script_path)
        log(f"  {'ok' if ok else 'FAILED'}")
        for line in (out or "").splitlines():
            log(f"    {line}")
        if ok and out:
            hint = _hint(out) or hint
        if stray and gi._skill_installed(tool.skill_name):
            gone, gone_out = gi.uninstall_skill_for_tool(tool)
            if gone:
                log(f"  removed ~/.claude/skills/{tool.skill_name}: --install wrote it, "
                    "but the claude skill target is not chosen")
            else:
                counts["errors"] += 1
                log(f"  FAILED to remove ~/.claude/skills/{tool.skill_name}, which "
                    f"--install wrote: {gone_out}")
    gi.refresh_desktop_database()
    result: Dict[str, object] = dict(counts)
    result["hint"] = hint
    return result


def summary(result: Dict[str, object]) -> str:
    parts = []
    for kind, label in (("install", "installed"), ("update", "updated"),
                        ("remove", "removed"), ("skill_install", "skills written"),
                        ("skill_remove", "skills removed"),
                        ("mcp_install", "MCP servers registered"),
                        ("mcp_remove", "MCP servers removed"),
                        ("hook_install", "hook sets written"),
                        ("hook_remove", "hook sets removed"), ("errors", "errors")):
        if result.get(kind):
            parts.append(f"{result[kind]} {label}")
    return ", ".join(parts) if parts else "nothing to do"


# --- headless apply -----------------------------------------------------------

def _matches(tool: ToolEntry, name: str) -> bool:
    if tool.source_repo:
        # A listed repo is picked by its exact name, case included: `simfilm` must
        # not pick `SimFilm`. Only when no row of an installed tool answers to that
        # name (see apply_headless).
        return name.strip() == tool.source_repo
    name = name.strip().lower()
    names = {tool.alias.lower(), tool.name.lower(), tool.skill_name.lower(),
             tool.desktop_file.lower().removesuffix(".desktop")}
    # The directory name stands for every row of a tool, but plugin rows
    # exclude each other, so those are matched by their own names only.
    if not tool.claude_plugin:
        names.add(os.path.basename(os.path.dirname(tool.script_path)).lower())
    return name in names - {""}


def apply_headless(tools: List[ToolEntry], names: str, target_keys: str = "claude",
                   targets: Optional[List[SkillTarget]] = None, mcp_keys: str = "",
                   mcp_targets: Optional[List[mcp_servers.McpTarget]] = None,
                   hook_keys: str = "",
                   hook_targets: Optional[List[claude_hooks.HookTarget]] = None) -> int:
    """``--apply NAMES [--skill-target KEYS] [--mcp-target KEYS] [--hook-target KEYS]``:
    install the named tools and their skills without a screen, register their
    MCP servers with the harnesses in *mcp_keys* and write their hooks into the
    harnesses in *hook_keys* (none of either by default). Tools not named are
    left as they are. Returns 0, 1 on errors, 2 on an unknown name."""
    targets = list(targets) if targets is not None else skill_targets()
    mcp_targets = list(mcp_targets) if mcp_targets is not None else mcp_servers.targets()
    hook_targets = list(hook_targets) if hook_targets is not None else claude_hooks.targets()
    wanted = [n.strip() for n in names.split(",") if n.strip()]
    if wanted == ["all"]:
        # Plugin rows exclude each other, so "all" leaves them to be named. A
        # listed repo that is not installed is cloned only when named.
        chosen = [t for t in tools if not t.claude_plugin and not t.source_repo]
    else:
        chosen = []
        for name in wanted:
            hits = [t for t in tools if not t.source_repo and _matches(t, name)]
            if not hits:
                hits = [t for t in tools if t.source_repo and _matches(t, name)]
            if not hits:
                known = ", ".join(sorted({t.alias or t.name for t in tools}))
                print(f"Unknown tool '{name}'. Known: {known}", file=sys.stderr)
                return 2
            chosen.extend(h for h in hits if h not in chosen)
    keys = {k.strip() for k in target_keys.split(",") if k.strip()} - {"none"}
    unknown = keys - {t.key for t in targets}
    if unknown:
        print(f"Unknown skill target(s) {sorted(unknown)}. Known: "
              f"{[t.key for t in targets]}", file=sys.stderr)
        return 2
    mkeys = {k.strip() for k in mcp_keys.split(",") if k.strip()} - {"none"}
    unknown = mkeys - {t.key for t in mcp_targets}
    if unknown:
        print(f"Unknown MCP target(s) {sorted(unknown)}. Known: "
              f"{[t.key for t in mcp_targets]}", file=sys.stderr)
        return 2
    hkeys = {k.strip() for k in hook_keys.split(",") if k.strip()} - {"none"}
    unknown = hkeys - {t.key for t in hook_targets}
    if unknown:
        print(f"Unknown hook target(s) {sorted(unknown)}. Known: "
              f"{[t.key for t in hook_targets]}", file=sys.stderr)
        return 2
    rows = [Row(t, True, bool(t.skill_name) and bool(keys),
                bool(t.mcp_name and t.mcp_command) and bool(mkeys),
                hook=bool(t.claude_hooks) and bool(hkeys)) for t in chosen]
    # Only the targets in mkeys and hkeys are touched: without the flags, none.
    steps = plan(rows, targets, keys, [t for t in mcp_targets if t.key in mkeys], mkeys,
                 [t for t in hook_targets if t.key in hkeys], hkeys)
    if not steps:
        print("Nothing to do: already installed.")
        return 0
    result = execute(steps, print)
    if _removed_something(result):
        gi.prune_repos(tools)
    print(f"Done: {summary(result)}.")
    hint = result.get("hint")
    if hint:
        print(f"Run: {hint}")
    elif result.get("install") or result.get("update"):
        print(host.shell_hint())
    return 1 if result.get("errors") else 0


# --- the screen ---------------------------------------------------------------

SORT_COLUMNS = (
    ("tool", False),
    ("inst", True),
    ("skill", True),
    ("mcp", True),
    ("hook", True),
    ("handle", False),
    ("status", True),
)
_SORT_COL_KEYS = [key for key, _ in SORT_COLUMNS]
_SORT_COL_DEFAULT_DESC = dict(SORT_COLUMNS)
_TUI_STATUS_RANK = {"update": 2, "installed": 1, "-": 0, "": 0}


def _row_handle(tool: ToolEntry) -> str:
    return tool.claude_plugin or (tool.alias if "Icon" not in tool.tags
                                  else tool.desktop_file)


def cycle_sort_column(current_col: Optional[str]) -> Tuple[Optional[str], bool]:
    """Cycle through TUI sort columns: None → tool → inst → … → status → None."""
    if current_col is None:
        nxt = _SORT_COL_KEYS[0]
        return nxt, _SORT_COL_DEFAULT_DESC[nxt]
    try:
        idx = _SORT_COL_KEYS.index(current_col)
    except ValueError:
        return None, False
    if idx + 1 >= len(_SORT_COL_KEYS):
        return None, False
    nxt = _SORT_COL_KEYS[idx + 1]
    return nxt, _SORT_COL_DEFAULT_DESC[nxt]


def sort_rows(rows: Sequence[Row], col: Optional[str], descending: bool,
              status_by_id: Optional[Dict[int, str]] = None) -> List[Row]:
    """Return *rows* sorted by *col* with A→Z tool name tie-breaking."""
    if col is None:
        return list(rows)
    status_by_id = status_by_id or {}

    def _name(r: Row) -> str:
        return r.tool.name.casefold()

    if col == "tool":
        return sorted(rows, key=_name, reverse=descending)

    def _val(r: Row):
        if col == "inst":
            return 1 if r.install else 0
        if col == "skill":
            return (2 if r.skill else 1) if r.has_skill else 0
        if col == "mcp":
            return (2 if r.mcp else 1) if r.has_mcp else 0
        if col == "hook":
            return (2 if r.hook else 1) if r.has_hook else 0
        if col == "handle":
            return _row_handle(r.tool).casefold()
        if col == "status":
            return _TUI_STATUS_RANK.get(status_by_id.get(id(r), ""), 0)
        return _name(r)

    by_name = sorted(rows, key=_name)
    return sorted(by_name, key=_val, reverse=descending)


@dataclass
class _State:
    rows: List[Row]
    targets: List[SkillTarget]
    active: Set[str]
    title: str
    mcp_targets: List[mcp_servers.McpTarget] = field(default_factory=list)
    mcp_active: Set[str] = field(default_factory=set)
    hook_targets: List[claude_hooks.HookTarget] = field(default_factory=list)
    hook_active: Set[str] = field(default_factory=set)
    cursor: int = 0
    status: Dict[int, str] = field(default_factory=dict)   # row index -> label
    log: List[str] = field(default_factory=list)
    busy: bool = False
    result: Optional[Dict[str, object]] = None
    events: "queue.Queue" = field(default_factory=queue.Queue)
    upgrades: List["upgrade.Item"] = field(default_factory=list)
    restart: bool = False   # an upgrade changed the installer; start it again on exit
    sort_col: Optional[str] = None
    sort_desc: bool = False
    default_order: List[Row] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.default_order:
            self.default_order = list(self.rows)

    def apply_sort(self) -> None:
        if not self.rows:
            return
        selected = self.rows[self.cursor] if 0 <= self.cursor < len(self.rows) else None
        status_by_id = {id(row): self.status.get(i, "") for i, row in enumerate(self.rows)}
        if self.sort_col is None:
            self.rows = list(self.default_order)
        else:
            self.rows = sort_rows(self.rows, self.sort_col, self.sort_desc, status_by_id)
        self.status = {i: status_by_id.get(id(row), "") for i, row in enumerate(self.rows)}
        if selected is not None:
            for i, row in enumerate(self.rows):
                if row is selected:
                    self.cursor = i
                    break

    def refresh_status(self) -> None:
        for i, row in enumerate(self.rows):
            if row.tool.claude_plugin:
                # Installing one plugin row can disable another; untick it so
                # the next Apply does not switch it back on.
                row.install = gi.is_installed(row.tool)
            if gi.is_installed(row.tool):
                self.status[i] = "update" if gi.needs_update(row.tool) else "installed"
            else:
                self.status[i] = "-"
            if row.has_mcp:
                row.mcp_was = mcp_servers.box_state(
                    row.tool.mcp_name, self.mcp_targets, row.tool.mcp_command,
                    row.mcp and gi.is_installed(row.tool))
            if row.has_hook:
                row.hook_was = bool(claude_hooks.installed_with(row.tool.name,
                                                                self.hook_targets))


def _worker(steps: List[Step], events: "queue.Queue",
            tools: Optional[Sequence[ToolEntry]] = None) -> None:
    try:
        result = execute(steps, lambda msg: events.put(("log", msg)))
        if tools is not None and _removed_something(result):
            gi.prune_repos(tools)
    except Exception as exc:  # the screen must come back whatever a tool did
        events.put(("log", f"  FAILED: {exc}"))
        result = {"errors": 1, "hint": None}
    events.put(("done", result))


def _check_worker(events: "queue.Queue") -> None:
    try:
        items = upgrade.check()
    except Exception:  # an upgrade check must never take the screen down
        items = []
    events.put(("upgrades", items))


def _upgrade_worker(items, tools: List[ToolEntry], events: "queue.Queue") -> None:
    try:
        result = upgrade.upgrade(items, tools, lambda msg, tag="info": events.put(("log", msg)))
    except Exception as exc:
        events.put(("log", f"  FAILED: {exc}"))
        result = {"changed": False, "errors": 1}
    events.put(("upgraded", result))


def hook_line(tool: ToolEntry) -> str:
    """What a row's hooks run, for the line under the description; "" without hooks."""
    if not tool.claude_hooks:
        return ""
    return "Hook " + " | ".join(spec.label() for spec in tool.claude_hooks)


def _fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    return text if len(text) <= width else text[:max(width - 1, 0)] + "…"


def _put(scr, y: int, x: int, text: str, attr: int = 0) -> None:
    """addstr that tolerates the bottom-right cell and a shrinking terminal."""
    import curses
    height, width = scr.getmaxyx()
    if y < 0 or y >= height or x >= width:
        return
    try:
        scr.addstr(y, x, _fit(text, width - x - 1), attr)
    except curses.error:
        pass


def _draw(scr, st: _State) -> None:
    import curses
    scr.erase()
    height, width = scr.getmaxyx()
    _put(scr, 0, 1, st.title, curses.A_BOLD)
    _put(scr, 1, 1, "Space install   s skill   m MCP   h hook   1-9 target   a all   n none   "
                    "o/O sort   Enter apply   " + ("u upgrade   " if st.upgrades else "") + "q quit",
         curses.A_DIM)
    tline = "Skills go to:"
    for i, target in enumerate(st.targets, start=1):
        tick = "x" if target.key in st.active else " "
        tline += f"   [{tick}] {i} {target.label}"
    _put(scr, 2, 1, tline)
    top = 3
    if st.mcp_targets and any(r.has_mcp for r in st.rows):
        mline = "MCP servers go to:"
        for i, target in enumerate(st.mcp_targets, start=len(st.targets) + 1):
            tick = "x" if target.key in st.mcp_active else " "
            mline += f"   [{tick}] {i} {target.label}"
        _put(scr, top, 1, mline)
        top += 1
    if st.hook_targets and any(r.has_hook for r in st.rows):
        hline = "Hooks go to:"
        first_key = len(st.targets) + len(st.mcp_targets) + 1
        for i, target in enumerate(st.hook_targets, start=first_key):
            tick = "x" if target.key in st.hook_active else " "
            hline += f"   [{tick}] {i} {target.label}"
        _put(scr, top, 1, hline)
        top += 1
    _put(scr, top, 1, "─" * (width - 2))
    name_w = max(12, min(28, max((len(r.tool.name) for r in st.rows), default=12)))
    arrow = "▼" if st.sort_desc else "▲"

    def _hdr(col_key: str, text: str, col_w: int = 0) -> str:
        lbl = f"{text}{arrow}" if st.sort_col == col_key else text
        return f"{lbl:<{col_w}}" if col_w else lbl

    header = (f"  {_hdr('inst', 'Inst', 5)} {_hdr('skill', 'Skill', 6)} {_hdr('mcp', 'MCP', 4)} "
              f"{_hdr('hook', 'Hook', 5)} {_hdr('tool', 'Tool', name_w)}  {_hdr('handle', 'Alias / shortcut', 20)}  "
              f"{_hdr('status', 'Status')}")
    _put(scr, top + 1, 1, header, curses.A_UNDERLINE)

    # One line under the list for the description, and one more for the
    # commands a hook row runs, so the user sees them before Apply.
    detail = 2 if any(r.has_hook for r in st.rows) else 1
    log_lines = max(3, min(10, height - 7 - detail - len(st.rows)))
    list_top = top + 2
    list_height = max(1, height - list_top - log_lines - 1 - detail)
    first = max(0, st.cursor - list_height + 1) if st.cursor >= list_height else 0
    for shown, i in enumerate(range(first, min(len(st.rows), first + list_height))):
        row = st.rows[i]
        tool = row.tool
        inst = "[x]" if row.install else "[ ]"
        if row.has_skill:
            skill = "[x]" if row.skill else "[ ]"
        else:
            skill = "   "
        mcp = ("[x]" if row.mcp else "[ ]") if row.has_mcp else "   "
        handle = _row_handle(tool)
        hook = ("[x]" if row.hook else "[ ]") if row.has_hook else "   "
        line = (f"{inst}   {skill}    {mcp}  {hook}   {_fit(tool.name, name_w):<{name_w}}  "
                f"{_fit(handle, 20):<20}  {st.status.get(i, '')}")
        attr = curses.A_REVERSE if i == st.cursor and not st.busy else 0
        _put(scr, list_top + shown, 1, (">" if i == st.cursor else " ") + line, attr)
    if st.rows and st.cursor < len(st.rows):
        desc = st.rows[st.cursor].tool.description
        _put(scr, list_top + list_height, 1, _fit(desc, width - 3), curses.A_DIM)
        if detail > 1:
            _put(scr, list_top + list_height + 1, 1,
                 _fit(hook_line(st.rows[st.cursor].tool), width - 3), curses.A_DIM)

    log_top = list_top + list_height + detail
    label = " working… " if st.busy else (f" done: {summary(st.result)} " if st.result else " log ")
    _put(scr, log_top, 1, "─" * 3 + label + "─" * max(0, width - 6 - len(label)))
    for shown, line in enumerate(st.log[-(log_lines - 1):] if log_lines > 1 else []):
        _put(scr, log_top + 1 + shown, 1, line)
    scr.refresh()


def _drain(st: _State) -> None:
    while True:
        try:
            kind, payload = st.events.get_nowait()
        except queue.Empty:
            return
        if kind == "log":
            st.log.append(str(payload))
        elif kind == "done":
            st.result = payload
            st.busy = False
            st.refresh_status()
            hint = payload.get("hint")
            st.log.append(f"Done: {summary(payload)}" + (f" — run: {hint}" if hint else ""))
        elif kind == "upgrades":
            st.upgrades = list(payload)
            # The commit titles go first: the log pane can be two lines high,
            # and the line that names the u key has to stay in view.
            for item in st.upgrades:
                if item.changes:
                    st.log.append(f"New in {item.name}:")
                    st.log.extend(f"  {line}" for line in item.change_lines(3))
            if st.upgrades:
                st.log.append("Upgrade available: "
                              + " · ".join(item.label() for item in st.upgrades)
                              + " — press u")
        elif kind == "upgraded":
            st.busy = False
            if payload["changed"] and not payload["errors"]:
                st.restart = True
            else:
                st.log.append("Upgrade finished with errors; see above." if payload["errors"]
                              else "Nothing was upgraded.")


def _loop(scr, st: _State) -> None:
    import curses
    curses.curs_set(0)
    try:
        curses.use_default_colors()
    except curses.error:
        pass
    scr.keypad(True)
    scr.timeout(100)
    while True:
        _drain(st)
        if st.restart:
            return
        _draw(scr, st)
        ch = scr.getch()
        if ch == -1 or st.busy:
            continue
        if ch in (ord("q"), 27):
            return
        if ch in (curses.KEY_UP, ord("k")):
            st.cursor = max(0, st.cursor - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            st.cursor = min(len(st.rows) - 1, st.cursor + 1)
        elif ch == ord(" ") and st.rows:
            row = st.rows[st.cursor]
            row.install = not row.install
            row.skill = row.install and row.has_skill
            row.mcp = row.mcp and row.install
            row.hook = row.hook and row.install
        elif ch == ord("s") and st.rows:
            row = st.rows[st.cursor]
            if row.install and row.has_skill:
                row.skill = not row.skill
        elif ch == ord("m") and st.rows:
            row = st.rows[st.cursor]
            if row.install and row.has_mcp:
                row.mcp = not row.mcp
        elif ch == ord("h") and st.rows:
            row = st.rows[st.cursor]
            if row.install and row.has_hook:
                row.hook = not row.hook
        elif ord("1") <= ch <= ord("9"):
            idx = ch - ord("1")
            if idx < len(st.targets):
                st.active.symmetric_difference_update({st.targets[idx].key})
            elif idx - len(st.targets) < len(st.mcp_targets):
                key = st.mcp_targets[idx - len(st.targets)].key
                st.mcp_active.symmetric_difference_update({key})
            elif idx - len(st.targets) - len(st.mcp_targets) < len(st.hook_targets):
                key = st.hook_targets[idx - len(st.targets) - len(st.mcp_targets)].key
                st.hook_active.symmetric_difference_update({key})
        elif ch == ord("a"):
            for row in st.rows:
                if not row.tool.source_repo:     # a listed repo is picked by name, not by "all"
                    row.install, row.skill = True, row.has_skill
        elif ch == ord("n"):
            for row in st.rows:
                row.install = row.skill = row.mcp = row.hook = False
        elif ch == ord("o"):
            st.sort_col, st.sort_desc = cycle_sort_column(st.sort_col)
            st.apply_sort()
        elif ch == ord("O"):
            if st.sort_col is None:
                st.sort_col, st.sort_desc = "tool", True
            else:
                st.sort_desc = not st.sort_desc
            st.apply_sort()
        elif ch == ord("u") and st.upgrades:
            items, st.upgrades = st.upgrades, []
            st.result = None
            st.busy = True
            threading.Thread(target=_upgrade_worker,
                             args=(items, [row.tool for row in st.rows], st.events),
                             daemon=True).start()
        elif ch in (curses.KEY_ENTER, 10, 13, ord("i")):
            steps = plan(st.rows, st.targets, st.active, st.mcp_targets, st.mcp_active,
                         st.hook_targets, st.hook_active)
            if not steps:
                st.log.append("Nothing to do.")
                continue
            st.result = None
            st.busy = True
            threading.Thread(target=_worker,
                             args=(steps, st.events, [r.tool for r in st.rows]), daemon=True).start()


def run_tui(tools: List[ToolEntry], *, targets: Optional[List[SkillTarget]] = None,
            preselect: Optional[bool] = None, title: str = "Tools installer",
            mcp_targets: Optional[List[mcp_servers.McpTarget]] = None,
            hook_targets: Optional[List[claude_hooks.HookTarget]] = None) -> int:
    """Open the screen. Returns 0, or 1 when the last Apply reported errors."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("The text installer needs an interactive terminal. "
              "Use --list for a listing, or run this from a shell.", file=sys.stderr)
        return 2
    if not tools:
        print("No tools found.", file=sys.stderr)
        return 1
    try:
        import curses
    except ImportError:
        print("The text screen needs the curses module, which Python for "
              "Windows does not include. Install it with: "
              "pip install windows-curses", file=sys.stderr)
        return 1
    targets = list(targets) if targets is not None else skill_targets()
    targets = present(targets) or targets
    mcp_targets = present(list(mcp_targets) if mcp_targets is not None else mcp_servers.targets())
    hook_targets = present(list(hook_targets) if hook_targets is not None
                           else claude_hooks.targets())
    rows = default_rows(tools, preselect,
                        skill_installed=targets[0].installed if targets else lambda _t: False,
                        mcp_targets=mcp_targets, hook_targets=hook_targets)
    st = _State(rows=rows, targets=targets, active={targets[0].key} if targets else set(),
                title=title,
                mcp_targets=mcp_targets,
                mcp_active={mcp_targets[0].key} if mcp_targets else set(),
                hook_targets=hook_targets,
                hook_active={hook_targets[0].key} if hook_targets else set())
    st.refresh_status()
    threading.Thread(target=_check_worker, args=(st.events,), daemon=True).start()
    curses.wrapper(lambda scr: _loop(scr, st))
    if st.restart:
        print("Upgraded. Starting the installer again...")
        host.restart(upgrade.restart_argv())
    if st.result is not None:
        print(f"Done: {summary(st.result)}.")
        hint = st.result.get("hint")
        if hint:
            print(f"Run: {hint}")
        elif st.result.get("install") or st.result.get("update"):
            print(host.shell_hint())
        return 1 if st.result.get("errors") else 0
    return 0
