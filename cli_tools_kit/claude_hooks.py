"""Claude Code hooks that tools bring along (the installer's Hook column).

A tool that advertises ``claude_hooks`` asks for commands that Claude Code runs
on its hook events, the way a tool with ``mcp_name`` brings an MCP server. The
installer shows a Hook checkbox on the tool's row and writes those hooks into
the harness's settings. The tool itself needs no hook code beyond the command
it names.

Each advertised hook is a :class:`HookSpec`: the event, an optional matcher,
the command (the advertised argv joined with :func:`shlex.join`) and an
optional timeout in seconds.

Each harness is a :class:`HookTarget`. One is built in:

- **Claude Code**, user scope: the ``hooks`` object of ``~/.claude/settings.json``.
  Claude Code has no command that adds a hook, so the kit edits the file. It
  changes only ``hooks``, keeps every other key and the key order, writes
  through a temp file and a rename in the same directory, keeps the file's
  mode, and saves ``settings.json.cli-tools-kit.bak`` once before its first
  write. Like the MCP column it ignores an inherited ``CLAUDE_CONFIG_DIR``: the
  default target is ``~/.claude``, and another config directory is another
  target (:func:`claude_code_target` takes ``config_dir``).

A hook entry in settings.json has no field that says who wrote it. The kit
keeps a register in the identity's config directory
(``~/.config/<slug>/claude_hooks.json``): tool name -> the hooks the kit wrote
for it, per target. Removing touches only entries that match a registered one
exactly, so a hook written by hand is never removed. A registered entry that
is no longer in the settings counts as not installed and leaves the register
on the next apply. A wrapper adds harnesses with ``run(hook_targets=[...])``.
"""

from __future__ import annotations

import json
import ntpath
import os
import posixpath
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple


class HookError(Exception):
    pass


# The hook events Claude Code knows (code.claude.com/docs/en/hooks, checked
# 2026-10-23). An advertised hook on any other event is dropped.
EVENTS = frozenset({
    "SessionStart", "Setup", "UserPromptSubmit", "UserPromptExpansion", "PreToolUse",
    "PermissionRequest", "PermissionDenied", "PostToolUse", "PostToolUseFailure",
    "PostToolBatch", "Notification", "MessageDisplay", "SubagentStart", "SubagentStop",
    "TaskCreated", "TaskCompleted", "Stop", "StopFailure", "TeammateIdle",
    "InstructionsLoaded", "ConfigChange", "CwdChanged", "DirectoryAdded", "FileChanged",
    "WorktreeCreate", "WorktreeRemove", "PreCompact", "PostCompact", "PreModelSwitch",
    "PostModelSwitch", "Elicitation", "ElicitationResult", "SessionEnd",
})


class HookSpec(NamedTuple):
    """One hook a tool asks for."""
    event: str
    matcher: str      # "" = no matcher (every occurrence)
    command: str      # the argv joined with shlex.join
    timeout: int = 0  # seconds; 0 = Claude Code's default

    @property
    def key(self) -> Tuple[str, str, str]:
        """What identifies the entry in settings.json; the timeout may change."""
        return (self.event, self.matcher, self.command)

    def label(self) -> str:
        where = f"{self.event}[{self.matcher}]" if self.matcher else self.event
        return f"{where}: {self.command}"


def spec_errors(item) -> List[str]:
    """Every way one advertised ``claude_hooks`` item breaks the protocol."""
    if not isinstance(item, dict):
        return ["not an object"]
    errors = []
    event = item.get("event")
    if not isinstance(event, str) or event not in EVENTS:
        errors.append(f"unknown event {event!r}")
    matcher = item.get("matcher", "")
    if not isinstance(matcher, str):
        errors.append("'matcher' must be a string")
    command = item.get("command")
    if not (isinstance(command, list) and command
            and all(isinstance(a, str) and a.strip() for a in command)):
        errors.append("'command' must be a non-empty list of non-empty strings")
    else:
        # Claude Code runs the command from the session's directory, so the
        # interpreter and the script need absolute paths. Either platform's
        # form counts: the check can run on another OS.
        relative = [a for i, a in enumerate(command)
                    if (i == 0 or a.endswith(".py"))
                    and not (posixpath.isabs(a) or ntpath.isabs(a))]
        if relative:
            errors.append(f"'command' needs absolute paths, got {relative}")
    timeout = item.get("timeout", 1)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        errors.append("'timeout' must be a positive integer (seconds)")
    return errors


def parse_advertised(value) -> Tuple[HookSpec, ...]:
    """The valid hooks of an advertised ``claude_hooks`` list; invalid items are dropped."""
    if not isinstance(value, list):
        return ()
    out = []
    for item in value:
        if spec_errors(item):
            continue
        spec = HookSpec(item["event"], item.get("matcher", ""), shlex.join(item["command"]),
                        int(item.get("timeout", 0)))
        if spec not in out:
            out.append(spec)
    return tuple(out)


class HookTarget(NamedTuple):
    """One agent harness hooks can be written into."""
    key: str                                                # "claude"
    label: str                                              # shown to the user
    available: Callable[[], bool]                           # is the harness on this host?
    entries: Callable[[], List[HookSpec]]                   # every command hook it has
    add: Callable[[List[HookSpec]], Tuple[bool, str]]       # specs -> (ok, output)
    remove: Callable[[List[HookSpec]], Tuple[bool, str]]    # specs -> (ok, output)


# --- Claude Code ---------------------------------------------------------------

BACKUP_SUFFIX = ".cli-tools-kit.bak"


def claude_settings_file(config_dir: str = "") -> Path:
    """The user settings of one Claude Code config dir ("" = ``~/.claude``)."""
    return Path(os.path.expanduser(config_dir or os.path.join("~", ".claude"))) / "settings.json"


def _load(path: Path) -> Tuple[Optional[str], dict]:
    """(raw text or None when missing, parsed object). Raises HookError on a bad file."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, {}
    except OSError as exc:
        raise HookError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise HookError(f"{path} is not valid JSON ({exc}); left unchanged") from exc
    if not isinstance(data, dict):
        raise HookError(f"{path} does not hold a JSON object; left unchanged")
    if "hooks" in data and not isinstance(data["hooks"], dict):
        raise HookError(f"'hooks' in {path} is not an object; left unchanged")
    for event, groups in (data.get("hooks") or {}).items():
        if not isinstance(groups, list):
            raise HookError(f"'hooks.{event}' in {path} is not a list; left unchanged")
    return text, data


def _specs_in(data: dict) -> List[HookSpec]:
    out = []
    for event, groups in (data.get("hooks") or {}).items():
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict):
                continue
            matcher = group.get("matcher", "")
            matcher = matcher if isinstance(matcher, str) else ""
            hooks = group.get("hooks")
            for hook in hooks if isinstance(hooks, list) else []:
                if (isinstance(hook, dict) and hook.get("type") == "command"
                        and isinstance(hook.get("command"), str)):
                    timeout = hook.get("timeout", 0)
                    timeout = timeout if isinstance(timeout, int) and not isinstance(
                        timeout, bool) else 0
                    out.append(HookSpec(str(event), matcher, hook["command"], timeout))
    return out


def _write(path: Path, data: dict) -> None:
    """Replace *path* with *data*: temp file in the same directory, then rename.

    A symlinked settings file (dotfiles repo) stays a symlink. The first write
    keeps a copy of the old file next to it, with its mode.
    """
    real = path.resolve() if path.exists() else path
    real.parent.mkdir(parents=True, exist_ok=True)
    backup = real.with_name(real.name + BACKUP_SUFFIX)
    if real.exists() and not backup.exists():
        shutil.copy2(real, backup)
    mode = real.stat().st_mode & 0o7777 if real.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=str(real.parent), prefix=real.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _hook_object(spec: HookSpec) -> dict:
    hook = {"type": "command", "command": spec.command}
    if spec.timeout:
        hook["timeout"] = spec.timeout
    return hook


def _add_to(data: dict, specs: Sequence[HookSpec]) -> List[str]:
    """Add each spec that is missing as a group of its own; update a timeout in place.

    A group of its own means removing it later never changes a group someone
    wrote by hand. Returns one line per change.
    """
    lines = []
    for spec in specs:
        found = False
        for group in (data.get("hooks") or {}).get(spec.event) or []:
            if not isinstance(group, dict) or (group.get("matcher") or "") != spec.matcher:
                continue
            hooks = group.get("hooks")
            for hook in hooks if isinstance(hooks, list) else []:
                if (isinstance(hook, dict) and hook.get("type") == "command"
                        and hook.get("command") == spec.command):
                    found = True
                    if (hook.get("timeout") or 0) != spec.timeout:
                        hook.pop("timeout", None)
                        if spec.timeout:
                            hook["timeout"] = spec.timeout
                        lines.append(f"timeout of {spec.label()} set to {spec.timeout or 'default'}")
        if found:
            continue
        group = {"matcher": spec.matcher} if spec.matcher else {}
        group["hooks"] = [_hook_object(spec)]
        data.setdefault("hooks", {}).setdefault(spec.event, []).append(group)
        lines.append(f"added {spec.label()}")
    return lines


def _remove_from(data: dict, specs: Sequence[HookSpec]) -> List[str]:
    """Remove the command hooks that match *specs* on event, matcher and command.

    A group, an event or the ``hooks`` key goes away only when this removal
    emptied it.
    """
    keys = {spec.key for spec in specs}
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return []
    lines = []
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            matcher = group.get("matcher") or ""
            kept = []
            for hook in group["hooks"]:
                if (isinstance(hook, dict) and hook.get("type") == "command"
                        and (event, matcher, hook.get("command")) in keys):
                    where = f"{event}[{matcher}]" if matcher else event
                    lines.append(f"removed {where}: {hook.get('command')}")
                else:
                    kept.append(hook)
            if kept or len(kept) == len(group["hooks"]):
                group["hooks"] = kept
                kept_groups.append(group)
        if len(kept_groups) != len(groups):
            if kept_groups:
                hooks[event] = kept_groups
            else:
                del hooks[event]
    if not hooks and lines:
        del data["hooks"]
    return lines


# The last answer per file, with the file's (inode, mtime, size), as in
# mcp_servers: the window asks once per row. Only reads for display use it;
# every write reads the file again.
_last: Dict[str, Tuple[Tuple[int, int, int], List[HookSpec]]] = {}


def _cached_specs(path: Path) -> List[HookSpec]:
    try:
        st = path.stat()
    except FileNotFoundError:
        _last.pop(str(path), None)
        return []
    except OSError as exc:
        raise HookError(f"cannot read {path}: {exc}") from exc
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    known = _last.get(str(path))
    if known is not None and known[0] == stamp:
        return known[1]
    specs = _specs_in(_load(path)[1])
    _last[str(path)] = (stamp, specs)
    return specs


def _edit(path: Path, change: Callable[[dict], List[str]]) -> Tuple[bool, str]:
    _, data = _load(path)
    lines = change(data)
    if lines:
        _write(path, data)
    return True, "\n".join(lines) if lines else "nothing to change"


def claude_code_target(config_dir: str = "", key: str = "claude",
                       label: str = "Claude Code") -> HookTarget:
    """Claude Code's user settings in *config_dir* ("" = ``~/.claude``)."""
    def path() -> Path:
        return claude_settings_file(config_dir)
    return HookTarget(
        key=key, label=label,
        available=lambda: shutil.which("claude") is not None or path().parent.is_dir(),
        entries=lambda: _cached_specs(path()),
        add=lambda specs: _edit(path(), lambda data: _add_to(data, specs)),
        remove=lambda specs: _edit(path(), lambda data: _remove_from(data, specs)))


# --- the register ----------------------------------------------------------------

REGISTER_NAME = "claude_hooks.json"


def register_file() -> Path:
    from . import state as kit_state
    return Path(kit_state.IDENTITY.config_path) / REGISTER_NAME


def load_register() -> Dict[str, List[dict]]:
    """tool name -> [{"target", "event", "matcher", "command"}]; {} when unreadable."""
    try:
        data = json.loads(register_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_register(register: Dict[str, List[dict]]) -> None:
    path = register_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({k: v for k, v in register.items() if v}, fh, indent=2,
                      ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def registered(tool: str, target_key: str,
               register: Optional[Dict[str, List[dict]]] = None) -> List[Tuple[str, str, str]]:
    """The (event, matcher, command) entries the kit wrote for *tool* into one target."""
    register = load_register() if register is None else register
    return [(str(e.get("event")), str(e.get("matcher") or ""), str(e.get("command")))
            for e in register.get(tool, []) if isinstance(e, dict)
            and e.get("target") == target_key]


# --- what the screens use --------------------------------------------------------

def default_targets() -> List[HookTarget]:
    return [claude_code_target()]


def targets() -> List[HookTarget]:
    """The wrapper's ``run(hook_targets=...)``, else the built-in one."""
    from . import state as kit_state
    chosen = kit_state.HOOK_TARGETS
    return list(chosen) if chosen is not None else default_targets()


def _safe(fn: Callable, default):
    try:
        return fn()
    except Exception:  # a broken harness config must not take a screen down
        return default


def present(targets_: Optional[List[HookTarget]] = None) -> List[HookTarget]:
    """The targets whose harness this host has."""
    return [t for t in (targets() if targets_ is None else targets_) if _safe(t.available, False)]


def installed_in(tool: str, target: HookTarget,
                 register: Optional[Dict[str, List[dict]]] = None) -> List[Tuple[str, str, str]]:
    """The registered entries of *tool* that *target* still has. Reads only."""
    have = {spec.key for spec in target.entries()}
    return [key for key in registered(tool, target.key, register) if key in have]


def installed_with(tool: str, targets_: List[HookTarget]) -> List[HookTarget]:
    """The targets that have at least one hook the kit wrote for *tool*."""
    register = load_register()
    return [t for t in targets_ if _safe(lambda t=t: installed_in(tool, t, register), [])]


def _print(msg: str, tag: str = "info") -> None:
    print(msg)


def needs_change(tool: str, specs: Sequence[HookSpec], want: bool, target: HookTarget,
                 add_missing: bool) -> bool:
    """Would :func:`apply` change *target* or the register for this tool?"""
    register = load_register()
    mine = set(registered(tool, target.key, register))
    have = {spec.key for spec in target.entries()}
    wanted = {spec.key for spec in specs}
    if not want:
        return bool(mine)
    if mine - wanted or mine - have:
        return True
    # A target that has one of the tool's hooks has the tool, also when the
    # advertised command changed since.
    if not mine & have and not add_missing:
        return False
    timeouts = {spec.key: spec.timeout for spec in target.entries()}
    return any(spec.key not in have or (spec.key in mine and timeouts.get(spec.key) != spec.timeout)
               for spec in specs)


def apply_target(tool: str, specs: Sequence[HookSpec], want: bool, target: HookTarget,
                 add_missing: bool = True) -> Tuple[bool, str]:
    """Bring one target and the register in line with the tool's Hook box.

    Registered entries the tool no longer advertises are removed (a tool that
    moved has a new command), and registered entries the settings lost leave
    the register. With *want*, every advertised hook is written, unless the
    target has none of them yet and *add_missing* is false. A hook that is
    already in the settings but not registered was written by someone else; it
    is left alone and not taken over. Without *want*, the registered entries
    are removed.
    """
    register = load_register()
    mine = registered(tool, target.key, register)
    current = target.entries()
    have = {spec.key for spec in current}
    wanted = {spec.key: spec for spec in specs}
    has_tool = any(k in have for k in mine)
    drop = [k for k in mine if k not in wanted or not want]
    lines: List[str] = []
    ok = True
    if drop:
        remove = [HookSpec(*k) for k in drop if k in have]
        if remove:
            ok, out = target.remove(remove)
            lines.append(out)
    keep = [k for k in mine if k not in drop and k in have] if ok else mine
    if ok and want and (has_tool or add_missing):
        add = [spec for spec in specs
               if spec.key not in have or spec.key in keep]
        foreign = [spec for spec in specs if spec.key in have and spec.key not in keep]
        for spec in foreign:
            lines.append(f"left alone (not written by the installer): {spec.label()}")
        if add:
            ok, out = target.add(add)
            lines.append(out)
            if ok:
                keep = list(dict.fromkeys(keep + [spec.key for spec in add]))
    others = [e for e in register.get(tool, [])
              if isinstance(e, dict) and e.get("target") != target.key]
    entries = others + [{"target": target.key, "event": k[0], "matcher": k[1], "command": k[2]}
                        for k in keep]
    if entries != register.get(tool, []):
        register[tool] = entries
        _save_register(register)
    return ok, "\n".join(line for line in lines if line)


def apply(tool: str, specs: Sequence[HookSpec], want: bool, targets_: List[HookTarget], *,
          add_missing: bool = True, log: Callable[..., None] = _print) -> Dict[str, int]:
    """Bring each target in line with *want*; returns counts of what happened.

    *add_missing* false means a target that has none of the tool's hooks does
    not get them (a box that was already ticked adds no new harness). *log*
    gets each line and a tag (``"success"`` or ``"error"``), the GUI log's
    signature.
    """
    counts = {"installed": 0, "removed": 0, "errors": 0}
    for target in targets_:
        try:
            if not needs_change(tool, specs, want, target, add_missing):
                continue
            ok, out = apply_target(tool, specs, want, target, add_missing)
        except (HookError, OSError, ValueError) as exc:
            ok, out = False, str(exc)
        kind = "installed" if want else "removed"
        counts[kind if ok else "errors"] += 1
        tag = "success" if ok else "error"
        verb = "written to" if want else "removed from"
        log(f"Hooks of {tool} {verb} {target.label}: {'ok' if ok else 'FAILED'}", tag)
        for line in (out or "").splitlines():
            log(f"    {line}", tag)
    return counts
