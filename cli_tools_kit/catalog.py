"""Search over the tools an installer offers: ``--search`` and the MCP server.

Reads only. Discovery runs without the pre-discovery hook, so nothing is cloned
or fetched, and a listed repo the user has not installed from stays a row made
from its listing.
"""

from __future__ import annotations

import math
import os
import re
import shlex
import subprocess
import sys
import unicodedata
from typing import Dict, List, Optional

from . import discovery, host, install, plugins, state
from .sources import clean_text

DOES_MAX = 300        # characters of a description in a hit
LINE_MAX = 110        # characters of a description in the whole list
SKILL_TEXT_MAX = 2000  # characters of a SKILL.md description that are searched
LIST_MAX = 300        # rows in the whole list
LIMIT_MAX = 50
QUERY_MAX = 500       # characters of a query that are read
COMMAND_MAX = 2000    # a longer run or install command is not shown
_PACKAGE = os.path.dirname(os.path.abspath(__file__))
NOT_CHECKED = "listed on GitHub, not checked"

# Words that say nothing about a tool; without them "a tool for the X" ranks by X.
_STOP = frozenset(
    "a an and are can do for from how i in into is it me my of on or that the this to "
    "tool use what which with you "
    "auf aus das dem den der die ein eine einen für ich im ist mein mir mit oder und "
    "von was welche welches wie zu zum zur".split())
# (field, weight): the words of a name count more than those of a description.
_WEIGHTS = (("name", 4.0), ("does", 2.0), ("skill", 1.0))


def _words(text: str) -> List[str]:
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.findall(r"[^\W_]+", text)


_STOP_WORDS = frozenset(w for s in _STOP for w in _words(s))


def _query_words(query: str) -> List[str]:
    return [w for w in dict.fromkeys(_words(query[:QUERY_MAX])) if w not in _STOP_WORDS]


def _match(word: str, words: frozenset) -> float:
    """1.0 for the word itself, 0.5 for a shared beginning, 0.35 inside a compound."""
    if word in words:
        return 1.0
    if len(word) < 4:
        return 0.0
    if any(w.startswith(word) or (len(w) >= 3 and word.startswith(w)) for w in words):
        return 0.5
    if len(word) >= 5 and any(word in w for w in words):
        return 0.35
    return 0.0


def _rank(query: str, texts: List[Dict[str, str]]) -> List[int]:
    """Indexes of the *texts* that match *query*, best first; ties keep their order."""
    fields = [{f: frozenset(_words(t[f])) - _STOP_WORDS for f, _ in _WEIGHTS} for t in texts]
    scores = [0.0] * len(texts)
    for word in _query_words(query):
        hits = [max(w * _match(word, f[name]) for name, w in _WEIGHTS) for f in fields]
        found = sum(1 for h in hits if h)
        rarity = math.log(1 + len(texts) / found) if found else 0.0
        scores = [s + h * rarity for s, h in zip(scores, hits)]
    return sorted((i for i, s in enumerate(scores) if s), key=lambda i: (-scores[i], i))


def _skill_description(tool: discovery.ToolEntry) -> str:
    """The ``description:`` of the tool's SKILL.md: its own copy, else the installed one."""
    if not tool.skill_name or tool.source_repo:
        return ""
    for path in (os.path.join(os.path.dirname(tool.script_path), "SKILL.md"),
                 install._skill_md_path(tool.skill_name)):
        text = install.skill_md_field(path, "description")
        if text:
            return clean_text(text, SKILL_TEXT_MAX)
    return ""


def _quote(arg: str) -> str:
    """One argument in double quotes, which cmd.exe and Git Bash both keep as it is.

    Unquoted, Git Bash eats the backslashes of a path and cmd.exe splits at "&".
    """
    quoted = subprocess.list2cmdline([arg])
    if quoted.startswith('"'):
        return quoted
    if '"' in arg:   # list2cmdline has escaped it; only the outer quotes are missing
        return f'"{quoted}"'
    tail = len(arg) - len(arg.rstrip("\\"))   # would escape the closing quote
    return host._quote_cmd(arg + "\\" * tail)


def _shown(command: str) -> Optional[str]:
    """*command*, or None when it is too long or holds a control character."""
    if len(command) > COMMAND_MAX or any(unicodedata.category(c)[0] == "C" for c in command):
        return None
    return command


def _command(argv: List[str]) -> Optional[str]:
    argv = [str(a) for a in argv]
    return _shown(" ".join(map(_quote, argv)) if host.IS_WINDOWS else shlex.join(argv))


def _run_command(tool: discovery.ToolEntry) -> Optional[str]:
    if tool.source_repo or tool.claude_plugin:
        return None
    if "Icon" not in tool.tags:
        command = install._load_aliases().get(tool.alias, "")
        if tool.script_path in install.command_words(command):
            return _shown(command)
    args = tool.args if isinstance(tool.args, list) else []   # as advertised, unchecked
    return _command([sys.executable, tool.script_path, *args])


def _installer_argv() -> Optional[List[str]]:
    """What starts this installer again, or None when no command line does.

    A module of this package cannot be run by its path. ``__main__.py`` there
    means ``python3 -m cli_tools_kit install FILE``.
    """
    entry = os.path.abspath(state.ENTRY_SCRIPT)
    if os.path.dirname(entry) != _PACKAGE:
        return [sys.executable, state.ENTRY_SCRIPT]
    config = getattr(state.REPOS, "config", None)
    if os.path.basename(entry) != "__main__.py" or config is None:
        return None
    return [sys.executable, "-m", "cli_tools_kit", "install", str(config)]


def _install_command(tool: discovery.ToolEntry,
                     tools: Optional[List[discovery.ToolEntry]] = None) -> Optional[str]:
    argv = _installer_argv()
    if argv is None:
        return None
    from . import tui_installer
    if tool.source_repo and (tool.source_repo.strip().lower() == "all" or any(
            not other.source_repo and tui_installer._matches(other, tool.source_repo)
            for other in tools or ())):
        return None   # --apply would install "all" or another row, not this repo
    if state.REPOS is not None:   # sources.run_installer: the clone root is an argument
        argv += ["--root", str(state.REPOS.root)]
    stem = os.path.splitext(tool.desktop_file)[0]
    name = tool.source_repo or (tool.alias if "Icon" not in tool.tags else "") or stem
    return _command([*argv, "--apply", name])


class _Host:
    """The harnesses of this host, asked once per search."""

    def __init__(self) -> None:
        from . import claude_hooks, mcp_servers, tui_installer
        self.skills = tui_installer.present(tui_installer.skill_targets())
        self.mcp = mcp_servers.present()
        self.hooks = claude_hooks.present()

    def installed(self, tool: discovery.ToolEntry) -> dict:
        """Where the tool is installed. ``command`` is None when only the network could tell."""
        from . import claude_hooks, mcp_servers
        out: dict = {"command": plugins.cached_enabled(tool.claude_plugin, tool.claude_config_dir)
                     if tool.claude_plugin else install.is_installed(tool)}
        if tool.skill_name:
            out["skill"] = [t.key for t in self.skills
                            if mcp_servers._safe(lambda t=t: t.installed(tool), False)]
        if tool.mcp_name:
            out["mcp"] = [t.key for t in mcp_servers.registered_with(
                tool.mcp_name, self.mcp, tool.mcp_command)]
        if tool.claude_hooks:
            out["hooks"] = [t.key for t in claude_hooks.installed_with(tool.name, self.hooks)]
        return out


def _is_there(where: dict) -> Optional[bool]:
    """Installed in any form? None when only the network could tell."""
    return True if any(where.values()) else None if where["command"] is None else False


def _wanted(where: dict, installed: str) -> bool:
    return installed == "any" or _is_there(where) in (None, installed == "yes")


def _line(tool: discovery.ToolEntry, where: dict) -> str:
    mark = {True: "x", False: " ", None: "?"}[_is_there(where)]
    name = tool.source_repo or tool.alias or tool.name
    note = f" ({NOT_CHECKED})" if tool.source_repo else ""
    return f"[{mark}] {clean_text(name, 60)}{note}: {clean_text(tool.description, LINE_MAX)}"


def _hit(tool: discovery.ToolEntry, where: dict,
         tools: Optional[List[discovery.ToolEntry]] = None) -> dict:
    hit = {"name": clean_text(tool.name, 80), "alias": clean_text(tool.alias, 60),
           "does": clean_text(tool.description, DOES_MAX), "installed": where,
           "run": _run_command(tool), "install": _install_command(tool, tools)}
    if tool.source_repo:
        hit["note"] = NOT_CHECKED
    return hit


def search(query: str = "", installed: str = "any", limit: int = 8) -> dict:
    """The tools that match *query*, best first: ``{"total", "matched", "hits"}``.

    An empty query, or one that matches nothing, gives every tool as one line
    of text under ``"all"`` instead of ``"hits"``.
    """
    if state.REPOS is not None:
        state.REPOS.reload()   # a server outlives an install in another process
    harnesses = _Host()
    tools = discovery.discover_tools(run_pre=False)
    rows = [(tool, harnesses.installed(tool)) for tool in tools]
    rows = [(tool, where) for tool, where in rows if _wanted(where, installed)]
    found = _rank(query, [
        {"name": f"{t.name} {t.alias} {t.skill_name}",
         "does": f"{t.description} {t.capability} {t.domain}",
         "skill": _skill_description(t)} for t, _ in rows]) if query.strip() else []
    result: dict = {"total": len(rows), "matched": len(found)}
    if found:
        result["hits"] = [_hit(*rows[i], tools) for i in found[:min(max(limit, 1), LIMIT_MAX)]]
        return result
    result["all"] = [_line(*row) for row in rows[:LIST_MAX]]
    return result


def as_text(result: dict, query: str = "") -> str:
    """What ``--search`` prints."""
    if "all" in result:
        head = f"{result['total']} tools ([x] installed, [?] unknown)"
        if query.strip():
            head = f"No tool matches. All {head}"
        if len(result["all"]) < result["total"]:
            head += f", the first {len(result['all'])}"
        return "\n".join([head, *result["all"]])
    blocks = [f"{len(result['hits'])} of {result['matched']} matching tools"]
    for hit in result["hits"]:
        where = ", ".join(f"{key}: {_said(value)}" for key, value in hit["installed"].items())
        blocks.append("\n".join(filter(None, [
            f"{hit['name']} ({hit['alias']})" if hit["alias"] else hit["name"],
            f"  {hit['does']}", f"  {hit['note']}" if "note" in hit else "",
            f"  installed  {where}", f"  run        {hit['run']}" if hit["run"] else "",
            f"  install    {hit['install']}" if hit["install"] else ""])))
    return "\n\n".join(blocks)


def _said(value) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return "+".join(value) or "no"
