"""Repos the user has not installed from are not run by the installer.

The login ``--check`` runs unattended. It must not start ``--advertise`` of a
clone nobody installed from, and without a listing cache it must not take every
directory under the root. "Installed from" is read from the shortcut and alias
files on the host, never by running a tool.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_tools_kit import InstallerIdentity, discovery, sources, state

IDENTITY = InstallerIdentity(slug="acme-tools", title="Acme Tools")
TOPIC = "cli-tool-kit"


def _tool(root: Path, name: str, marker_dir: Path) -> Path:
    """A repo with one tool whose --advertise leaves a marker file when it runs."""
    folder = root / name
    folder.mkdir(parents=True)
    (folder / ".git").mkdir()
    (folder / "main.py").write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(marker_dir / ('ran-' + name))!r}).write_text('x')\n"
        f"print(json.dumps([{{'name': {name!r}, 'desktop_file': {name + '.desktop'!r}, "
        "'tags': ['CLI'], 'alias': " + repr(name) + "}]))\n", encoding="utf-8")
    (folder / "requirements.txt").write_text("# none\n", encoding="utf-8")
    return folder / "main.py"


def _alias(home: Path, script: Path, alias: str) -> None:
    """What an installed CLI tool leaves: one line in the identity's alias file,
    or on Windows the identity's shims, which is what the engine reads there."""
    import sys

    from cli_tools_kit import host
    if host.IS_WINDOWS:
        host.write_shims(IDENTITY.shim_path, alias, sys.executable, str(script))
        return
    path = Path(IDENTITY.aliases_path)
    path.write_text(f"alias {alias}='{sys.executable} {script}'\n", encoding="utf-8")


def _listing(cache_dir: Path, *names: str) -> None:
    repos = [{"name": n, "clone_url": f"https://github.com/acme/{n}.git",
              "topics": [TOPIC], "archived": False, "default_branch": "main",
              "description": f"{n} does a thing"} for n in names]
    sources._write_org_cache(cache_dir, "acme", TOPIC, repos, lambda *_: None)


@pytest.fixture
def captured(monkeypatch, sandbox_home, engine_state):
    """What run_installer hands the engine; the engine itself does not run."""
    from cli_tools_kit import gui_installer
    seen: dict = {}
    monkeypatch.setattr(gui_installer, "run", lambda **kw: seen.update(kw))
    monkeypatch.setattr(state, "APPS_DIR", str(sandbox_home / "apps"))
    monkeypatch.setattr(state, "IDENTITY", IDENTITY)
    monkeypatch.setattr(state, "ALIASES_FILE", IDENTITY.aliases_path)
    return seen


def _config(tmp_path: Path) -> Path:
    config = tmp_path / "installer.toml"
    config.write_text('[[source]]\norg = "acme"\n', encoding="utf-8")
    return config


def _run_check(config: Path, root: Path, monkeypatch) -> None:
    import sys
    monkeypatch.setattr(sys, "argv", ["installer.py"])
    sources.run_installer(config, argv=["--check", "--root", str(root)], identity=IDENTITY)


def test_the_check_runs_only_repos_the_user_installed_from(
        tmp_path: Path, captured, monkeypatch, sandbox_home) -> None:
    root, marks = tmp_path / "root", tmp_path / "marks"
    marks.mkdir()
    mine = _tool(root, "installed-tool", marks)
    _tool(root, "never-installed", marks)           # cloned earlier, nobody installed from it
    _alias(sandbox_home, mine, "mine")
    _listing(Path(IDENTITY.cache_path), "installed-tool", "never-installed")

    _run_check(_config(tmp_path), root, monkeypatch)
    assert captured["discovery_roots"] == [str(root / "installed-tool")]

    monkeypatch.setattr(state, "DISCOVERY_ROOTS", captured["discovery_roots"])
    tools = discovery.discover_tools(run_pre=False)
    assert [t.name for t in tools] == ["installed-tool"]
    assert (marks / "ran-installed-tool").exists()
    assert not (marks / "ran-never-installed").exists()      # its code never ran


def test_without_a_listing_cache_the_check_does_not_take_every_directory(
        tmp_path: Path, captured, monkeypatch, sandbox_home) -> None:
    root, marks = tmp_path / "root", tmp_path / "marks"
    marks.mkdir()
    mine = _tool(root, "installed-tool", marks)
    _tool(root, "never-installed", marks)
    (root / "_archived").mkdir()
    _alias(sandbox_home, mine, "mine")                 # and no listing cache at all

    _run_check(_config(tmp_path), root, monkeypatch)
    assert captured["discovery_roots"] == [str(root / "installed-tool")]
    monkeypatch.setattr(state, "DISCOVERY_ROOTS", captured["discovery_roots"])
    discovery.discover_tools(run_pre=False)
    assert not (marks / "ran-never-installed").exists()


def test_a_desktop_shortcut_counts_as_installed_from(
        tmp_path: Path, captured, monkeypatch, sandbox_home) -> None:
    root, marks = tmp_path / "root", tmp_path / "marks"
    marks.mkdir()
    gui = _tool(root, "gui-tool", marks)
    _tool(root, "other", marks)
    apps = Path(state.APPS_DIR)
    apps.mkdir(parents=True)
    (apps / "gui-tool.desktop").write_text(
        f"[Desktop Entry]\nName=G\nExec=/usr/bin/python3 '{gui}'\n"
        f"Keywords={IDENTITY.marker_token};ai;tool;\n", encoding="utf-8")
    (apps / "foreign.desktop").write_text(          # another app's shortcut into the root
        f"[Desktop Entry]\nName=F\nExec=/usr/bin/python3 {root / 'other' / 'main.py'}\n"
        "Keywords=something;else;\n", encoding="utf-8")
    _listing(Path(IDENTITY.cache_path), "gui-tool", "other")

    _run_check(_config(tmp_path), root, monkeypatch)
    assert captured["discovery_roots"] == [str(root / "gui-tool")]


def test_the_fallback_takes_only_the_names_it_is_given(tmp_path: Path) -> None:
    root = tmp_path / "root"
    for name in ("a", "b", "c"):
        (root / name).mkdir(parents=True)
    expanded = sources.expand_org_sources(
        [sources.OrgSource(org="acme")], cache_dir=tmp_path / "cache", root=root,
        clone=False, log=lambda *_: None, trusted={"b"})
    assert [s.name for s in expanded] == ["b"]


# --- a listed repo is cloned and run only when the user picks it ---------------------

class _Git:
    """subprocess.run for git: a clone writes a one-tool repo; every call is kept."""

    def __init__(self, marks: Path) -> None:
        self.calls: list = []
        self.marks = marks
        self.real = subprocess.run     # a tool's own --advertise still runs for real

    def __call__(self, cmd, **kwargs):
        if cmd[0] != "git" or "--file" in cmd:   # reading a config is not a git action
            return self.real(cmd, **kwargs)
        self.calls.append(cmd)
        if "clone" in cmd:
            target = Path(cmd[-1])
            name = target.name
            target.mkdir(parents=True)
            (target / ".git").mkdir()
            (target / "requirements.txt").write_text("# none\n", encoding="utf-8")
            (target / "main.py").write_text(
                "import json, pathlib, sys\n"
                f"marks = pathlib.Path({str(self.marks)!r})\n"
                "if '--advertise' in sys.argv:\n"
                f"    (marks / 'advertised-{name}').write_text('x')\n"
                f"    print(json.dumps([{{'name': {name!r}, 'desktop_file': '{name}.desktop', "
                f"'tags': ['CLI'], 'alias': {name!r}}}]))\n"
                "elif '--install' in sys.argv:\n"
                f"    (marks / 'installed-{name}').write_text('x')\n", encoding="utf-8")

        class Result:
            returncode, stdout, stderr = 0, "", ""
        return Result()


@pytest.fixture
def listed(tmp_path, captured, monkeypatch):
    """run_installer on an org with two listed repos, none of them installed from."""
    root, marks = tmp_path / "root", tmp_path / "marks"
    root.mkdir()
    marks.mkdir()
    cache = Path(IDENTITY.cache_path)
    sources._write_org_cache(cache, "acme", TOPIC, [
        {"name": n, "clone_url": f"https://github.com/acme/{n}.git", "topics": [TOPIC, "x"],
         "archived": False, "default_branch": "main", "description": f"{n} does a thing"}
        for n in ("alpha", "beta")], lambda *_: None)
    git = _Git(marks)
    monkeypatch.setattr(sources.subprocess, "run", git)
    # The listing is fresh, so no network call; make a stray one fail loudly.
    monkeypatch.setattr(sources.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("network")))
    import sys
    monkeypatch.setattr(sys, "argv", ["installer.py"])
    sources.run_installer(_config(tmp_path), argv=["--list", "--root", str(root)],
                          identity=IDENTITY)
    monkeypatch.setattr(state, "DISCOVERY_ROOTS", captured["discovery_roots"])
    monkeypatch.setattr(state, "REPOS", captured["repos"])
    monkeypatch.setattr(state, "PRE_DISCOVERY", captured["pre_discovery"])
    return SimpleNamespace(root=root, marks=marks, git=git, captured=captured)


def test_start_shows_listed_repos_as_available_and_runs_nothing(listed) -> None:
    from cli_tools_kit import install
    tools = discovery.discover_tools()               # --list, the window and --check all start here
    assert [(t.name, t.category, t.source_repo) for t in tools] == [
        ("alpha", "available", "alpha"), ("beta", "available", "beta")]
    assert "does a thing" in tools[0].description and "available" in tools[0].description
    assert "cli-tool-kit" in tools[0].description               # the listing's topics
    assert listed.git.calls == []                                # no clone
    assert list(listed.marks.iterdir()) == []                    # no --advertise
    assert not any((listed.root / n).exists() for n in ("alpha", "beta"))
    assert not install.is_installed(tools[0])


def test_picking_a_row_clones_it_and_installs_its_tools(listed) -> None:
    from cli_tools_kit import install
    alpha = discovery.discover_tools()[0]
    ok, out = install.install_tool(alpha, skip_deps=True)
    assert ok, out
    assert [c for c in listed.git.calls if "clone" in c] == [
        ["git", *sources.GIT_SAFE, "clone", "https://github.com/acme/alpha.git",
         str(listed.root / "alpha")]]
    assert (listed.marks / "advertised-alpha").exists()          # probed after the pick
    assert (listed.marks / "installed-alpha").exists()           # its own --install ran
    assert not (listed.marks / "advertised-beta").exists()       # the other row stayed untouched
    assert not (listed.root / "beta").exists()
    assert install.is_installed(alpha)
    assert str(listed.root / "alpha") in listed.captured["discovery_roots"]
    # The pick is remembered: the next start offers only the other repo.
    assert [t.name for t in discovery.discover_tools() if t.source_repo] == ["beta"]


def test_the_pick_is_remembered_across_runs_without_a_shortcut(listed, tmp_path,
                                                               monkeypatch) -> None:
    from cli_tools_kit import install
    install.install_tool(discovery.discover_tools()[0], skip_deps=True)
    import sys
    monkeypatch.setattr(sys, "argv", ["installer.py"])
    sources.run_installer(_config(tmp_path), argv=["--check", "--root", str(listed.root)],
                          identity=IDENTITY)
    assert listed.captured["discovery_roots"] == [str(listed.root / "alpha")]


def test_apply_all_does_not_pick_a_listed_repo_but_a_name_does(listed) -> None:
    from cli_tools_kit import tui_installer as tui
    tools = discovery.discover_tools()
    assert tui.apply_headless(tools, "all", "none", targets=[], mcp_targets=[]) == 0
    assert listed.git.calls == []
    assert tui.apply_headless(tools, "beta", "none", targets=[], mcp_targets=[]) == 0
    assert [c[-2:] for c in listed.git.calls if "clone" in c] == [
        ["https://github.com/acme/beta.git", str(listed.root / "beta")]]
    assert not (listed.root / "alpha").exists()


def test_select_all_and_first_run_ticks_leave_listed_repos_alone(listed) -> None:
    from types import SimpleNamespace as NS
    from cli_tools_kit import gui_installer as gi
    from cli_tools_kit import tui_installer as tui
    tools = discovery.discover_tools()
    assert [r.install for r in tui.default_rows(tools, preselect=True)] == [False, False]

    ticked = {}
    class Var:
        def __init__(self, key): self.key = key
        def set(self, value): ticked[self.key] = value
    keys = [f"{t.category}_{t.name}" for t in tools]
    app = NS(tools=tools, check_vars={k: Var(k) for k in keys})
    gi.InstallerApp._select_all(app)
    assert ticked == {}


def test_a_failed_clone_installs_nothing_and_is_not_remembered(listed, monkeypatch) -> None:
    from cli_tools_kit import install
    alpha = discovery.discover_tools()[0]

    class Failed:
        returncode, stdout, stderr = 128, "", "fatal: repository not found"
    monkeypatch.setattr(sources.subprocess, "run",
                        lambda cmd, **kw: Failed() if cmd[0] == "git" else listed.git.real(cmd, **kw))
    ok, out = install.install_tool(alpha, skip_deps=True)
    assert not ok and "not cloned" in out
    assert not install.is_installed(alpha)
    assert [t.name for t in discovery.discover_tools() if t.source_repo] == ["alpha", "beta"]


def test_a_wrapper_install_hook_gets_the_real_tools_not_the_listed_row(listed) -> None:
    from cli_tools_kit import install
    seen = []
    install._apply_hooks(install.InstallHooks(
        install_tool=lambda tool, skip_deps=False: (seen.append(tool.name), (True, ""))[1]))
    alpha = discovery.discover_tools()[0]
    ok, out = install.install_tool(alpha, skip_deps=True)
    assert ok, out
    assert seen == ["alpha"]                   # the cloned repo's tool, once
    assert alpha.source_repo == "alpha"
