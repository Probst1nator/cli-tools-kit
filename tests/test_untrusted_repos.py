"""Repos the user has not installed from are not run by the installer.

The login ``--check`` runs unattended. It must not start ``--advertise`` of a
clone nobody installed from, and without a listing cache it must not take every
directory under the root. "Installed from" is read from the shortcut and alias
files on the host, never by running a tool.
"""

from __future__ import annotations

import json
from pathlib import Path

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
    """What an installed CLI tool leaves: one line in the identity's alias file."""
    import sys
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
