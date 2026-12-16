"""Is there anything newer than what this installer runs, and bring it up to date.

Three things can fall behind: the installer's own checkout, the tool repos the
installer cloned (``state.UPGRADE_REPOS``), and cli-tools-kit in the Python the
installer runs on. :func:`check` lists them, :func:`upgrade` pulls and
reinstalls. Neither touches tkinter, so the window, the text screen and
``--upgrade`` share them.

Each item carries the titles of the commits it brings: ``git log`` over what
was fetched for a repo, GitHub's comparison of the two release tags for the kit.

The network is used at most once a day: one ``git fetch`` per repo, one
``pip install --dry-run`` and, when the kit is behind, one GitHub request for
its commit titles. What was fetched is compared with the checkout on
every call, so a repo pulled by hand stops showing at once. The login check
(``--check``) never calls this module.

A checkout pinned by ``path`` in ``installer.toml`` is a development tree and
is never pulled. cli-tools-kit is left alone when it runs from a development
checkout or outside a virtual environment, where pip would replace the editable
install or write into the system Python.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

from . import discovery, install, state
from .sources import GIT_SAFE, GITHUB_API, config_refusal, git_bound, git_env

KIT = "cli-tools-kit"
# Where the kit's release tags (v1.7.1, ...) live. Hard-coded like the API host,
# so no file on the host can point the request somewhere else.
KIT_REPO = "Probst1nator/cli-tools-kit"
CHECK_INTERVAL = 24 * 3600   # seconds between two network checks
CACHE_NAME = "upgrade-check.json"
TITLE_MAX = 100              # characters of one commit title that are shown


class Item(NamedTuple):
    """One thing that can be upgraded."""

    kind: str     # "installer", "source" or "kit"
    name: str
    path: str     # the repo; for "kit", the interpreter
    detail: str   # "3 commits", "1.0.0 → 1.1.0"
    changes: Tuple[str, ...] = ()   # titles of the commits it brings, newest first

    def label(self) -> str:
        return f"{self.name} ({self.detail})"

    def change_lines(self, limit: int = 10) -> List[str]:
        """The commit titles as display lines, at most ``limit`` and one for the rest."""
        lines = [f"- {title}" for title in self.changes[:limit]]
        if len(self.changes) > limit:
            lines.append(f"  …and {len(self.changes) - limit} more")
        return lines


def _title(text: str) -> str:
    """One commit title as display text. Titles come from repos and from GitHub,
    so control and format characters (ANSI escapes, bidi overrides) are dropped."""
    text = " ".join("".join(" " if unicodedata.category(ch)[0] == "C" else ch
                            for ch in text).split())
    return text if len(text) <= TITLE_MAX else text[:TITLE_MAX - 1] + "…"


# --- git ---------------------------------------------------------------------------

def _git(path, *args, timeout: int = 60, bound: bool = True) -> Tuple[bool, str]:
    # No credential prompt: a private repo without stored credentials must fail,
    # not wait on a terminal or open a password dialog at every start. An empty
    # GIT_ASKPASS also stops git from falling back to SSH_ASKPASS (ksshaskpass).
    env = git_env()
    try:
        result = subprocess.run(["git", *GIT_SAFE, *(git_bound(path) if bound else ("-C", str(path))), *args],
                                capture_output=True, encoding="utf-8", errors="replace",
                                timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return result.returncode == 0, (result.stdout + result.stderr).strip()


def _reason(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return next((line for line in lines if line.startswith(("fatal:", "error:"))),
                lines[-1] if lines else "git failed")


def repo_root(path) -> Optional[Path]:
    """The top of the git checkout ``path`` is in, or None."""
    # Finds the repository itself (the installer may sit in a subdirectory of it).
    ok, out = _git(path, "rev-parse", "--show-toplevel", bound=False)
    return Path(out).resolve() if ok and out else None


def behind(path) -> Optional[int]:
    """How many fetched commits ``path`` does not have yet; None without an upstream."""
    ok, out = _git(path, "rev-list", "--count", "HEAD..@{u}")
    return int(out) if ok and out.isdigit() else None


# Checkouts whose .git/config was refused, path -> why. Filled by :func:`check` and
# :func:`upgrade`; a refused checkout is neither fetched nor pulled.
REFUSED: Dict[str, str] = {}


def fetch(path) -> bool:
    """``git fetch`` in ``path``, unless its own .git/config could run a command."""
    why = config_refusal(path)
    if why:
        REFUSED[str(path)] = why
        return False
    REFUSED.pop(str(path), None)
    return _git(path, "fetch", "--quiet", timeout=120)[0]


def repo_changes(path) -> Tuple[str, ...]:
    """Titles of the fetched commits ``path`` does not have yet, newest first."""
    ok, out = _git(path, "log", "--no-merges", "--format=%s", "HEAD..@{u}")
    return tuple(_title(line) for line in out.splitlines() if line.strip()) if ok else ()


def _repos() -> List[Tuple[str, str, Path]]:
    """(kind, name, path) of every checkout the upgrade may pull."""
    found: List[Tuple[str, str, Path]] = []
    seen = set()
    entry_dir = os.path.dirname(os.path.abspath(state.ENTRY_SCRIPT))
    own = repo_root(entry_dir) if os.path.isdir(entry_dir) else None
    if own is not None and own != _kit_checkout():
        found.append(("installer", own.name, own))
        seen.add(own)
    for name, path in state.UPGRADE_REPOS:
        path = Path(path).resolve()
        if path not in seen and (path / ".git").exists():
            found.append(("source", name, path))
            seen.add(path)
    return found


# --- cli-tools-kit -------------------------------------------------------------------

def kit_version() -> str:
    import cli_tools_kit  # noqa: PLC0415 — the package imports this module's siblings
    return cli_tools_kit.__version__


def _kit_checkout() -> Optional[Path]:
    """The kit's own development checkout, when it runs from one."""
    import cli_tools_kit  # noqa: PLC0415
    top = Path(cli_tools_kit.__file__).resolve().parent.parent
    return top if (top / "pyproject.toml").is_file() else None


def kit_blocker() -> Optional[str]:
    """Why pip must not upgrade the kit here, or None when it may."""
    if _kit_checkout() is not None:
        return "cli-tools-kit runs from a development checkout"
    if sys.prefix == sys.base_prefix:
        return "the installer does not run in a virtual environment"
    return None


def kit_requirement() -> List[str]:
    """pip arguments that ask for the kit the way this installer pins it.

    The installer's ``requirements.txt`` when it names the kit, so pip stays
    inside the wrapper's range; otherwise any version below the next major.
    """
    requirements = Path(os.path.abspath(state.ENTRY_SCRIPT)).parent / "requirements.txt"
    try:
        text = requirements.read_text(encoding="utf-8").lower().replace("_", "-")
    except OSError:
        text = ""
    if KIT in text:
        return ["-r", str(requirements)]
    major = _version_key(kit_version())[0]
    return [f"{KIT}<{major + 1}"]


def latest_kit() -> Optional[str]:
    """The kit version pip would install within the pin; None when pip could not say."""
    cmd = [sys.executable, "-m", "pip", "install", "--dry-run", "--upgrade", "--quiet",
           "--disable-pip-version-check", "--report", "-", *kit_requirement()]
    try:
        result = subprocess.run(cmd, capture_output=True, encoding="utf-8",
                                errors="replace", timeout=180)
        report = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if not isinstance(report, dict):
        return None
    for entry in report.get("install", []):
        meta = entry.get("metadata", {}) if isinstance(entry, dict) else {}
        if re.sub(r"[-_.]+", "-", str(meta.get("name", ""))).lower() == KIT:
            return meta.get("version")
    return kit_version()   # pip would install nothing: this is the newest in range


def kit_changes(current: str, latest: str) -> Optional[Tuple[str, ...]]:
    """Titles of the kit's commits from release ``current`` to ``latest``, newest first.

    GitHub compares the two release tags. None when it could not say: offline,
    rate-limited, or a version without a tag.
    """
    if not all(re.fullmatch(r"[0-9A-Za-z.+-]+", v) for v in (current, latest)):
        return None
    request = urllib.request.Request(  # noqa: S310 — host and repo are hard-coded above
        f"{GITHUB_API}/repos/{KIT_REPO}/compare/v{current}...v{latest}",
        headers={"Accept": "application/vnd.github+json",
                 "User-Agent": f"cli-tools-kit/{kit_version()}"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    commits = data.get("commits") if isinstance(data, dict) else None
    if not isinstance(commits, list):
        return None
    titles = []
    for entry in reversed(commits):   # GitHub lists the oldest first
        if not isinstance(entry, dict) or len(entry.get("parents") or ()) > 1:
            continue
        message = str((entry.get("commit") or {}).get("message") or "")
        if message.strip():
            titles.append(_title(message.strip().splitlines()[0]))
    return tuple(titles)


def _version_key(version: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3]) or (0,)


# --- the check ----------------------------------------------------------------------

def _cache_path() -> Path:
    return Path(state.IDENTITY.cache_path) / CACHE_NAME


def _load_cache() -> Dict:
    try:
        data = json.loads(_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_cache(data: Dict) -> None:
    path = _cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass   # the next start checks again; nothing else depends on the file


def check(force: bool = False, now: Optional[float] = None) -> List[Item]:
    """What is newer than what this installer runs.

    Fetches and asks pip only when ``force`` is set or the last successful
    check is a day old. When every fetch failed, or pip did, the date is left
    alone, so an offline start is retried on the next one. One repo that
    cannot be fetched (no credentials for a private repo) does not count as
    offline, or every start would go to the network again. Nor do the kit's
    commit titles, which are asked for once per pair of versions and cached.
    """
    now = time.time() if now is None else now
    cache = _load_cache()
    online = force or now - float(cache.get("checked", 0)) >= CHECK_INTERVAL
    repos = _repos()
    network_ok = False   # set by a fetch that worked, or when there is nothing to fetch
    fetchable = 0
    items: List[Item] = []

    for kind, name, path in repos:
        why = config_refusal(path)
        if why:
            # Once per reason in this process; the next start prints it again.
            if REFUSED.get(str(path)) != why:
                print(f"upgrade check: {name} not checked ({why})", file=sys.stderr)
            REFUSED[str(path)] = why
            continue   # a refused checkout says nothing about the network
        fetchable += 1
        if online and fetch(path):
            network_ok = True
        count = behind(path)
        if count:
            items.append(Item(kind, name, str(path),
                              f"{count} commit{'' if count == 1 else 's'}",
                              repo_changes(path)))
    if not fetchable:
        network_ok = True   # no repo to fetch: only the kit lookup below can say offline

    if kit_blocker() is None:
        cached = cache.get("kit") if cache.get("kit_python") == sys.executable else None
        latest = cached
        if online:
            latest = latest_kit()
            if latest is None:
                network_ok, latest = False, cached
            else:
                cache.update(kit=latest, kit_python=sys.executable)
        current = kit_version()
        if latest and _version_key(latest) > _version_key(current):
            span = f"{current}...{latest}"
            saved = cache.get("kit_changes")
            changes = None
            if isinstance(saved, dict) and saved.get("range") == span:
                changes = tuple(_title(str(t)) for t in saved.get("titles") or ())
            elif online:
                changes = kit_changes(current, latest)
                if changes is not None:
                    cache["kit_changes"] = {"range": span, "titles": list(changes)}
            items.append(Item("kit", KIT, sys.executable, f"{current} → {latest}",
                              changes or ()))

    if online and network_ok:
        cache["checked"] = now
        _save_cache(cache)
    return items


def last_checked() -> Optional[float]:
    """When :func:`check` last reached the network successfully, or None."""
    checked = _load_cache().get("checked")
    return float(checked) if isinstance(checked, (int, float)) else None


# --- the upgrade --------------------------------------------------------------------

Log = Callable[..., None]   # log(message, tag="info"); tags: info, success, error, header


def upgrade(items: Sequence[Item], tools: Sequence[discovery.ToolEntry],
            log: Log) -> Dict[str, object]:
    """Pull the repos in ``items``, upgrade the kit, reinstall what changed.

    Every installed tool whose repo was pulled runs its ``--install`` again
    (through ``install.install_tool``, so a wrapper's hooks apply), because its
    code and its requirements may have changed. The kit is upgraded when it is
    in ``items`` or the installer's own checkout was pulled, since that can
    change the installer's pin. It is never replaced by an older version, even
    when the pulled installer still pins one.

    Returns ``{"changed": bool, "errors": int}``. ``changed`` means the running
    installer is out of date and should restart.
    """
    changed, errors = False, 0
    pulled: List[str] = []
    for item in items:
        if item.kind == "kit":
            continue
        log(f"Pulling {item.name} ({item.detail})", "header")
        why = config_refusal(item.path)
        if why:
            errors += 1
            log(f"  ✗ {item.name} not pulled: refused ({why})", "error")
            continue
        ok, out = _git(item.path, "pull", "--ff-only", timeout=300)
        if ok:
            changed = True
            pulled.append(item.path)
            log(f"  ✓ {item.name} is up to date", "success")
        else:
            errors += 1
            log(f"  ✗ {item.name} not pulled: {_reason(out)}", "error")

    installer_pulled = any(i.kind == "installer" and i.path in pulled for i in items)
    if any(i.kind == "kit" for i in items) or installer_pulled:
        blocker = kit_blocker()
        # Ask again after the pull: an installer that still pins an older kit
        # exactly would otherwise make pip downgrade the one running now.
        latest = None if blocker else latest_kit()
        current = kit_version()
        if blocker:
            log(f"cli-tools-kit left as it is: {blocker}", "info")
        elif latest is None:
            errors += 1
            log("  ✗ pip could not say which cli-tools-kit the installer asks for", "error")
        elif _version_key(latest) <= _version_key(current):
            log(f"cli-tools-kit stays at {current}: nothing newer within the "
                "installer's pin", "info")
        else:
            log(f"Upgrading cli-tools-kit {current} → {latest}", "header")
            cmd = [sys.executable, "-m", "pip", "install", "--upgrade",
                   "--disable-pip-version-check", *kit_requirement()]
            try:
                result = subprocess.run(cmd, capture_output=True, encoding="utf-8",
                                        errors="replace", timeout=600)
                ok, out = result.returncode == 0, result.stdout + result.stderr
            except (OSError, subprocess.TimeoutExpired) as exc:
                ok, out = False, str(exc)
            if ok:
                changed = True
                log("  ✓ cli-tools-kit upgraded", "success")
            else:
                errors += 1
                tail = [line for line in out.splitlines() if line.strip()][-3:]
                log("  ✗ pip failed: " + (" | ".join(tail) or "no output"), "error")

    roots = [Path(p) for p in pulled]
    for tool in tools:
        script = Path(tool.script_path).resolve()
        if not any(root in script.parents for root in roots):
            continue
        if not install.is_installed(tool):
            continue
        log(f"Reinstalling {tool.name}")
        ok, out = install.install_row(tool)
        if ok:
            log(f"  ✓ {tool.name} reinstalled", "success")
        else:
            errors += 1
            log(f"  ✗ {tool.name}: {out}", "error")

    return {"changed": changed, "errors": errors}


def restart_argv() -> List[str]:
    """The command that starts this installer again the way it was started."""
    return [sys.executable, *(state.LAUNCH_ARGV or sys.argv)]
