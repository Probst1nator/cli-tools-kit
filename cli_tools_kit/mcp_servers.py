"""MCP servers that tools bring along (the installer's MCP column).

A tool that advertises ``mcp_name`` and ``mcp_command`` comes with a stdio MCP
server, the way a tool with ``skill_name`` comes with a skill. The installer
shows an MCP checkbox on the tool's row and registers that command under that
name with the agent harnesses on the host. The tool itself needs no MCP code.

Each harness is an :class:`McpTarget`. Two are built in:

- **Claude Code**, user scope: the ``mcpServers`` of ``~/.claude.json``.
  Changes go through ``claude mcp add-json`` and ``claude mcp remove`` with
  ``-s user``, from an empty working directory and without an inherited
  ``CLAUDE_CONFIG_DIR``. ``claude mcp list`` and ``claude mcp get`` start every
  registered server to check its health, so they are never used.
- **opencode**: the ``mcp`` object of its global config,
  ``$XDG_CONFIG_HOME/opencode/opencode.json`` (or ``.jsonc``). Adding goes
  through ``opencode mcp add``, which keeps the file's comments. opencode has no
  remove command, so removing deletes the entry in the file (:mod:`.jsonc`).

Reading either config takes only each server's name and command; account data
and the servers' environment stay untouched. A wrapper adds harnesses with
``run(mcp_targets=[...])``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

from . import jsonc


class McpError(Exception):
    pass


class McpTarget(NamedTuple):
    """One agent harness an MCP server can be registered with."""
    key: str                                                # "claude", "opencode"
    label: str                                              # shown to the user
    available: Callable[[], bool]                           # is the harness on this host?
    registered: Callable[[], Dict[str, List[str]]]          # name -> argv of its servers
    install: Callable[[str, List[str]], Tuple[bool, str]]   # (name, argv) -> (ok, output)
    uninstall: Callable[[str], Tuple[bool, str]]            # name -> (ok, output)


def _message(result: subprocess.CompletedProcess) -> str:
    return (result.stdout + result.stderr).strip() or f"exit code {result.returncode}"


def _run(argv: List[str], env: Optional[Dict[str, str]] = None,
         timeout: int = 60) -> subprocess.CompletedProcess:
    # An empty working directory: both harnesses read project config from it.
    with tempfile.TemporaryDirectory(prefix="cli-tools-kit-") as cwd:
        return subprocess.run(argv, cwd=cwd, env=env, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=timeout)


# The last readable answer per file, with the file's (inode, mtime, size) at
# that read. The window asks once per row, and .claude.json can be megabytes,
# so an unchanged file is not parsed again. Claude Code also rewrites the file
# often, and a read in the middle of that must not look like "nothing
# registered": it gets the last answer, or McpError when there is none.
_last: Dict[str, Tuple[Tuple[int, int, int], Dict[str, List[str]]]] = {}


def _read(path: Path, parse: Callable[[str], Dict[str, List[str]]]) -> Dict[str, List[str]]:
    for attempt in range(2):
        try:
            st = path.stat()
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
            known = _last.get(str(path))
            if known is not None and known[0] == stamp:
                return known[1]
            servers = parse(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            _last.pop(str(path), None)
            return {}
        except (OSError, ValueError) as exc:
            if attempt == 0:
                time.sleep(0.05)
                continue
            if str(path) in _last:
                return _last[str(path)][1]
            raise McpError(f"cannot read {path}: {exc}") from exc
        _last[str(path)] = (stamp, servers)
        return servers
    raise AssertionError("unreachable")  # pragma: no cover


# --- Claude Code ---------------------------------------------------------------

def claude_config_file() -> Path:
    """Where Claude Code keeps the user-scope MCP servers (outside ~/.claude)."""
    return Path.home() / ".claude.json"


def _claude_parse(text: str) -> Dict[str, List[str]]:
    data = json.loads(text)
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    out: Dict[str, List[str]] = {}
    for name, entry in (servers.items() if isinstance(servers, dict) else []):
        entry = entry if isinstance(entry, dict) else {}
        command, args = entry.get("command"), entry.get("args") or []
        out[str(name)] = ([str(command)] + [str(a) for a in args]
                          if isinstance(command, str) and isinstance(args, list) else [])
    return out


def _claude_registered() -> Dict[str, List[str]]:
    return _read(claude_config_file(), _claude_parse)


def _claude(args: List[str]) -> subprocess.CompletedProcess:
    exe = shutil.which("claude")
    if not exe:
        raise McpError("the `claude` command is not on the PATH; install Claude Code first")
    env = os.environ.copy()
    env.pop("CLAUDE_CONFIG_DIR", None)
    return _run([exe, "mcp", *args], env)


def _claude_install(name: str, argv: List[str]) -> Tuple[bool, str]:
    current = _claude_registered().get(name)
    if current == argv:
        return True, f"{name} is registered"
    if current is not None:
        result = _claude(["remove", "-s", "user", name])
        if result.returncode != 0:
            return False, f"could not replace {name}: {_message(result)}"
    spec = json.dumps({"type": "stdio", "command": argv[0], "args": argv[1:]})
    result = _claude(["add-json", "-s", "user", name, spec])
    return result.returncode == 0 and _claude_registered().get(name) == argv, _message(result)


def _claude_uninstall(name: str) -> Tuple[bool, str]:
    if name not in _claude_registered():
        return True, f"{name} is not registered"
    result = _claude(["remove", "-s", "user", name])
    return result.returncode == 0, _message(result)


def claude_code_target() -> McpTarget:
    return McpTarget(
        key="claude", label="Claude Code",
        available=lambda: shutil.which("claude") is not None,
        registered=_claude_registered, install=_claude_install, uninstall=_claude_uninstall)


# --- opencode ------------------------------------------------------------------

def opencode_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "opencode"


def opencode_config_file() -> Path:
    """The file ``opencode mcp add`` writes: ``opencode.json``, else ``.jsonc``."""
    folder = opencode_config_dir()
    for name in ("opencode.json", "opencode.jsonc"):
        if (folder / name).exists():
            return folder / name
    return folder / "opencode.json"


def _opencode_exe() -> Optional[str]:
    found = shutil.which("opencode")
    if found:
        return found
    # The opencode installer puts it here and adds it to PATH only in shell rc files.
    fallback = Path.home() / ".opencode" / "bin" / "opencode"
    return str(fallback) if fallback.is_file() else None


def opencode_available() -> bool:
    """opencode is installed, or has a config directory (its skill and MCP targets)."""
    return _opencode_exe() is not None or opencode_config_dir().is_dir()


def _opencode_parse(text: str) -> Dict[str, List[str]]:
    data = jsonc.loads(text)
    servers = data.get("mcp") if isinstance(data, dict) else None
    out: Dict[str, List[str]] = {}
    for name, entry in (servers.items() if isinstance(servers, dict) else []):
        command = entry.get("command") if isinstance(entry, dict) else None
        local = isinstance(entry, dict) and entry.get("type") == "local"
        out[str(name)] = ([str(a) for a in command]
                          if local and isinstance(command, list) else [])
    return out


def _opencode_registered() -> Dict[str, List[str]]:
    return _read(opencode_config_file(), _opencode_parse)


def _opencode_install(name: str, argv: List[str]) -> Tuple[bool, str]:
    if _opencode_registered().get(name) == argv:
        return True, f"{name} is registered"
    exe = _opencode_exe()
    if not exe:
        raise McpError("the `opencode` command is not on the PATH; install opencode first")
    # `mcp add` replaces an entry of the same name. --pure skips plugins.
    result = _run([exe, "mcp", "add", "--pure", name, "--", *argv])
    return result.returncode == 0 and _opencode_registered().get(name) == argv, _message(result)


def _opencode_uninstall(name: str) -> Tuple[bool, str]:
    path = opencode_config_file()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True, f"{name} is not registered"
    new = jsonc.remove_member(text, ["mcp", name])
    if new is None:
        return True, f"{name} is not registered"
    # Replace the file the path points at, so a symlinked config (dotfiles
    # repo) stays a symlink.
    real = path.resolve()
    tmp = real.with_name(real.name + ".cli-tools-kit.tmp")
    try:
        tmp.write_text(new, encoding="utf-8")
        os.chmod(tmp, real.stat().st_mode & 0o7777)
        os.replace(tmp, real)
    finally:
        if tmp.exists():
            tmp.unlink()
    return True, f"removed {name} from {path}"


def opencode_target() -> McpTarget:
    return McpTarget(
        key="opencode", label="opencode",
        available=opencode_available,
        registered=_opencode_registered, install=_opencode_install,
        uninstall=_opencode_uninstall)


# --- what the screens use --------------------------------------------------------

def default_targets() -> List[McpTarget]:
    return [claude_code_target(), opencode_target()]


def targets() -> List[McpTarget]:
    """The wrapper's ``run(mcp_targets=...)``, else the built-in ones."""
    from . import state as kit_state
    chosen = kit_state.MCP_TARGETS
    return list(chosen) if chosen is not None else default_targets()


def present(targets_: Optional[List[McpTarget]] = None) -> List[McpTarget]:
    """The targets whose harness this host has."""
    return [t for t in (targets() if targets_ is None else targets_) if _safe(t.available, False)]


def _safe(fn: Callable, default):
    try:
        return fn()
    except Exception:  # a broken harness config must not take a screen down
        return default


# --- what this kit registered ---------------------------------------------------------
#
# A server is keyed by name in each harness, and the user can have one of that
# name from elsewhere. The kit writes down what it registered (per harness and
# name: the argv) and replaces or removes a server only when the command in the
# harness is that one (the argv is not compared). Anything else under the name
# is the user's and is left alone.

RECORD_NAME = "mcp-registered.json"


def _record_file() -> Path:
    from . import state as kit_state
    return Path(kit_state.IDENTITY.config_path) / RECORD_NAME


def _records() -> Dict[str, List[str]]:
    try:
        data = json.loads(_record_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: [str(a) for a in v] for k, v in data.items() if isinstance(v, list)}


def _write_records(records: Dict[str, List[str]]) -> None:
    path = _record_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(records, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass   # without a record the server counts as foreign and is left alone


def record(target_key: str, name: str, argv: Sequence[str]) -> None:
    """Remember that this kit registered *name* with *argv* on *target_key*."""
    records = _records()
    records[f"{target_key}/{name}"] = [str(a) for a in argv]
    _write_records(records)


def forget(target_key: str, name: str) -> None:
    records = _records()
    if records.pop(f"{target_key}/{name}", None) is not None:
        _write_records(records)


def is_ours(target_key: str, name: str, have: Optional[List[str]],
            argv: Sequence[str]) -> bool:
    """May the kit replace or remove *have*, the command a harness runs as *name*?

    Yes only when it is the command this kit registered there (its record). A
    server with the same command that the kit did not write is not adopted: the
    command is not proof of who registered it. An empty *have* (a server the kit
    could not read) never is. *argv* is kept for callers; it is not compared.
    """
    if not have:
        return False
    return have == _records().get(f"{target_key}/{name}")


def registered_with(name: str, targets_: List[McpTarget],
                    argv: Optional[Sequence[str]] = None) -> List[McpTarget]:
    """The targets that have a server of that name.

    With *argv*, only those whose server the kit may manage (:func:`is_ours`):
    a server of the same name that the user registered does not tick the box.
    """
    out = []
    for t in targets_:
        have = _safe(t.registered, {}).get(name)
        if have is not None and (argv is None or is_ours(t.key, name, have, argv)):
            out.append(t)
    return out


def box_state(name: str, targets_: List[McpTarget], argv: Sequence[str],
              ticked: bool) -> bool:
    """What an MCP box counts as after an Apply, so the next Apply sees no change.

    True when the kit's own server is registered. Also true for a ticked box whose
    server of that name the kit did not register: Apply has said "left as it is"
    for it once, and says it again only when the box changes.
    """
    if registered_with(name, targets_, argv):
        return True
    return ticked and bool(registered_with(name, targets_))


def install_on(target: McpTarget, name: str, argv: Sequence[str]) -> Tuple[bool, str]:
    """``target.install`` plus the record of what was registered."""
    ok, out = target.install(name, list(argv))
    if ok:
        record(target.key, name, argv)
    return ok, out


def uninstall_on(target: McpTarget, name: str) -> Tuple[bool, str]:
    ok, out = target.uninstall(name)
    if ok:
        forget(target.key, name)
    return ok, out


def _print(msg: str, tag: str = "info") -> None:
    print(msg)


def action(have: Optional[List[str]], argv: List[str], want: bool,
           add_missing: bool, ours: bool = True) -> Optional[str]:
    """What one target needs: ``"install"``, ``"remove"``, ``"foreign"`` or None.

    *have* is the command the target runs under the name, None when it has
    none. With *want*, a target without the server gets it only when
    *add_missing*; one that runs another command under that name is updated
    when *ours*. Without *want*, a target that has the name loses it when *ours*.
    ``"foreign"`` is a server of that name the kit did not register: it is left
    as it is, and the caller says so.
    """
    if want:
        if (have == argv and (ours or not add_missing)) or (have is None and not add_missing):
            return None
        if have is None or ours:
            return "install"
        # A box that was ticked already says nothing about a server it never owned.
        return "foreign" if add_missing else None
    if have is None:
        return None
    return "remove" if ours else "foreign"


def foreign_message(name: str, target: McpTarget, have: Optional[List[str]],
                    argv: Sequence[str]) -> str:
    """Why a server of that name on *target* is left as it is."""
    why = ("runs another command than the tool advertises, and this "
           "installer did not register it" if have != list(argv) else
           "has the tool's command, but this installer did not register it")
    return f"MCP server {name} on {target.label} {why}; left as it is"


def apply(name: str, argv: Sequence[str], want: bool, targets_: List[McpTarget], *,
          add_missing: bool = True, log: Callable[..., None] = _print) -> Dict[str, int]:
    """Bring each target in line with *want* (see :func:`action`); returns
    counts of what happened. *log* gets each line and a tag (``"success"`` or
    ``"error"``), the GUI log's signature.
    """
    argv = [str(a) for a in argv]
    counts = {"installed": 0, "removed": 0, "errors": 0}
    for target in targets_:
        try:
            have = target.registered().get(name)
            ours = have is None or is_ours(target.key, name, have, argv)
            todo = action(have, argv, want, add_missing, ours)
            if todo is None:
                continue
            if todo == "foreign":
                log(foreign_message(name, target, have, argv), "error")
                continue
            if todo == "install":
                ok, out = install_on(target, name, argv)
                kind = "installed"
            else:
                ok, out = uninstall_on(target, name)
                kind = "removed"
        except (McpError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            ok, out, kind = False, str(exc), "errors"
        counts[kind if ok else "errors"] += 1
        tag = "success" if ok else "error"
        verb = "registered with" if want else "removed from"
        log(f"MCP server {name} {verb} {target.label}: {'ok' if ok else 'FAILED'}", tag)
        for line in (out or "").splitlines():
            log(f"    {line}", tag)
    return counts
