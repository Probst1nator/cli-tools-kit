"""Sources — one installer offering tools that live in several repos.

An organisation's tools rarely sit in one checkout. This module lets the
installer read a list of repos from a TOML file next to it, put each one on
disk, and hand the engine one discovery root per repo.

``installer.toml`` is tracked and shared by everyone:

    [[source]]
    name = "acme/tools"
    path = "."                                    # relative to this file

    [[source]]
    name = "acme/lab"
    url = "https://github.com/acme/lab-tools"     # cloned into <root>/acme/lab

``installer.local.toml`` next to it is optional and belongs to one machine, so
it is gitignored by convention. It sets ``root`` and adds or replaces a ``path``
for a source matched by ``name``:

    root = "/home/me/checkouts"

    [[source]]
    name = "acme/lab"
    path = "/home/me/work/lab-tools"

The root is never guessed from where the config file happens to sit.
``run_installer`` takes ``--root``, else the ``root`` of the local file, else it
asks the user, and writes the answer back into the local file so the question is
asked once.

A source resolves in this order: the path from the local file, then the ``path``
from the tracked file, then an existing ``<root>/<name>``, then a clone of
``url`` into ``<root>/<name>``. Only ``https://`` URLs are cloned, the clone is
full rather than shallow, and a clone that fails prints one line and drops that
source, so the other repos' tools still install.

A resolved repo may carry its own ``installer.toml``; it is ignored. Only the
installer's own file, written by whoever ships the installer, says which repos
are cloned and from where. A file inside a cloned repo is that repo's content.
Every clone target must stay inside the root: a name that is absolute or has a
``..`` segment is refused.

An entry may name a GitHub organisation instead of one repo. The installer
lists the org's repos and keeps the ones carrying a topic. Such a repo is not
cloned or run at start: until the user installs from it, it is an "available"
row built from the listing's name, description and topics. Picking that row
(or ``--apply NAME``) clones it and installs its tools; after that it is an
ordinary source:

    [[source]]
    org     = "AutomatedAlchemy"
    topic   = "cli-tool-kit"                  # the default when omitted
    exclude = ["alchemy-installer"]           # repo names to skip
    include = ["manim-kit"]                   # allowlist; wins over exclude

``org`` is mutually exclusive with ``url`` and ``path``. The listing is cached
for a day, a network error falls back to the cached list and then to the
directories already under the root, and an explicit ``[[source]]`` with the
same ``name`` always wins over an org-derived one.

The whole feature is three calls:

    sources = load_sources("installer.toml")
    roots = resolve_sources(sources, root="~/acme-tools")

or, for a wrapper that just wants the installer:

    run_installer(os.path.join(HERE, "installer.toml"),
                  identity=InstallerIdentity(slug="acme-tools"),
                  entry_script=__file__)
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Collection, List, Optional, Sequence, Tuple

__all__ = ["Source", "OrgSource", "load_sources", "expand_org_sources",
           "resolve_sources", "run_installer", "local_root", "save_local_root",
           "default_root"]

# Pinned on every git call: only https is a transport, no hook, fsmonitor, pager,
# auto gc or auto maintenance runs. A repo-local .git/config can set more than
# these (filters, ssh and proxy commands, credential helpers), so a checkout is
# also read with :func:`config_refusal` before anything is fetched or pulled.
GIT_SAFE = ("--no-pager",
            "-c", "protocol.allow=never",
            "-c", "protocol.https.allow=always",
            "-c", "protocol.ext.allow=never",
            "-c", "protocol.file.allow=never",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "gc.auto=0",
            "-c", "maintenance.auto=false",
            "-c", "submodule.recurse=false",
            "-c", "fetch.recurseSubmodules=false",
            # A bare repository is only used when named with --git-dir.
            "-c", "safe.bareRepository=explicit")


def git_bound(path) -> Tuple[str, ...]:
    """Global git options that tie a call to the checkout ``config_refusal`` read.

    Without them git finds its repository itself: a ``.git`` that is not a repo
    sends it up to a parent repository, a bare repository at ``path`` is used
    instead of ``<path>/.git``. ``--git-dir`` and ``--work-tree`` switch that off.
    """
    top = os.path.abspath(str(path))
    return ("-C", top, f"--git-dir={top}/.git", f"--work-tree={top}")


def git_env() -> dict:
    """The environment for a git call: never ask for a password.

    An empty GIT_ASKPASS also stops git from falling back to SSH_ASKPASS;
    SSH_ASKPASS_REQUIRE=never stops ssh from using an askpass program at all. The
    user's own credential helpers (global config) stay in effect.
    """
    return dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", SSH_ASKPASS="",
                SSH_ASKPASS_REQUIRE="never", GCM_INTERACTIVE="never")


# The keys a checkout's own .git/config may hold. Every other key can make git
# run a command (filter.*, core.sshCommand, core.gitProxy, credential.*, include.*)
# or redirect it (url.*.insteadOf, core.worktree), so the checkout is refused.
_CONFIG_KEYS = frozenset((
    "core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
    "core.ignorecase", "core.precomposeunicode", "core.symlinks",
    "extensions.objectformat", "remote.origin.url", "remote.origin.fetch",
    "user.name", "user.email",
    # Read only by the release_check hook; git ignores it.
    "releasecheck.config"))


def config_refusal(path) -> Optional[str]:
    """Why git must not fetch or pull the checkout at ``path``, or None.

    Reads ``<path>/.git/config`` with ``git config --file``, which follows no
    include and runs nothing. The keys must be on a short allow list (see
    ``_CONFIG_KEYS``), ``remote.origin.url`` must be an https URL, a branch may
    only track ``origin``. The checkout must have a plain ``.git`` directory.
    """
    gitdir = Path(path) / ".git"
    if gitdir.is_symlink() or not gitdir.is_dir():
        return f"{path}: .git is not a plain directory"
    if (gitdir / "commondir").exists():
        return f"{path}: .git/commondir redirects the repository"
    config = gitdir / "config"
    if not config.is_file():
        return f"{path}: no .git/config"
    try:
        result = subprocess.run(["git", "--no-pager", "config", "--file", str(config),
                                 "--list", "-z"], capture_output=True, encoding="utf-8",
                                errors="replace", timeout=30, env=git_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{path}: cannot read .git/config ({exc})"
    if result.returncode != 0:
        return f"{path}: cannot read .git/config"
    urls = 0
    for record in result.stdout.split("\0"):
        if not record:
            continue
        name, _, value = record.partition("\n")
        parts = name.split(".")
        if len(parts) >= 3:
            section, sub, var = parts[0], ".".join(parts[1:-1]), parts[-1]
            key = f"{section}.{sub}.{var}"
            # vscode-merge-base is VS Code's own note; git ignores it.
            if section == "branch" and var in ("remote", "merge", "vscode-merge-base"):
                if var == "remote" and value != "origin":
                    return f"{path}: branch {sub} tracks '{value}', not origin"
                continue
        else:
            key = name
        if key not in _CONFIG_KEYS:
            return f"{path}: .git/config sets '{name}', which is not allowed"
        if key == "core.bare" and value != "false":
            return f"{path}: .git/config core.bare is not false"
        if key == "extensions.objectformat" and value.lower() not in ("sha1", "sha256"):
            return f"{path}: .git/config extensions.objectformat '{value}' is not sha1 or sha256"
        if key == "remote.origin.url":
            urls += 1
            if not value.lower().startswith("https://"):
                return f"{path}: remote.origin.url is not an https:// URL"
    if not urls:
        return f"{path}: .git/config has no remote.origin.url"
    return None


@dataclass(frozen=True)
class Source:
    """One repo an installer offers tools from.

    ``path`` is already absolute: ``load_sources`` resolves it against the TOML
    file it was written in. ``url`` is used only when no path is on disk.
    """

    name: str
    url: Optional[str] = None
    path: Optional[str] = None
    # Set on a source that came from an org listing, with the listing's own
    # metadata. ``listed`` is what separates a repo the user has not installed
    # from anything a config file named (see :func:`split_available`).
    listed: bool = False
    description: str = ""
    topics: Tuple[str, ...] = ()
    # True when ``path`` came from ``installer.local.toml``, a file that syncs
    # between hosts and so is not the user's word (see :func:`_pin_trusted`).
    pinned: bool = False
    # The ``path`` the tracked installer.toml gave, kept when a pin from
    # ``installer.local.toml`` replaces ``path``. A refused pin falls back to it.
    tracked_path: Optional[str] = None

    def _replace_path(self, path: Optional[str]) -> "Source":
        return dataclasses.replace(self, path=path, pinned=self.pinned or path != self.path)


# The default GitHub topic an org's repos are tagged with to be offered.
DEFAULT_ORG_TOPIC = "cli-tool-kit"

# A GitHub org or user name, and a topic: both are pasted into a URL path, so
# they stay to the characters GitHub itself allows. \Z, not $, so a trailing
# newline cannot smuggle a second path segment in.
_ORG_RE = re.compile(r"^[A-Za-z0-9-]{1,39}\Z")
_TOPIC_RE = re.compile(r"^[A-Za-z0-9-]{1,50}\Z")

# The one host this module talks to, hard-coded so a config file cannot point
# the listing at somewhere else.
GITHUB_API = "https://api.github.com"

# How long a cached listing is used without asking GitHub again.
ORG_CACHE_TTL = 24 * 60 * 60

# Enough for 500 repos; a listing longer than that is a config mistake.
ORG_MAX_PAGES = 5

ORG_TIMEOUT = 10
GH_TOKEN_TIMEOUT = 5


@dataclass(frozen=True)
class OrgSource:
    """One GitHub organisation whose topic-tagged repos become sources.

    Expanded into ordinary :class:`Source` entries by
    :func:`expand_org_sources`, which is the only place in this module that
    reaches the network.
    """

    org: str
    topic: str = DEFAULT_ORG_TOPIC
    include: Tuple[str, ...] = ()
    exclude: Tuple[str, ...] = ()
    # ``installer.local.toml``'s ``[[source]]`` path overrides, as already
    # absolute paths keyed by repo name. A listed repo whose name is in here
    # resolves to that checkout instead of being cloned, exactly as the
    # override works for a tracked ``[[source]]``. A tuple of pairs, not a
    # dict, because this dataclass is frozen and has to stay hashable.
    pins: Tuple[Tuple[str, str], ...] = ()

    def pin_for(self, name: str) -> Optional[str]:
        return dict(self.pins).get(name)


# --- TOML -------------------------------------------------------------------

def _toml_module():
    """``tomllib`` (Python 3.11+), ``tomli`` if it is installed, else None."""
    try:
        import tomllib  # noqa: PLC0415
        return tomllib
    except ImportError:
        pass
    try:
        import tomli  # noqa: PLC0415
        return tomli
    except ImportError:
        return None


def _read_toml(path: Path, log: Callable = print) -> dict:
    """One TOML file as a dict, empty if it is absent or does not parse."""
    toml = _toml_module()
    if toml is None:
        log(f"{path.name}: not read (needs Python 3.11 or `pip install tomli`)")
        return {}
    if not path.is_file():
        return {}
    try:
        with open(path, "rb") as fh:
            return toml.load(fh)
    except (OSError, ValueError) as exc:
        log(f"{path.name}: not read ({exc})")
        return {}


def _local_path_for(config_path: Path) -> Path:
    """``installer.toml`` -> ``installer.local.toml`` in the same directory."""
    return config_path.with_name(config_path.stem + ".local" + config_path.suffix)


def _absolute(base: Path, raw: str) -> str:
    return os.path.abspath(os.path.join(str(base), os.path.expanduser(raw)))


def local_root(config_path, local_path=None) -> Optional[str]:
    """The top-level ``root`` of the local file next to ``config_path``, or None."""
    config_path = Path(config_path)
    local = Path(local_path) if local_path is not None else _local_path_for(config_path)
    value = _read_toml(local).get("root")
    if isinstance(value, str) and value:
        return str(Path(os.path.expanduser(value)).absolute())
    return None


def save_local_root(config_path, root, local_path=None, log: Callable = print) -> bool:
    """Write ``root`` into the local file next to ``config_path``.

    Returns False and changes nothing when the file already sets a ``root``: a
    value someone put there by hand is never overwritten. Existing
    ``[[source]]`` entries are kept, and the key is written above them, because
    a top-level key written after a table would belong to that table.
    """
    config_path = Path(config_path)
    local = Path(local_path) if local_path is not None else _local_path_for(config_path)
    if local_root(config_path, local) is not None:
        return False
    existing = ""
    if local.is_file():
        try:
            existing = local.read_text(encoding="utf-8")
        except OSError as exc:
            log(f"{local.name}: not updated ({exc})")
            return False
    # A TOML literal string, because a Windows root is full of backslashes and
    # a basic string would read them as escapes: "C:\Users\..." dies on \U and
    # takes the whole file with it, so the question would be asked again on
    # every launch. A path holding a single quote falls back to a basic string
    # with the two characters TOML needs escaped there.
    if "'" in root:
        line = 'root = "{}"\n'.format(root.replace("\\", "\\\\").replace('"', '\\"'))
    else:
        line = f"root = '{root}'\n"
    try:
        local.write_text(line + ("\n" + existing.lstrip("\n") if existing.strip() else ""),
                         encoding="utf-8")
    except OSError as exc:
        log(f"{local.name}: not written ({exc})")
        return False
    return True


def _names(entry: dict, key: str) -> Tuple[str, ...]:
    """One of the ``include`` / ``exclude`` lists, as a tuple of strings."""
    raw = entry.get(key)
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in raw if isinstance(item, str) and item)


def _org_source(entry: dict, config_name: str, log: Callable,
                pins: Tuple[Tuple[str, str], ...] = ()) -> Optional[OrgSource]:
    """One ``[[source]]`` table with an ``org``, or None when it is unusable.

    Reported and dropped the same way an https-only violation is: one line
    naming what is wrong, and the other sources still install.
    """
    org = entry.get("org")
    if not isinstance(org, str) or not _ORG_RE.match(org):
        log(f"{config_name}: a [[source]] with an unusable org "
            f"({org!r}), skipped")
        return None
    if entry.get("url") or entry.get("path"):
        log(f"{org}: a [[source]] cannot have both org and url/path, skipped")
        return None
    topic = entry.get("topic", DEFAULT_ORG_TOPIC)
    if not isinstance(topic, str) or not _TOPIC_RE.match(topic):
        log(f"{org}: {topic!r} is not a usable topic, skipped")
        return None
    return OrgSource(org=org, topic=topic,
                     include=_names(entry, "include"),
                     exclude=_names(entry, "exclude"),
                     pins=pins)


def load_sources(config_path, local_path=None, log: Callable = print) -> List:
    """The ``[[source]]`` entries of one TOML file, local overrides applied.

    ``local_path`` defaults to ``installer.local.toml`` next to ``config_path``.
    A ``path`` is taken relative to the file it is written in. An entry without
    a name is reported and dropped.

    An entry that carries an ``org`` instead of a ``name`` becomes an
    :class:`OrgSource` in the returned list. :func:`expand_org_sources` turns
    those into ordinary :class:`Source` entries; :func:`resolve_sources` ignores
    any that are left, so a caller that does not expand simply gets no tools
    from the org rather than an error.
    """
    config_path = Path(config_path)
    local_path = Path(local_path) if local_path is not None else _local_path_for(config_path)
    data = _read_toml(config_path, log)
    local = _read_toml(local_path, log)

    overrides = {entry["name"]: entry
                 for entry in local.get("source") or []
                 if isinstance(entry, dict) and entry.get("name")}

    # The same overrides an explicit [[source]] gets, kept for the org
    # expansion: the repos it derives do not exist yet at this point, so a pin
    # naming one of them can only be applied later, by name.
    pins = tuple((name, _absolute(local_path.parent, entry["path"]))
                 for name, entry in overrides.items()
                 if isinstance(entry.get("path"), str) and entry["path"])

    sources: List = []
    for entry in data.get("source") or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not name:
            if "org" in entry:
                org_source = _org_source(entry, config_path.name, log, pins)
                if org_source is not None:
                    sources.append(org_source)
                continue
            log(f"{config_path.name}: a [[source]] without a name, skipped")
            continue
        if entry.get("org"):
            log(f"{name}: a [[source]] cannot have both org and url/path, skipped")
            continue
        override = overrides.get(name, {}).get("path")
        raw = override or entry.get("path")
        base = local_path.parent if override else config_path.parent
        path = _absolute(base, raw) if raw else None
        tracked = (_absolute(config_path.parent, entry["path"])
                   if override and entry.get("path") else None)
        sources.append(Source(name=name, url=entry.get("url"), path=path,
                              pinned=bool(override), tracked_path=tracked))
    return sources


# --- GitHub org listings ----------------------------------------------------

def _gh_token() -> Optional[str]:
    """The token ``gh auth token`` prints, or None.

    Opportunistic: with the GitHub CLI logged in, the listing also sees the
    org's private repos. Without it the public listing is used. The token is
    never logged.
    """
    if not shutil.which("gh"):
        return None
    try:
        result = subprocess.run(["gh", "auth", "token"], capture_output=True,
                                text=True, timeout=GH_TOKEN_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    token = result.stdout.strip()
    return token or None


def _api_version() -> str:
    from . import __version__  # noqa: PLC0415 — avoids an import cycle at module load
    return __version__


def _fetch_org_repos(org: str, token: Optional[str]) -> List[dict]:
    """Every repo of one org, over as many pages as GitHub needs.

    Raises ``OSError`` (which ``urllib`` errors are) on anything that goes
    wrong, so the one caller can fall back in a single place.
    """
    headers = {"Accept": "application/vnd.github+json",
               "User-Agent": f"cli-tools-kit/{_api_version()}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    repos: List[dict] = []
    for page in range(1, ORG_MAX_PAGES + 1):
        query = f"per_page=100&page={page}"
        if not token:
            # Without a token only public repos are visible anyway; asking for
            # them explicitly keeps the response small.
            query += "&type=public"
        request = urllib.request.Request(  # noqa: S310 — the host is hard-coded above
            f"{GITHUB_API}/orgs/{org}/repos?{query}", headers=headers)
        with urllib.request.urlopen(request, timeout=ORG_TIMEOUT) as response:
            batch = json.loads(response.read().decode("utf-8"))
        if not isinstance(batch, list):
            raise OSError("the listing was not a JSON array")
        repos.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < 100:
            break
    return repos


def _keep_fields(repos: Sequence[dict]) -> List[dict]:
    """Only the fields this module uses, so the cache stays small and readable."""
    keep = ("name", "clone_url", "topics", "archived", "default_branch",
            "description")
    return [{field_name: repo.get(field_name) for field_name in keep}
            for repo in repos if repo.get("name")]


def _cache_file(cache_dir, org: str) -> Path:
    return Path(os.path.expanduser(str(cache_dir))) / f"org-{org}.json"


def _read_org_cache(cache_dir, org: str) -> Optional[dict]:
    """The cached listing for one org, or None when there is none to read."""
    try:
        with open(_cache_file(cache_dir, org), encoding="utf-8") as fh:
            cached = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(cached, dict) or not isinstance(cached.get("repos"), list):
        return None
    return cached


def _write_org_cache(cache_dir, org: str, topic: str, repos: Sequence[dict],
                     log: Callable) -> None:
    path = _cache_file(cache_dir, org)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"fetched_at": time.time(), "topic": topic,
                                    "repos": list(repos)}, indent=1),
                        encoding="utf-8")
    except OSError as exc:
        log(f"{org}: the listing was not cached ({exc})")


DESCRIPTION_MAX = 200


def clean_text(text, limit: int = DESCRIPTION_MAX) -> str:
    """Text from a listing as one line of display text.

    Control and format characters (ANSI escapes, bidi overrides, newlines) become
    spaces, runs of spaces collapse, and the result is cut to ``limit`` characters.
    """
    text = " ".join("".join(" " if unicodedata.category(ch)[0] == "C" else ch
                            for ch in str(text)).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


# What GitHub allows in a repo name. A listing is untrusted, so a name outside this
# set is dropped before it can be shown, used as a directory name or in a shortcut.
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,99}\Z")


def _age(seconds: float) -> str:
    """"2h ago", "3 days ago" — how long ago a listing was fetched."""
    delta = max(0.0, time.time() - seconds)
    if delta < 90 * 60:
        return f"{int(delta // 60)}min ago"
    if delta < 36 * 3600:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)} days ago"


def _selected(entry: OrgSource, repos: Sequence[dict]) -> List[dict]:
    """The repos of one listing this entry offers.

    ``include`` is an allowlist and wins over ``exclude``; the topic is still
    required either way, so a repo that lost its tag stops being offered
    without anyone having to edit the config.
    """
    chosen = []
    for repo in repos:
        name = repo.get("name")
        if (not isinstance(name, str) or not _REPO_NAME_RE.match(name)
                or repo.get("archived")):
            continue
        topics = repo.get("topics") or []
        if entry.topic not in topics:
            continue
        if entry.include:
            if name not in entry.include:
                continue
        elif name in entry.exclude:
            continue
        chosen.append(repo)
    return chosen


def _source_dirs(source: "Source", base: Optional[Path], pins: bool) -> List[Path]:
    """The directories an explicit source can be resolved to, resolved.

    Its tracked ``path`` and ``<root>/<name>``; with ``pins``, also a path from
    ``installer.local.toml``, which :func:`split_available` may still drop.
    """
    paths = [source.tracked_path if source.pinned else source.path]
    if pins and source.pinned:
        paths.append(source.path)
    if base is not None:
        paths.append(_target_for(source.name, base))
    found = []
    for path in paths:
        if not path:
            continue
        try:
            found.append(Path(os.path.expanduser(str(path))).resolve())
        except (OSError, RuntimeError):
            continue
    return found


def _holders(explicit: Sequence["Source"], base: Optional[Path]) -> set:
    """The directories above the explicit sources' checkouts.

    A repo from the org whose directory is one of these (``org`` for a source
    ``org/lab``) is not offered: probing ``org`` would walk the other repos
    beside the source. A pin does not count: it may be dropped later.
    """
    holders: set = set()
    for source in explicit:
        for path in _source_dirs(source, base, pins=False):
            holders.update(path.parents)
    return holders


def repo_boundaries(sources: Sequence, root) -> List[Path]:
    """The checkout directories of the explicit sources, for :func:`installed_repos`.

    Pins count here: a boundary only takes trust away from the directories above it.
    """
    base = Path(os.path.expanduser(str(root)))
    return [path for source in sources if isinstance(source, Source)
            for path in _source_dirs(source, base, pins=True)]


def _held(candidate: "Source", base: Optional[Path], holders: set) -> Optional[Path]:
    """The directory of ``candidate`` that holds an explicit source, or None.

    Checks the pin and, when :func:`split_available` would drop the pin of a
    listed repo, the ``<root>/<name>`` it falls back to.
    """
    targets = []
    if candidate.path:
        targets.append(Path(os.path.expanduser(candidate.path)))
    if base is not None and (not candidate.path or not Path(candidate.path).is_dir()
                             or not _pin_in_root(candidate, base)):
        fallback = _target_for(candidate.name, base)
        if fallback is not None:
            targets.append(fallback)
    for target in targets:
        try:
            if target.resolve() in holders:
                return target
        except (OSError, RuntimeError):
            continue
    return None


def _from_root(entry: OrgSource, root, log: Callable,
               trusted: Optional[Collection[str]] = None) -> List[Source]:
    """The last fallback: the org's checkouts that are already under the root.

    No listing and no cache, so what is on disk is all this run knows about.
    A path-only source, because without a listing there is no clone URL. With
    ``trusted``, only the directories it names: a directory under the root is
    not the org's just because it is there.
    """
    base = Path(os.path.expanduser(str(root)))
    found = []
    try:
        entries = sorted(item for item in base.iterdir() if item.is_dir())
    except OSError:
        entries = []
    for item in entries:
        if trusted is not None and item.name not in trusted:
            continue
        if entry.include:
            if item.name not in entry.include:
                continue
        elif item.name in entry.exclude:
            continue
        found.append(Source(name=item.name, path=str(item.resolve())))
    log(f"{entry.org}: no listing and no cache, using the "
        f"{len(found)} checkout(s) already under {base}")
    return found


def _org_listing(entry: OrgSource, *, refresh: bool, clone: bool, cache_dir,
                 log: Callable) -> Optional[Tuple[List[dict], str]]:
    """One org's repo list plus the line describing where it came from.

    None when neither the network nor the cache produced one. ``clone=False``
    is the network-free path, so it never fetches.
    """
    cached = _read_org_cache(cache_dir, entry.org)
    fetched_at = cached.get("fetched_at") if cached else None
    fresh_enough = (isinstance(fetched_at, (int, float))
                    and time.time() - fetched_at < ORG_CACHE_TTL)

    if not clone:
        if cached is None:
            return None
        return cached["repos"], f"cached listing from {_age(fetched_at or 0)}"
    if cached is not None and fresh_enough and not refresh:
        return cached["repos"], f"listed {_age(fetched_at)}"

    try:
        repos = _keep_fields(_fetch_org_repos(entry.org, _gh_token()))
    except (OSError, ValueError, urllib.error.HTTPError) as exc:
        reason = getattr(exc, "reason", None) or exc
        if cached is None:
            return None
        log(f"{entry.org}: not listed, using the cached listing from "
            f"{_age(fetched_at or 0)} ({reason})")
        return cached["repos"], f"cached listing from {_age(fetched_at or 0)}"

    if cached is not None:
        before = {repo.get("name") for repo in _selected(entry, cached["repos"])}
        gone = sorted(before - {repo.get("name") for repo in _selected(entry, repos)})
        if gone:
            log(f"{entry.org}: {len(gone)} repos dropped since the last "
                f"listing: {', '.join(gone)}")
    _write_org_cache(cache_dir, entry.org, entry.topic, repos, log)
    return repos, "listed just now"


def expand_org_sources(sources: Sequence, *, refresh: bool = False, cache_dir,
                       root=None, clone: bool = True, log: Callable = print,
                       trusted: Optional[Collection[str]] = None) -> List[Source]:
    """Replace every :class:`OrgSource` with the repos it stands for.

    Each kept repo becomes an ordinary ``Source(name=<repo>, url=<clone_url>)``,
    so resolution, cloning, nesting, discovery and the ``--advertise`` probe all
    work on it unchanged. A repo that carries the topic but turns out to hold no
    tool clones, advertises nothing, and is dropped by the walker as any other
    directory is.

    An explicit ``[[source]]`` with the same ``name`` wins, so one repo can be
    pinned to a fork or a local checkout while the rest of the org follows the
    listing. A ``path`` in ``installer.local.toml`` naming a listed repo pins it
    the same way, carried here on ``OrgSource.pins`` because the repo it names
    does not exist yet when that file is read.

    ``clone=False`` is the network-free path the login check takes: it uses the
    cache, then the directories already under ``root``, and never fetches. With
    ``trusted`` (the names of the repos the user has installed from), that
    last fallback offers those directories and no others.
    """
    explicit = {source.name for source in sources if isinstance(source, Source)}
    base = Path(os.path.expanduser(str(root))) if root is not None else None
    holders = _holders([source for source in sources if isinstance(source, Source)], base)
    expanded: List[Source] = []
    for source in sources:
        if isinstance(source, Source):
            expanded.append(source)
            continue
        if not isinstance(source, OrgSource):
            continue
        listing = _org_listing(source, refresh=refresh, clone=clone,
                               cache_dir=cache_dir, log=log)
        if listing is None:
            derived = (_from_root(source, root, log, trusted)
                       if root is not None else [])
        else:
            repos, provenance = listing
            kept = _selected(source, repos)
            log(f"{source.org}: {len(kept)} repos tagged {source.topic} "
                f"({provenance})")
            derived = [Source(name=repo["name"], url=repo.get("clone_url"), listed=True,
                              description=clean_text(repo.get("description") or ""),
                              topics=tuple(clean_text(t, 50) for t in repo.get("topics") or []
                                           if isinstance(t, str)))
                       for repo in kept]
        # A local pin wins over the clone URL, so the checkout on this machine
        # is used and nothing is fetched. A pin whose directory is gone is left
        # in place: _resolve_one falls through to the URL, which is what the
        # override does for a tracked source too.
        derived = [candidate._replace_path(source.pin_for(candidate.name) or candidate.path)
                   for candidate in derived]
        for candidate in derived:
            if candidate.name in explicit:
                continue
            held = _held(candidate, base, holders)
            if held is not None:
                log(f"{candidate.name}: its directory {held} holds a source from "
                    f"installer.toml, skipped")
                continue
            url = candidate.url
            if url is not None and not str(url).lower().startswith("https://"):
                log(f"{candidate.name}: {url} is not an https:// URL, skipped")
                continue
            explicit.add(candidate.name)
            expanded.append(candidate)
    return expanded


# --- resolution -------------------------------------------------------------

def _git(*args):
    try:
        result = subprocess.run(["git", *GIT_SAFE, *args], capture_output=True, text=True,
                                env=git_env())
    except OSError as exc:
        return False, str(exc)
    return result.returncode == 0, (result.stdout + result.stderr).strip()


def _git_reason(output: str, fallback: str = "git failed") -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return next((line for line in lines if line.startswith("fatal:")),
                lines[-1] if lines else fallback)


def _clone_reason(output: str) -> str:
    return _git_reason(output, "git clone failed")


def _target_for(name: str, root: Path) -> Optional[Path]:
    """``<root>/<name>``, or None when the name would leave the root.

    A name may hold ``/`` to nest (``org/tools``). An empty, ``.`` or ``..``
    segment, an absolute name, a backslash or a NUL is refused.
    """
    parts = str(name).split("/")
    if (not name or "\\" in name or "\x00" in name or os.path.isabs(name)
            or any(part in ("", ".", "..") for part in parts)):
        return None
    target = root.joinpath(*parts)
    try:
        target.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return target


def _pullable(source: Source, root: Path) -> Optional[Path]:
    """The clone of ``source`` that a refresh or an upgrade may pull, or None.

    Only a checkout the installer cloned from ``url`` qualifies; one pinned by
    ``path`` is someone's working tree and is never pulled.
    """
    if not source.url or (source.path and Path(source.path).is_dir()):
        return None
    target = _target_for(source.name, root)
    return target if target is not None and (target / ".git").is_dir() else None


def existing_refusal(source: Source, directory: Path) -> Optional[str]:
    """Why a directory that is already there is not the repo ``source`` names, or None.

    A source with a clone URL is only used when the checkout's own remote is that
    URL and its ``.git/config`` passes :func:`config_refusal`; anyone can drop a
    directory of that name into a synced tree. A source without a URL is accepted:
    the pick, or the config file that named it, is the consent.
    """
    if not source.url:
        return None
    why = config_refusal(directory)
    if why:
        return why
    try:
        result = subprocess.run(["git", "--no-pager", "config", "--file",
                                 str(directory / ".git" / "config"), "--get-all",
                                 "remote.origin.url"], capture_output=True,
                                encoding="utf-8", errors="replace", timeout=30,
                                env=git_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{directory}: cannot read its remote ({exc})"

    def norm(url: str) -> str:
        url = url.strip().rstrip("/")
        return (url[:-4] if url.endswith(".git") else url).rstrip("/").lower()

    urls = [norm(line) for line in result.stdout.splitlines() if line.strip()]
    if urls != [norm(source.url)]:
        return (f"{directory} already exists and its remote is not "
                f"{source.url}; move it away or install from it by hand")
    return None


def _unchecked(source: Source, trusted: Optional[Collection[str]]) -> bool:
    """Whether a directory of this source is used without the existing-checkout checks."""
    return (trusted is None or source.listed or not source.url
            or source.name in trusted)


def _resolve_one(source: Source, root: Path, refresh: bool, log: Callable,
                 clone: bool, trusted: Optional[Collection[str]] = None) -> Optional[Path]:
    """Where one source sits on disk, cloning it if that is the only way."""
    if source.path and Path(source.path).is_dir():
        directory = Path(source.path)
        # Only a path from installer.local.toml is checked, and not when the
        # directory itself was installed from (see _pin_trusted). One from the
        # tracked installer.toml is as given: whoever ships the installer named it.
        why = (existing_refusal(source, directory)
               if (source.pinned and trusted is not None and not source.listed
                   and source.url and not _pin_trusted(source, trusted, root)) else None)
        if why:
            log(f"{source.name}: not used, refused ({why})")
            return None
        return directory.resolve()

    target = _target_for(source.name, root)
    if target is None:
        log(f"{source.name}: not a name inside {root}, skipped")
        return None
    if target.is_dir():
        why = None if _unchecked(source, trusted) else existing_refusal(source, target)
        if why:
            log(f"{source.name}: not used, refused ({why})")
            return None
        if refresh and clone and _pullable(source, root):
            why = config_refusal(target)
            if why:
                log(f"{source.name}: not updated, refused ({why})")
                return target.resolve()
            ok, out = _git(*git_bound(target), "pull", "--ff-only")
            # A pull can fail for reasons the user cannot fix here: the remote
            # is gone, the network is down, the history diverged. One line, and
            # the checkout that is already on disk is used as it stands.
            log(f"{source.name}: pulled" if ok else
                f"{source.name}: not updated, using the checkout as it is"
                f" ({_git_reason(out)})")
        return target.resolve()

    if not source.url:
        if clone:
            log(f"{source.name}: no checkout at {target} and no url, skipped")
        return None
    if not source.url.lower().startswith("https://"):
        if clone:
            log(f"{source.name}: {source.url} is not an https:// URL, skipped")
        return None
    if not clone:
        return None
    if not (root.is_dir() and os.access(str(root), os.W_OK)):
        log(f"{source.name}: not cloned, skipped ({root} does not exist or cannot be"
            " written to; pass --root DIR to clone somewhere else)")
        return None

    log(f"Cloning {source.url} -> {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    ok, out = _git("clone", source.url, str(target))
    if not ok:
        log(f"{source.name}: not cloned, skipped ({_clone_reason(out)})")
        return None
    return target.resolve()


def _resolve_level(sources: Sequence[Source], root: Path, refresh: bool, log: Callable,
                   clone: bool, found: List[Path], seen: set,
                   pullable: Optional[List[Tuple[str, str]]] = None,
                   trusted: Optional[Collection[str]] = None) -> None:
    for source in sources:
        if not isinstance(source, Source):
            # An OrgSource nobody expanded. Ignored rather than fatal, so a
            # caller that skipped expand_org_sources still installs the rest.
            continue
        path = _resolve_one(source, root, refresh, log, clone, trusted)
        if path is None or path in seen:
            continue
        seen.add(path)
        found.append(path)
        if pullable is not None and _pullable(source, root):
            pullable.append((source.name, str(path)))
        # An installer.toml inside the repo is the repo's content, not
        # configuration: it is never read, so a repo cannot name more repos.


def resolve_sources(sources: Sequence[Source], root, refresh: bool = False,
                    log: Callable = print, clone: bool = True,
                    pullable: Optional[List[Tuple[str, str]]] = None,
                    trusted: Optional[Collection[str]] = None) -> List[Path]:
    """Put every source on disk and return one discovery root per repo.

    Clones the sources that are given by a URL and are not on disk yet. With
    ``refresh`` the clones are also brought up to date with ``git pull
    --ff-only``; a checkout given by ``path`` is never pulled. A source that
    cannot be resolved prints one line and is left out.

    An ``installer.toml`` inside a resolved repo is ignored. A path that is
    already in the result is listed once.

    ``clone=False`` resolves from the filesystem alone and never reaches the
    network, which is what the login check needs.

    A list passed as ``pullable`` receives ``(name, path)`` for every resolved
    repo the installer cloned and may pull; a ``path`` checkout never is.

    With ``trusted`` (the names of the repos the user has installed from), a
    directory that is already there for a source with a URL, and not in
    ``trusted``, is used only when it passes :func:`existing_refusal`; otherwise
    ``log`` gets one line and the source is left out.
    """
    root = Path(os.path.expanduser(str(root))).absolute()
    found: List[Path] = []
    _resolve_level(sources, root, refresh, log, clone, found, set(), pullable, trusted)
    return found


# --- which repos the user has installed from -----------------------------------

def installed_repos(root, identity=None, boundaries: Sequence = ()) -> set:
    """Names of the directories directly under ``root`` that an installed
    shortcut or alias of this installer runs a script from.

    Read from the host's shortcut and alias files, never by running a tool.
    This is the installer's idea of "a repo the user has installed": a clone
    nobody installed from is only a directory. ``boundaries`` are checkout
    directories known to be repos (:func:`repo_boundaries`): a script inside
    one trusts that directory and the ones below it, not the ones above
    (``org/lab``, not ``org``).
    """
    from . import sweep  # noqa: PLC0415 — keeps the import graph flat
    # Both sides resolved, so a symlinked root still counts its installs.
    base = Path(os.path.expanduser(str(root))).resolve()
    inner = []
    for boundary in boundaries:
        try:
            inner.append(Path(boundary).resolve().relative_to(base).parts)
        except (ValueError, OSError, RuntimeError):
            continue
    names = set()
    for script in sweep.installed_scripts(identity):
        try:
            relative = Path(script).resolve().relative_to(base)
        except (ValueError, OSError, RuntimeError):
            continue
        parts = relative.parts
        if len(parts) > 1:
            start = max([len(b) for b in inner if 0 < len(b) < len(parts)
                         and parts[:len(b)] == b] or [1])
            # Every directory prefix from the repo down: a/b trusts a/b, never its sibling a/c.
            for end in range(start, len(parts)):
                names.add("/".join(parts[:end]))
    return names


def _pin_trusted(source: Source, trusted: Collection[str], root=None) -> bool:
    """Whether ``source.path`` is a directory the user has installed from.

    Only a directory directly under ``root`` whose own name is in ``trusted``. The
    source's name does not count: ``installer.local.toml`` can name any path.
    """
    if not source.path or root is None:
        return False
    try:
        real = Path(source.path).resolve()
        return (real.parent == Path(os.path.expanduser(str(root))).resolve()
                and real.name in trusted)
    except (OSError, RuntimeError):
        return False


def _pin_passes_checkout_check(source: Source) -> bool:
    """Whether the pin of an explicit source is a checkout of that source, wherever it lies."""
    if not source.url or not source.path or not Path(source.path).is_dir():
        return False
    return existing_refusal(source, Path(source.path)) is None


def _pin_in_root(source: Source, root) -> bool:
    """Whether ``source.path`` resolves to a directory directly under ``root``."""
    try:
        return (Path(source.path).resolve().parent
                == Path(os.path.expanduser(str(root))).resolve())
    except (OSError, RuntimeError):
        return False


def _is_trusted(source: Source, trusted: Collection[str], root=None) -> bool:
    """Whether the user has installed from this source.

    A source with a ``path`` is trusted by that path (see :func:`_pin_trusted`),
    one without by its name. A pin only says where a repo lives; it never makes
    the repo trusted, and a trusted name does not make an arbitrary pin trusted.
    """
    if source.path:
        return _pin_trusted(source, trusted, root)
    return source.name in trusted


def split_available(expanded: Sequence[Source], trusted: Collection[str], root=None,
                    log: Optional[Callable] = None) -> Tuple[List[Source], List[Source]]:
    """``(ready, available)``: what may be resolved and what may only be shown.

    A listed repo is *available* until the user installs from it: its code is
    neither cloned nor run. It is *ready* only when it is in ``trusted`` (see
    :func:`_is_trusted`). A source from a config file (an explicit ``[[source]]``)
    is ready: whoever ships the installer named it. Its ``path`` from
    ``installer.local.toml`` is honoured when the directory is one the user
    installed from (see :func:`_pin_trusted`), or, for a source with a ``url``,
    when it passes :func:`existing_refusal`; otherwise the pin is dropped and
    ``log`` says so. A wrapper can mark
    a local directory ``listed=True`` to get the same treatment for it.
    """
    ready: List[Source] = []
    available: List[Source] = []
    for source in expanded:
        if source.listed and source.path and root is not None and (
                not Path(source.path).is_dir() or not _pin_in_root(source, root)):
            if log is not None:
                why = ("does not exist and is ignored" if not Path(source.path).is_dir()
                       else "is ignored: a pin counts only for a directory directly under "
                            "the root that you installed from")
                log(f"{source.name}: the path {source.path} in installer.local.toml {why}")
            source = dataclasses.replace(source, path=None, pinned=False)
        if source.listed:
            (ready if _is_trusted(source, trusted, root) else available).append(source)
        elif source.pinned and source.path and (
                not Path(source.path).is_dir()
                or (not _pin_trusted(source, trusted, root)
                    and not _pin_passes_checkout_check(source))):
            if log is not None:
                why = ("does not exist and is ignored" if not Path(source.path).is_dir()
                       else "is ignored: a pin counts only for a checkout of the source's "
                            "url or a directory under the root that you installed from")
                log(f"{source.name}: the path {source.path} in installer.local.toml {why}")
            ready.append(dataclasses.replace(source, path=source.tracked_path, pinned=False,
                                             tracked_path=None))
        else:
            ready.append(source)
    return ready, available


# The repos the user chose to install from, written when a listed repo is cloned.
# A repo is also counted from the shortcuts and aliases on the host (see
# installed_repos); this file adds the ones that left none, such as a tool that
# only brings a skill or an MCP server.
INSTALLED_REPOS_NAME = "installed-repos.json"


def _record_file(identity) -> Path:
    return Path(identity.config_path) / INSTALLED_REPOS_NAME


def _read_record(identity) -> set:
    try:
        data = json.loads(_record_file(identity).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    names = data.get("repos") if isinstance(data, dict) else None
    return {n for n in names if isinstance(n, str)} if isinstance(names, list) else set()


def _write_record(identity, names: Collection[str], log: Callable) -> None:
    path = _record_file(identity)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"repos": sorted(names)}, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log(f"{INSTALLED_REPOS_NAME}: not written ({exc})")


class _Repos:
    """The listed repos of one installer run that the user has not installed from.

    ``state.REPOS`` while the installer runs. Nothing here clones or runs a
    repo until :meth:`fetch`, which only an install of that repo's row reaches.
    """

    def __init__(self, identity, root) -> None:
        self.identity = identity
        self.root = Path(os.path.expanduser(str(root))).absolute()
        self.trusted: set = set()
        self.available: dict = {}       # repo name -> its listed Source
        self.roots: List[str] = []      # the engine's discovery roots, filled in place
        self.dirs: dict = {}            # source name -> directory name under the root
        self.fetched: dict = {}         # repo name -> its directory, picked this session
        self.boundaries: List[Path] = []  # checkouts of the explicit sources
        self.config: Optional[Path] = None  # the sources file
        self.reload: Callable = lambda: None  # reads the disk again, without network

    def refresh_trust(self) -> None:
        self.trusted = (installed_repos(self.root, self.identity, self.boundaries)
                        | _read_record(self.identity))

    def forget(self, name: str, source: Optional[Source] = None) -> None:
        """Undo a pick that installed nothing: drop the record and offer the row again."""
        marks = {name, self.dirs.pop(name, name)}
        path = self.fetched.pop(name, None)
        if path in self.roots:
            self.roots.remove(path)
        _write_record(self.identity, _read_record(self.identity) - marks, lambda *_: None)
        self.refresh_trust()
        if source is not None and not _is_trusted(source, self.trusted, self.root):
            self.available[name] = source

    def installed(self, name: str) -> bool:
        source = self.available.get(name)
        if source is None:
            return name in self.trusted
        return _is_trusted(source, self.trusted, self.root)

    def available_tools(self) -> list:
        """One row per listed repo that is not installed, from the listing alone."""
        from .discovery import ToolEntry  # noqa: PLC0415 — keeps the import graph flat
        rows = []
        for name, source in sorted(self.available.items()):
            target = _target_for(name, self.root)
            if target is None or _is_trusted(source, self.trusted, self.root):
                continue
            note = "available, not installed"
            if source.topics:
                note += f" ({', '.join(source.topics)})"
            rows.append(ToolEntry(
                name=name, desktop_file=f"{name}.desktop",
                script_path=str(target / "main.py"), args=[], icon="system-run",
                description=f"{note}: {source.description}" if source.description else note,
                terminal=False, category="available", capability="available",
                tags=["CLI"], alias=name, source_repo=name))
        return rows

    def prune(self, tools: Sequence, in_use: Callable) -> None:
        """Forget the recorded repos none of whose tools is installed any more.

        ``tools`` are the discovered tools, ``in_use(tool)`` says whether one still
        has a shortcut, alias, skill or MCP server. The repo goes back to being
        listed only. Shortcuts and aliases count for the repos they name either way.
        """
        record = _read_record(self.identity)
        base = self.root.resolve()
        seen, used = set(), set()
        for tool in tools:
            if getattr(tool, "source_repo", ""):
                continue
            try:
                parts = Path(tool.script_path).resolve().relative_to(base).parts
            except (ValueError, OSError, RuntimeError):
                continue
            if len(parts) > 1:
                seen.add(parts[0])
                if in_use(tool):
                    used.add(parts[0])
        # Only a repo whose tools were found this run and none of which is in use.
        # One that was not found (outside the root, a probe that failed) is kept.
        gone = {name for name in record
                if self.dirs.get(name, name) in seen and self.dirs.get(name, name) not in used}
        if not gone:
            return
        _write_record(self.identity, record - gone, lambda *_: None)
        self.refresh_trust()

    def _check_existing(self, source: Source, directory: Path) -> Optional[str]:
        """Why a directory that is already there is not the repo the user picked, or None."""
        return existing_refusal(source, directory)

    def fetch(self, name: str) -> Tuple[bool, str]:
        """Clone one listed repo, the user's pick. ``(True, path)`` or ``(False, why)``.

        A directory that is already there is used only when it is the listed repo's
        own checkout (see :meth:`_check_existing`).
        """
        if name in self.fetched:        # picked earlier in this session
            return True, self.fetched[name]
        source = self.available.get(name)
        if source is None:
            return False, f"{name}: not in the listing"
        lines: List[str] = []
        # Check the directory the resolver will use: the pinned path if it exists,
        # else <root>/<name>. A pin to a missing path must not skip the check.
        candidates = [Path(source.path)] if source.path else []
        target = _target_for(name, self.root)
        if target is not None:
            candidates.append(target)
        existing = next((c for c in candidates if c.is_dir()), None)
        if existing is not None and not _is_trusted(source, self.trusted, self.root):
            why = self._check_existing(source, existing)
            if why:
                return False, f"{name}: refused ({why})"
        resolved = resolve_sources([dataclasses.replace(source, listed=False)], self.root,
                                   log=lines.append)
        if not resolved:
            return False, "\n".join(lines) or f"{name}: not cloned"
        self.trusted.add(name)
        marks = {name}
        if resolved[0].parent == self.root.resolve():
            marks.add(resolved[0].name)
            self.dirs[name] = resolved[0].name
        _write_record(self.identity, _read_record(self.identity) | marks, lines.append)
        self.available.pop(name, None)
        if str(resolved[0]) not in self.roots:
            self.roots.append(str(resolved[0]))
        self.fetched[name] = str(resolved[0])
        return True, str(resolved[0])


# --- the convenience wrapper ------------------------------------------------

def _take_root(argv: List[str]):
    """Pull ``--root DIR`` out of ``argv``. The engine owns every other flag."""
    rest, root = [], None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--root" and i + 1 < len(argv):
            root = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--root="):
            root = arg[len("--root="):]
            i += 1
            continue
        rest.append(arg)
        i += 1
    return rest, root


def default_root(name: str = "tools") -> str:
    """The suggested install location: ``<current directory>/<name>``.

    Absolute, because the user is shown this string and has to recognise where
    it points. It is only ever a suggestion: what the user types in the dialog
    or on stdin wins, and ``--root`` wins over both.
    """
    return str(Path.cwd().joinpath(name).absolute())


# Flags that mean nobody is watching the screen, so nothing may block on input.
HEADLESS_FLAGS = ("--list", "--check", "--apply")


def _is_search(argv: Sequence[str]) -> bool:
    """``--search`` or ``--mcp``: a run that only reads."""
    return any(arg in ("--search", "--mcp") or arg.startswith("--search=") for arg in argv)


def _is_headless(argv: Sequence[str]) -> bool:
    return (_is_search(argv)
            or any(arg in HEADLESS_FLAGS or arg.startswith("--apply=") for arg in argv))


def _wants_gui(argv: Sequence[str]) -> bool:
    """True when the tkinter window is the screen this run will open."""
    from . import tui_installer  # noqa: PLC0415 — pulls in the engine, keep it lazy
    from .gui_installer import _HAVE_TK  # noqa: PLC0415
    return not tui_installer.prefer_tui(force_tui="--tui" in argv,
                                        force_gui="--gui" in argv,
                                        have_tk=_HAVE_TK)


def _ask_root_gui(default: str) -> Optional[str]:
    """A small window asking where the tools go. None when the user cancels."""
    import tkinter as tk  # noqa: PLC0415
    from tkinter import filedialog  # noqa: PLC0415

    win = tk.Tk()
    win.title("Install location")
    chosen: List[str] = []
    value = tk.StringVar(value=default)

    tk.Label(win, text="Where should the tools be installed?",
             font=("", 12, "bold")).pack(anchor="w", padx=16, pady=(16, 6))
    tk.Label(win, text="The folder is created if it does not exist.",
             justify="left").pack(anchor="w", padx=16)

    row = tk.Frame(win)
    row.pack(fill="x", padx=16, pady=12)
    entry = tk.Entry(row, textvariable=value, width=54)
    entry.pack(side="left", fill="x", expand=True)

    def browse():
        picked = filedialog.askdirectory(parent=win, title="Install location",
                                         initialdir=os.path.dirname(value.get()) or "/")
        if picked:
            value.set(str(Path(picked).absolute()))

    tk.Button(row, text="Browse…", command=browse).pack(side="left", padx=(8, 0))

    buttons = tk.Frame(win)
    buttons.pack(fill="x", padx=16, pady=(0, 16))

    def ok(*_):
        text = value.get().strip()
        if text:
            chosen.append(text)
        win.destroy()

    tk.Button(buttons, text="OK", command=ok, width=10).pack(side="right")
    tk.Button(buttons, text="Cancel", command=win.destroy, width=10).pack(side="right", padx=8)
    win.bind("<Return>", ok)
    win.protocol("WM_DELETE_WINDOW", win.destroy)
    entry.focus_set()
    entry.icursor("end")
    win.mainloop()
    return chosen[0] if chosen else None


def _ask_root_stdin(default: str) -> Optional[str]:
    """One line on stdin, before any curses screen opens. None on Ctrl-D."""
    try:
        answer = input(f"Where should the tools be installed? [{default}] ")
    except EOFError:
        return None
    return answer.strip() or default


def _resolve_root(config_path: Path, root_arg: Optional[str], argv: Sequence[str],
                  default_root_name: str, log: Callable = print) -> str:
    """Settle the clone root: the flag, the local file, the user, the default.

    Asks only when the first two miss. The tkinter dialog is used when this run
    opens the tkinter window, the stdin prompt when it opens the text screen on
    a terminal. A headless run (``--list``, ``--apply``, ``--check``, or a text
    screen without a terminal) never asks: it takes the default and says so.
    """
    if root_arg:
        return str(Path(os.path.expanduser(root_arg)).absolute())
    stored = local_root(config_path)
    if stored:
        return stored

    default = default_root(default_root_name)
    if "--mcp" in argv:   # started in any directory, so a default would be a wrong guess
        print("no tools directory chosen yet; pass --root DIR", file=sys.stderr)
        raise SystemExit(2)
    if _is_headless(argv):
        log(f"root: {default} (pass --root to change)")
        return default

    if _wants_gui(argv):
        answer = _ask_root_gui(default)
    elif sys.stdin is not None and sys.stdin.isatty():
        answer = _ask_root_stdin(default)
    else:
        log(f"root: {default} (pass --root to change)")
        return default

    if answer is None:
        print("No install location chosen, nothing was installed.")
        raise SystemExit(0)
    chosen = str(Path(os.path.expanduser(answer)).absolute())
    save_local_root(config_path, chosen, log=log)
    return chosen


def run_installer(config_path, argv=None, default_root_name: str = "tools", **run_kwargs):
    """Read a sources file, wire the engine to it, and run the installer.

    ``--root DIR`` is taken from ``argv`` (``sys.argv[1:]`` by default) and the
    rest is left to the engine, so ``--list``, ``--search``, ``--mcp``,
    ``--apply``, ``--skill-target``, ``--check``, ``--tui`` and ``--gui`` keep
    working. ``--refresh`` stays the engine's flag: it reaches the pre-discovery
    hook, which then pulls every clone.

    The root is ``--root`` if given, else the ``root`` of
    ``installer.local.toml``, else the user's answer to a question, else — on a
    headless run only — ``<current directory>/<default_root_name>``. The answer
    is written into ``installer.local.toml``, so the question is asked once.
    The root directory is created if it does not exist. The pre-discovery hook
    clones the sources the config file names and pulls with ``--refresh``; the
    engine skips it on the ``--check`` path, so that check stays network-free
    and sees whatever is already on disk. It never clones a repo from an org
    listing: that is an "available" row (``repos``) until the user picks it.

    ``--search`` and ``--mcp`` only read: they create no root directory and
    write no answer. ``--mcp`` also needs a root that is already known (``--root``
    or the local file) and exits with status 2 without one.

    An ``org`` entry in the sources file is expanded into one source per
    topic-tagged repo before resolution, using the identity's cache directory
    for the listing. That expansion is the only network call this module makes
    besides git, it happens only when such an entry exists, and on the
    ``--check`` path it reads the cache instead of GitHub.

    ``default_root_name`` is the folder name the suggestion ends in, so an
    organisation's installer can suggest ``<cwd>/WW3-tools`` rather than
    ``<cwd>/tools``.

    Every other keyword goes to :func:`cli_tools_kit.gui_installer.run`.
    ``discovery_roots``, ``pre_discovery``, ``upgrade_repos`` and ``repos`` are this function's to set.
    ``prune`` reaches the walker that way, so a wrapper can name directories
    its repos keep that hold no tools.
    """
    for reserved in ("discovery_roots", "pre_discovery", "upgrade_repos", "repos"):
        if reserved in run_kwargs:
            raise TypeError(f"run_installer sets {reserved} itself")

    config_path = Path(config_path).absolute()
    if argv is None:
        from . import state  # noqa: PLC0415 — keeps the import graph flat
        state.LAUNCH_ARGV = list(sys.argv)   # an upgrade restarts with --root intact
    argv = list(sys.argv[1:] if argv is None else argv)
    argv, root_arg = _take_root(argv)
    sys.argv = [sys.argv[0]] + argv

    if "--mcp" in argv:
        from .mcp_catalog import claim_stdio  # noqa: PLC0415 — before the first print
        claim_stdio()
    # A search's stdout is its answer: what is said on the way goes to stderr.
    aside = (contextlib.redirect_stdout(sys.stderr) if _is_search(argv)
             else contextlib.nullcontext())
    with aside:
        root = _resolve_root(config_path, root_arg, argv, default_root_name)
        if not _is_search(argv):   # a search creates nothing, wherever it is started
            try:
                os.makedirs(root, exist_ok=True)
            except OSError as exc:
                print(f"{root}: not created ({exc})")
        sources = load_sources(config_path)
    from .identity import LEGACY_IDENTITY  # noqa: PLC0415 — keeps the import graph flat
    identity = run_kwargs.get("identity") or LEGACY_IDENTITY
    cache_dir = identity.cache_path

    # The engine reads DISCOVERY_ROOTS after the hook has run, so the hook fills
    # this list in place with what it resolved. It is pre-filled with what is on
    # disk already, for the --check path that never calls the hook — which is
    # why the expansion here is the network-free one.
    #
    # A listed repo is cloned and run only after the user picks it (the row
    # `repos` offers). Until then it is only a row built from the listing.
    quiet = lambda *_: None  # noqa: E731
    pullable: List[Tuple[str, str]] = []
    repos = _Repos(identity, root)
    repos.config = config_path
    repos.boundaries = repo_boundaries(sources, root)
    said: set = set()

    def resolve(refresh: bool, clone: bool, log: Callable):
        repos.refresh_trust()
        expanded = expand_org_sources(sources, refresh=refresh, cache_dir=cache_dir,
                                      root=root, clone=clone, log=log,
                                      trusted=repos.trusted)
        ready, available = split_available(expanded, repos.trusted, root, log)
        repos.available = {source.name: source for source in available}
        repos.dirs = {source.name: Path(source.path).name for source in (*ready, *available)
                      if source.path}
        found: List[Tuple[str, str]] = []
        # A refusal is said on stderr even on the quiet start-up pass, once.
        def say(line: str) -> None:
            if "refused (" in line:
                if line not in said:
                    said.add(line)
                    print(line, file=sys.stderr)
            else:
                log(line)
        paths = resolve_sources(ready, root, refresh=refresh, clone=clone, log=say,
                                pullable=found, trusted=repos.trusted)
        return [str(p) for p in paths], found

    roots = repos.roots

    def reload():
        roots[:], pullable[:] = resolve(False, False, quiet)

    reload()
    repos.reload = reload

    def pre_discovery(refresh):
        roots[:], pullable[:] = resolve(refresh, True, print)

    from . import gui_installer  # noqa: PLC0415 — imports tkinter, keep it lazy
    run_kwargs.setdefault("root_dir", root)
    return gui_installer.run(discovery_roots=roots, pre_discovery=pre_discovery,
                             upgrade_repos=pullable, repos=repos, **run_kwargs)
