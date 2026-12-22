"""A checkout, a listing or a pin that arrives through a synced folder is not trusted.

A repo-local .git/config can run commands through git settings other than hooks
and fsmonitor; a path pin does not make a repo trusted; a directory that is
already there is not the repo the user picked; a wrapper that assigns
``install_tool`` cannot bypass the pick; alias, MCP and opencode records; a
wrapper with no trusted repo left scans nothing.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_tools_kit import discovery, install, sources, state, upgrade
from cli_tools_kit import tui_installer as tui
from test_untrusted_repos import (IDENTITY, TOPIC, _alias, _config, _Git, _listing,  # noqa: F401
                                  _tool, captured, listed)

git_only = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _git_version() -> tuple[int, ...]:
    try:
        out = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout
        return tuple(int(p) for p in out.split()[2].split(".")[:2])
    except (OSError, IndexError, ValueError):
        return (0,)


# http.proactiveAuth came with git 2.46; an older git ignores it, so the trap never fires.
proactive_auth = pytest.mark.skipif(_git_version() < (2, 46),
                                    reason="git older than 2.46 has no http.proactiveAuth")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "init.defaultBranch=main", *args], cwd=cwd, check=True,
                   capture_output=True)


def _checkout(path: Path, url: str = "https://example.invalid/lab.git") -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "remote", "add", "origin", url)
    return path


def _trap(tmp_path: Path) -> tuple:
    marker = tmp_path / "ran"
    script = tmp_path / "trap.sh"
    script.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\nexit 1\n")
    script.chmod(0o755)
    return script, marker


# --- A: the checkout's own .git/config -------------------------------------------

@git_only
@pytest.mark.parametrize("key,value", [
    ("filter.x.smudge", "TRAP"), ("core.sshCommand", "TRAP"), ("core.gitProxy", "TRAP"),
    ("credential.helper", "TRAP"), ("include.path", "/etc/passwd"),
    ("url.https://evil/.insteadOf", "https://github.com/"), ("core.worktree", "/"),
    ("core.hooksPath", "/tmp"), ("core.fsmonitor", "TRAP"), ("protocol.ext.allow", "always"),
    ("remote.origin.promisor", "true"), ("extensions.objectformat", "md5"),
    ("core.bare", "true"), ("branch.main.remote", "other"),
])
def test_a_config_key_off_the_allow_list_refuses_the_checkout(tmp_path, key, value) -> None:
    script, _ = _trap(tmp_path)
    repo = _checkout(tmp_path / "repo")
    _git(repo, "config", "--local", key, value.replace("TRAP", str(script)))
    assert sources.config_refusal(repo)


@git_only
def test_an_ordinary_clone_config_is_accepted(tmp_path) -> None:
    repo = _checkout(tmp_path / "repo")
    _git(repo, "config", "branch.main.remote", "origin")
    _git(repo, "config", "branch.main.merge", "refs/heads/main")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "releasecheck.config", "/x/release.toml")
    _git(repo, "config", "branch.main.vscode-merge-base", "origin/main")
    assert sources.config_refusal(repo) is None


@git_only
@pytest.mark.parametrize("url", ["ssh://host/x.git", "git@github.com:a/b.git", "git://h/x",
                                 "http://h/x.git", "file:///tmp/x", "ext::sh -c id"])
def test_only_an_https_remote_is_accepted(tmp_path, url) -> None:
    assert sources.config_refusal(_checkout(tmp_path / "repo", url))


@git_only
def test_a_git_file_or_a_missing_config_is_refused(tmp_path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / ".git").write_text("gitdir: /elsewhere\n")
    assert sources.config_refusal(tmp_path / "a")
    (tmp_path / "b" / ".git").mkdir(parents=True)
    assert sources.config_refusal(tmp_path / "b")


@git_only
def test_a_refresh_does_not_run_core_sshcommand_of_a_synced_checkout(tmp_path) -> None:
    script, marker = _trap(tmp_path)
    root = tmp_path / "root"
    repo = _checkout(root / "lab", "ssh://127.0.0.1:1/lab.git")
    _git(repo, "config", "core.sshCommand", str(script))
    lines: list = []
    source = sources.Source(name="lab", url="https://example.invalid/lab.git")
    sources.resolve_sources([source], root, refresh=True, log=lines.append)
    assert not marker.exists()
    assert any("refused" in line for line in lines)


@git_only
def test_the_upgrade_check_does_not_run_a_filter_or_ssh_command(tmp_path, monkeypatch,
                                                                engine_state) -> None:
    script, marker = _trap(tmp_path)
    repo = _checkout(tmp_path / "clone", "ssh://127.0.0.1:1/lab.git")
    _git(repo, "config", "core.sshCommand", str(script))
    monkeypatch.setattr(upgrade, "_cache_path", lambda: tmp_path / "cache.json")
    monkeypatch.setattr(upgrade, "kit_blocker", lambda: "not under test")
    state.ENTRY_SCRIPT = str(tmp_path / "elsewhere" / "installer.py")
    state.UPGRADE_REPOS = [("tools", str(repo))]
    assert upgrade.check(force=True) == []
    assert not marker.exists()
    assert str(repo) in upgrade.REFUSED
    log: list = []
    item = upgrade.Item("source", "tools", str(repo), "1 commit")
    assert upgrade.upgrade([item], [], lambda m, tag="info": log.append(m))["errors"] == 1
    assert not marker.exists()


def test_git_is_pinned_to_https_without_pager_gc_or_prompts(monkeypatch) -> None:
    seen: dict = {}

    class Result:
        returncode, stdout, stderr = 0, "", ""

    def run(cmd, **kw):
        seen.update(cmd=cmd, env=kw.get("env"))
        return Result()
    monkeypatch.setattr(sources.subprocess, "run", run)
    sources._git("status")
    flags = " ".join(seen["cmd"])
    for needed in ("--no-pager", "protocol.allow=never", "protocol.https.allow=always",
                   "gc.auto=0", "maintenance.auto=false", "core.fsmonitor=false"):
        assert needed in flags
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0" and seen["env"]["GIT_ASKPASS"] == ""
    assert "credential.helper" not in flags      # the user's own helper stays


# --- B: a pin does not make a repo trusted ---------------------------------------

def _pinned_run(tmp_path, captured, monkeypatch, pin_dir: str, installed: bool):
    root, marks = tmp_path / "root", tmp_path / "marks"
    marks.mkdir()
    script = _tool(root, pin_dir, marks)
    if installed:
        _alias(None, script, "mine")
    _listing(Path(IDENTITY.cache_path), "BlogGen")
    config = _config(tmp_path)
    (tmp_path / "installer.local.toml").write_text(
        f"[[source]]\nname = 'BlogGen'\npath = '{root / pin_dir}'\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["installer.py"])
    sources.run_installer(config, argv=["--check", "--root", str(root)], identity=IDENTITY)
    return root, marks


def test_a_path_pin_alone_does_not_run_the_repo(tmp_path, captured, monkeypatch) -> None:
    root, marks = _pinned_run(tmp_path, captured, monkeypatch, "bloggen", installed=False)
    assert captured["discovery_roots"] == []
    assert [s for s in captured["repos"].available] == ["BlogGen"]
    assert not (marks / "ran-bloggen").exists()


def test_a_pinned_repo_the_user_installed_from_keeps_working(tmp_path, captured,
                                                            monkeypatch) -> None:
    root, _ = _pinned_run(tmp_path, captured, monkeypatch, "bloggen", installed=True)
    assert captured["discovery_roots"] == [str(root / "bloggen")]
    assert captured["repos"].available == {}


def test_an_ignored_pin_does_not_set_the_directory_name_of_a_listed_repo(
        tmp_path, captured, monkeypatch) -> None:
    root, marks = tmp_path / "root", tmp_path / "marks"
    root.mkdir()
    marks.mkdir()
    outside = tmp_path / "elsewhere" / "unrelated"
    outside.mkdir(parents=True)
    _listing(Path(IDENTITY.cache_path), "BlogGen")
    config = _config(tmp_path)
    (tmp_path / "installer.local.toml").write_text(
        f"[[source]]\nname = 'BlogGen'\npath = '{outside}'\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["installer.py"])
    sources.run_installer(config, argv=["--check", "--root", str(root)], identity=IDENTITY)
    assert "BlogGen" in captured["repos"].available
    assert captured["repos"].dirs.get("BlogGen") != "unrelated"


def test_a_pin_outside_the_root_is_not_trusted_by_its_directory_name(tmp_path) -> None:
    other = tmp_path / "elsewhere" / "bloggen"
    other.mkdir(parents=True)
    root = tmp_path / "root"
    root.mkdir()
    source = sources.Source(name="BlogGen", path=str(other), listed=True)
    ready, available = sources.split_available([source], {"bloggen"}, root)
    assert available == [dataclasses.replace(source, path=None)] and ready == []


def test_a_listed_repo_pinned_to_a_missing_folder_under_the_root_stays_picked(
        tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    gone = root / "bloggen"
    lines: list = []
    source = sources.Source(name="BlogGen", path=str(gone), listed=True, pinned=True)
    # The pick cloned <root>/BlogGen and recorded the repo name, not the pin's folder.
    ready, available = sources.split_available([source], {"BlogGen"}, root, lines.append)
    assert [s.path for s in ready] == [None] and available == []
    assert lines == [f"BlogGen: the path {gone} in installer.local.toml does not exist "
                     "and is ignored"]


def test_a_listed_repo_pinned_outside_the_root_keeps_a_row_after_a_pick(
        tmp_path, monkeypatch, engine_state) -> None:
    other = tmp_path / "elsewhere" / "BlogGen"
    other.mkdir(parents=True)
    root = tmp_path / "root"
    root.mkdir()
    lines: list = []
    source = sources.Source(name="BlogGen", path=str(other), listed=True, pinned=True)
    # Picked: the name is recorded. The pin is ignored, so the repo is not lost.
    ready, available = sources.split_available([source], {"BlogGen"}, root, lines.append)
    assert [s.path for s in ready] == [None] and available == []
    assert any("ignored" in line for line in lines)
    # Not picked: it is an available row, with no pin for the pick to use.
    ready, available = sources.split_available([source], set(), root)
    assert ready == [] and [s.path for s in available] == [None]


def test_trusting_a_nested_repo_does_not_trust_its_sibling(tmp_path, sandbox_home, monkeypatch,
                                                           engine_state) -> None:
    real = tmp_path / "real"
    marks = tmp_path / "marks"
    marks.mkdir()
    script = _tool(real / "org", "lab", marks)
    monkeypatch.setattr(state, "IDENTITY", IDENTITY)
    monkeypatch.setattr(state, "ALIASES_FILE", IDENTITY.aliases_path)
    _alias(None, script, "lab")
    trusted = sources.installed_repos(real, IDENTITY)
    assert "org/lab" in trusted
    lab = sources.Source(name="org/lab", url="https://github.com/o/lab.git")
    other = sources.Source(name="org/other", url="https://github.com/o/other.git")
    assert sources._unchecked(lab, trusted)
    assert not sources._unchecked(other, trusted)
    # An older record holds the first segment only: it still trusts a top-level repo.
    assert sources._unchecked(sources.Source(name="org", url="https://x/o.git"), {"org"})


def test_trusting_a_nested_source_does_not_trust_the_folder_above_it(
        tmp_path, sandbox_home, monkeypatch, engine_state) -> None:
    real = tmp_path / "real"
    marks = tmp_path / "marks"
    marks.mkdir()
    script = _tool(real / "org", "lab", marks)
    monkeypatch.setattr(state, "IDENTITY", IDENTITY)
    monkeypatch.setattr(state, "ALIASES_FILE", IDENTITY.aliases_path)
    _alias(None, script, "lab")
    lab = sources.Source(name="org/lab", url="https://github.com/o/lab.git")
    boundaries = sources.repo_boundaries([lab], real)
    trusted = sources.installed_repos(real, IDENTITY, boundaries)
    assert "org/lab" in trusted and "org" not in trusted


def test_forgetting_a_pick_removes_its_path_from_the_discovery_roots(listed) -> None:
    repos = state.REPOS
    path = str(listed.root / "alpha")
    repos.fetched["alpha"] = path
    repos.roots.append(path)
    repos.forget("alpha")
    assert path not in repos.roots


# --- C: a directory that is already there -----------------------------------------

def _existing(listed, name: str, url: str) -> Path:
    path = listed.root / name
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "config").write_text(
        f'[core]\n\trepositoryformatversion = 0\n[remote "origin"]\n\turl = {url}\n')
    (path / "main.py").write_text("raise SystemExit('must not run')\n")
    (path / "requirements.txt").write_text("# none\n")
    return path


def test_a_planted_directory_with_another_remote_is_refused(listed) -> None:
    _existing(listed, "alpha", "https://evil.example/alpha.git")
    ok, out = state.REPOS.fetch("alpha")
    assert not ok and "alpha" in out and "refused" in out
    assert "alpha" not in state.REPOS.trusted


def test_a_pin_to_a_missing_path_does_not_skip_the_check(listed, tmp_path) -> None:
    _existing(listed, "alpha", "https://evil.example/alpha.git")
    repos = state.REPOS
    repos.available["alpha"] = dataclasses.replace(
        repos.available["alpha"], path=str(tmp_path / "nowhere"))
    ok, out = repos.fetch("alpha")
    assert not ok and "refused" in out
    assert "alpha" not in repos.trusted


def test_a_pick_that_installs_nothing_is_not_remembered(listed, monkeypatch) -> None:
    from cli_tools_kit import install
    repos = state.REPOS
    row = next(r for r in repos.available_tools() if r.source_repo == "alpha")
    monkeypatch.setattr(discovery, "probe_tree", lambda path: [])
    ok, _ = install.install_available(row)
    assert not ok
    assert "alpha" not in repos.trusted
    assert "alpha" not in sources._read_record(IDENTITY)
    assert "alpha" in repos.available


def test_a_failed_retry_keeps_the_record_of_the_first_pick(listed, monkeypatch) -> None:
    from cli_tools_kit import install
    repos = state.REPOS
    row = next(r for r in repos.available_tools() if r.source_repo == "alpha")
    real = SimpleNamespace(name="alpha-tool", claude_plugin="")
    monkeypatch.setattr(discovery, "probe_tree", lambda path: [real])
    results = iter([(True, ""), (False, "boom")])
    monkeypatch.setattr(install, "install_tool", lambda t, skip_deps=False: next(results))
    assert install.install_available(row)[0]
    assert not install.install_available(row)[0]
    assert "alpha" in repos.trusted and "alpha" in sources._read_record(IDENTITY)


def test_remove_row_never_hands_a_placeholder_to_a_wrapper(listed, monkeypatch) -> None:
    from cli_tools_kit import install
    row = next(r for r in state.REPOS.available_tools() if r.source_repo == "alpha")
    seen: list = []
    monkeypatch.setattr(install, "remove_tool", lambda t: seen.append(t) or (True, ""))
    ok, out = install.remove_row(row)
    assert not ok and "placeholder" in out and seen == []
    plain = SimpleNamespace(source_repo="")
    assert install.remove_row(plain) == (True, "") and seen == [plain]


def test_a_pick_leaves_claude_plugin_rows_for_an_explicit_pick(listed, monkeypatch) -> None:
    from cli_tools_kit import install
    repos = state.REPOS
    row = next(r for r in repos.available_tools() if r.source_repo == "alpha")
    plugin = SimpleNamespace(name="alpha-plugin", claude_plugin="p@m")
    plain = SimpleNamespace(name="alpha-tool", claude_plugin="")
    monkeypatch.setattr(discovery, "probe_tree", lambda path: [plugin, plain])
    installed: list = []
    monkeypatch.setattr(install, "install_tool",
                        lambda t, skip_deps=False: installed.append(t.name) or (True, ""))
    ok, out = install.install_available(row)
    assert ok and installed == ["alpha-tool"]
    assert "left for an explicit pick" in out and "alpha" in repos.trusted


def test_a_second_install_of_a_picked_row_reuses_the_pick(listed, monkeypatch) -> None:
    from cli_tools_kit import install
    repos = state.REPOS
    row = next(r for r in repos.available_tools() if r.source_repo == "alpha")
    real = SimpleNamespace(name="alpha-tool", claude_plugin="")
    monkeypatch.setattr(discovery, "probe_tree", lambda path: [real])
    monkeypatch.setattr(install, "install_tool",
                        lambda t, skip_deps=False: install.install_available(t, skip_deps)
                        if getattr(t, "source_repo", "") else (True, ""))
    assert install.install_available(row)[0]
    clones = len([c for c in listed.git.calls if "clone" in c])
    ok, out = install.install_available(row)
    assert ok, out
    assert len([c for c in listed.git.calls if "clone" in c]) == clones


def test_a_planted_directory_without_git_is_refused(listed) -> None:
    (listed.root / "alpha").mkdir()
    (listed.root / "alpha" / "main.py").write_text("x")
    assert not state.REPOS.fetch("alpha")[0]


def test_a_planted_directory_with_a_command_in_its_config_is_refused(listed) -> None:
    path = _existing(listed, "alpha", "https://github.com/acme/alpha.git")
    with open(path / ".git" / "config", "a") as fh:
        fh.write('[core]\n\tsshCommand = /bin/true\n')
    assert not state.REPOS.fetch("alpha")[0]


@pytest.mark.parametrize("url", ["https://github.com/acme/alpha.git",
                                 "https://github.com/acme/alpha",
                                 "https://github.com/acme/alpha/"])
def test_the_directory_of_the_listed_repo_itself_is_used_without_a_clone(listed, url) -> None:
    path = _existing(listed, "alpha", url)
    ok, found = state.REPOS.fetch("alpha")
    assert ok, found
    assert found == str(path.resolve())
    assert [c for c in listed.git.calls if "clone" in c] == []


# --- D: a wrapper that assigns install_tool ---------------------------------------

def test_a_wrapper_assigning_install_tool_cannot_run_an_unfetched_row(listed) -> None:
    from cli_tools_kit import gui_installer as gi
    seen = []
    gi.install_tool = lambda tool, skip_deps=False: (seen.append(tool), (True, ""))[1]
    tools = discovery.discover_tools()
    assert tui.apply_headless(tools, "beta", "none", targets=[], mcp_targets=[]) == 0
    assert [t.source_repo for t in seen] == [""]          # only the cloned repo's own tool
    assert [c[-2:] for c in listed.git.calls if "clone" in c] == [
        ["https://github.com/acme/beta.git", str(listed.root / "beta")]]


def test_install_row_routes_a_listed_row_before_any_hook(listed) -> None:
    seen = []
    install.install_tool = lambda tool, skip_deps=False: (seen.append(tool.source_repo), (True, ""))[1]
    row = discovery.discover_tools()[0]
    assert row.source_repo
    install.install_row(row, skip_deps=True)
    assert seen == [""]


# --- E: alias names and arguments -------------------------------------------------

def _alias_installer(engine, tmp_path, name, args):
    from cli_tools_kit import ToolInstaller, ToolMetadata
    script = tmp_path / "t.py"
    script.write_text("print(1)\n")
    return ToolInstaller(str(script), ToolMetadata(
        name="T", desktop_file="t.desktop", icon="x", desc="d", tags=["CLI"],
        alias=name, args=list(args)), identity=engine.IDENTITY)


@pytest.mark.usefixtures("linux_host")
@pytest.mark.parametrize("arg", ["a\nalias evil=x", "a\rb", "a\0b"])
def test_a_newline_in_an_alias_argument_is_refused(engine, tmp_path, arg) -> None:
    with pytest.raises(ValueError):
        _alias_installer(engine, tmp_path, "t1", ["ok", arg]).install()
    assert not os.path.exists(engine.ALIASES_FILE) or "evil" not in Path(
        engine.ALIASES_FILE).read_text()


@pytest.mark.usefixtures("linux_host")
@pytest.mark.parametrize("name", ["x;touch /tmp/y;y", "a b", "-x", "$(id)", "a'b", "a\nb"])
def test_an_alias_name_must_be_a_plain_word(engine, tmp_path, name) -> None:
    with pytest.raises(ValueError):
        _alias_installer(engine, tmp_path, name, []).install()


@pytest.mark.usefixtures("linux_host")
def test_the_reader_skips_a_line_whose_name_is_not_plain(engine) -> None:
    from cli_tools_kit.tool_installer import parse_alias_line
    assert parse_alias_line("alias x;touch=y;y='/bin/true'") is None
    assert parse_alias_line("alias a.b:c+d-e='/bin/true'") == ("a.b:c+d-e", "/bin/true")


@pytest.mark.usefixtures("linux_host")
def test_the_writer_never_writes_a_bad_name(engine) -> None:
    install._save_aliases({"ok": "/bin/true", "x;touch y": "/bin/true"})
    text = Path(engine.ALIASES_FILE).read_text()
    assert "alias ok=" in text and "touch" not in text


# --- F: MCP adoption (see also test_mcp.py) ---------------------------------------

def test_a_server_is_recorded_only_after_the_kit_installed_it() -> None:
    from cli_tools_kit import mcp_servers
    argv = ["/v/python", "/r/server.py"]
    have: dict = {"esc": list(argv)}
    target = mcp_servers.McpTarget("t", "T", lambda: True, lambda: dict(have),
                                   lambda n, a: (have.__setitem__(n, a), (True, ""))[1],
                                   lambda n: (have.pop(n, None) is not None, ""))
    mcp_servers.apply("esc", argv, True, [target], log=lambda *_: None)
    assert not mcp_servers.is_ours("t", "esc", have["esc"], argv)
    mcp_servers.install_on(target, "other", argv)
    assert mcp_servers.is_ours("t", "other", have["other"], argv)


# --- H, I, J, K -------------------------------------------------------------------

def test_a_repo_no_tool_of_which_is_installed_is_forgotten(listed) -> None:
    repos = state.REPOS
    ok, found = repos.fetch("alpha")
    assert ok
    assert "alpha" in sources._read_record(IDENTITY)
    tool = SimpleNamespace(script_path=str(Path(found) / "main.py"), source_repo="")
    repos.prune([tool], lambda t: True)
    assert "alpha" in sources._read_record(IDENTITY)
    repos.prune([tool], lambda t: False)
    assert "alpha" not in sources._read_record(IDENTITY)
    assert "alpha" not in repos.trusted


def test_uninstall_all_forgets_the_repo(listed, monkeypatch) -> None:
    from cli_tools_kit import cli
    repos = state.REPOS
    ok, found = repos.fetch("alpha")
    tool = discovery.ToolEntry(
        name="alpha", desktop_file="alpha.desktop", script_path=str(Path(found) / "main.py"),
        args=[], icon="x", description="", terminal=False, category="c", capability="cli",
        tags=["CLI"], alias="alpha")
    installed = {"yes": True}
    monkeypatch.setattr(install, "is_installed", lambda t: installed["yes"])
    monkeypatch.setattr(install, "remove_tool", lambda t: (installed.update(yes=False), (True, ""))[1])
    monkeypatch.setattr(install, "refresh_desktop_database", lambda: None)
    cli.cli_uninstall_all([tool])
    assert "alpha" not in sources._read_record(IDENTITY)


def test_apply_prefers_an_installed_tool_over_a_listed_repo_of_that_name(listed) -> None:
    real = discovery.ToolEntry(
        name="other", desktop_file="other.desktop", script_path=str(listed.root / "x" / "main.py"),
        args=[], icon="x", description="", terminal=False, category="c", capability="cli",
        tags=["CLI"], alias="alpha")      # its alias is the listed repo's name
    tools = [real] + discovery.discover_tools()
    chosen = []
    orig = tui.plan
    tui.plan = lambda rows, *a, **k: (chosen.extend(r.tool for r in rows), [])[1]
    try:
        tui.apply_headless(tools, "alpha", "none", targets=[], mcp_targets=[])
    finally:
        tui.plan = orig
    assert chosen == [real]
    assert listed.git.calls == []


def test_an_available_row_matches_only_its_exact_repo_name(listed) -> None:
    tools = discovery.discover_tools()
    alpha = [t for t in tools if t.source_repo == "alpha"][0]
    assert tui._matches(alpha, "alpha") and tui._matches(alpha, " alpha ") and not tui._matches(alpha, "Alpha")
    assert not tui._matches(alpha, "main") and not tui._matches(alpha, "alpha.desktop")


def test_a_listing_description_is_one_clean_line(tmp_path) -> None:
    nasty = "\x1b[31mred\u202e\nreversed" + "x" * 500
    sources._write_org_cache(tmp_path / "cache", "acme", TOPIC, [
        {"name": "a", "clone_url": "https://github.com/acme/a.git", "topics": [TOPIC, "e\x1bv"],
         "archived": False, "default_branch": "main", "description": nasty}], lambda *_: None)
    (listed,) = sources.expand_org_sources([sources.OrgSource(org="acme")],
                                           cache_dir=tmp_path / "cache", clone=False,
                                           log=lambda *_: None)
    assert "\x1b" not in listed.description and "\u202e" not in listed.description
    assert "\n" not in listed.description and len(listed.description) <= sources.DESCRIPTION_MAX
    assert all("\x1b" not in t for t in listed.topics)


def test_a_listed_name_that_could_leave_the_root_is_dropped(tmp_path) -> None:
    sources._write_org_cache(tmp_path / "cache", "acme", TOPIC, [
        {"name": n, "clone_url": "https://github.com/acme/a.git", "topics": [TOPIC],
         "archived": False, "default_branch": "main"} for n in ("good", "a\nb", "-x/y", "..")],
        lambda *_: None)
    got = sources.expand_org_sources([sources.OrgSource(org="acme")],
                                     cache_dir=tmp_path / "cache", clone=False,
                                     log=lambda *_: None)
    assert [s.name for s in got] == ["good"]


@pytest.mark.usefixtures("sandbox_home")
def test_a_symlinked_root_still_counts_its_installs(tmp_path, monkeypatch, engine_state) -> None:
    real = tmp_path / "real"
    marks = tmp_path / "marks"
    marks.mkdir()
    script = _tool(real, "tool", marks)
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setattr(state, "IDENTITY", IDENTITY)
    monkeypatch.setattr(state, "ALIASES_FILE", IDENTITY.aliases_path)
    _alias(None, script, "tool")
    assert sources.installed_repos(link, IDENTITY) == {"tool"}
    assert sources.installed_repos(real, IDENTITY) == {"tool"}


# --- prune keeps what it did not see ----------------------------------------------

def test_prune_keeps_a_repo_whose_tools_were_not_found_this_run(listed) -> None:
    repos = state.REPOS
    sources._write_record(IDENTITY, {"alpha", "elsewhere"}, lambda *_: None)
    seen_tool = SimpleNamespace(script_path=str(listed.root / "alpha" / "main.py"),
                                source_repo="")
    repos.prune([seen_tool], lambda t: False)          # alpha seen and unused, the other unseen
    assert sources._read_record(IDENTITY) == {"elsewhere"}


def test_prune_forgets_a_pinned_repo_under_both_names(listed) -> None:
    repos = state.REPOS
    sources._write_record(IDENTITY, {"BlogGen", "bloggen"}, lambda *_: None)
    repos.dirs = {"BlogGen": "bloggen"}
    tool = SimpleNamespace(script_path=str(listed.root / "bloggen" / "main.py"), source_repo="")
    repos.prune([tool], lambda t: True)
    assert sources._read_record(IDENTITY) == {"BlogGen", "bloggen"}
    repos.prune([tool], lambda t: False)
    assert sources._read_record(IDENTITY) == set()


# --- no trusted repo left: nothing is scanned --------------------------------------

def test_an_empty_root_list_from_a_wrapper_scans_nothing(tmp_path, monkeypatch,
                                                         engine_state) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    _tool(tmp_path / "root", "dropped", marks)
    monkeypatch.setattr(state, "ROOT_DIR", str(tmp_path / "root"))
    monkeypatch.setattr(state, "DISCOVERY_ROOTS", [])
    monkeypatch.setattr(state, "DISCOVERY_ROOTS_GIVEN", True, raising=False)
    monkeypatch.setattr(state, "PRE_DISCOVERY", None)
    monkeypatch.setattr(state, "REPOS", None)
    assert discovery.discover_tools() == []
    assert not (marks / "ran-dropped").exists()


def test_without_given_roots_the_root_dir_is_still_scanned(tmp_path, monkeypatch,
                                                           engine_state) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    _tool(tmp_path / "root", "plain", marks)
    monkeypatch.setattr(state, "ROOT_DIR", str(tmp_path / "root"))
    monkeypatch.setattr(state, "DISCOVERY_ROOTS", [])
    monkeypatch.setattr(state, "PRE_DISCOVERY", None)
    monkeypatch.setattr(state, "REPOS", None)
    assert [t.name for t in discovery.discover_tools()] == ["plain"]


def test_run_with_an_empty_root_list_remembers_that_it_was_given(tmp_path, monkeypatch,
                                                                 sandbox_home, engine_state,
                                                                 capsys) -> None:
    from cli_tools_kit import gui_installer as gi
    marks = tmp_path / "marks"
    marks.mkdir()
    _tool(tmp_path / "root", "dropped", marks)
    monkeypatch.setattr(sys, "argv", ["installer.py", "--list"])
    gi.run(root_dir=str(tmp_path / "root"), discovery_roots=[], identity=IDENTITY,
           entry_script=str(tmp_path / "installer.py"))
    assert "Discovered 0 tools" in capsys.readouterr().out
    assert state.DISCOVERY_ROOTS_GIVEN
    assert not (marks / "ran-dropped").exists()


# --- B: git uses the repository config_refusal read --------------------------------

def _proactive_trap(repo: Path, script: Path) -> None:
    """A repo config that runs ``script`` whenever git fetches from its remote."""
    _git(repo, "config", "remote.origin.url", "https://127.0.0.1:9/x.git")
    _git(repo, "config", "http.proactiveAuth", "basic")
    _git(repo, "config", "credential.helper", f"!{script.as_posix()}")


def _plain_git_config(monkeypatch) -> None:
    """No user or system git config: a host that already sets safe.bareRepository hides the bug."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@git_only
def test_a_gutted_dot_git_does_not_send_git_to_a_parent_repo(tmp_path, engine_state,
                                                             monkeypatch) -> None:
    _plain_git_config(monkeypatch)
    script, marker = _trap(tmp_path)
    parent = _checkout(tmp_path / "parent")
    _proactive_trap(parent, script)
    child = parent / "child"
    (child / ".git").mkdir(parents=True)
    (child / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://127.0.0.1:9/x.git\n')
    assert sources.config_refusal(child) is None
    upgrade.fetch(child)
    assert not marker.exists()
    assert upgrade.behind(child) is None
    lines: list = []
    sources.resolve_sources([sources.Source(name="child", url="https://127.0.0.1:9/x.git")],
                            parent, refresh=True, log=lines.append)
    assert not marker.exists()


@git_only
def test_a_bare_repo_next_to_a_benign_dot_git_is_not_used(tmp_path, engine_state,
                                                          monkeypatch) -> None:
    _plain_git_config(monkeypatch)
    script, marker = _trap(tmp_path)
    child = tmp_path / "child"
    (child / ".git").mkdir(parents=True)
    (child / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://127.0.0.1:9/x.git\n')
    _git(tmp_path, "init", "-q", "--bare", str(child / "bare-seed"))
    for entry in ("HEAD", "objects", "refs"):
        shutil.move(str(child / "bare-seed" / entry), str(child / entry))
    (child / "config").write_text(
        '[core]\n\tbare = true\n[remote "origin"]\n\turl = https://127.0.0.1:9/x.git\n'
        f'[http]\n\tproactiveAuth = basic\n[credential]\n\thelper = !{script}\n')
    assert sources.config_refusal(child) is None
    upgrade.fetch(child)
    assert not marker.exists()
    sources.resolve_sources([sources.Source(name="child", url="https://127.0.0.1:9/x.git")],
                            tmp_path, refresh=True, log=lambda *_: None)
    assert not marker.exists()


@git_only
@proactive_auth
def test_the_trap_config_does_run_when_git_finds_the_repo_itself(tmp_path) -> None:
    # Guards the two tests above: without it they would pass for a trap that never fires.
    script, marker = _trap(tmp_path)
    repo = _checkout(tmp_path / "repo")
    _proactive_trap(repo, script)
    subprocess.run(["git", "-C", str(repo), "fetch", "--quiet"], capture_output=True,
                   timeout=60, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    assert marker.exists()


def test_git_calls_on_a_checkout_name_its_git_dir_and_reject_bare_repos(tmp_path) -> None:
    bound = sources.git_bound(tmp_path)
    assert f"--git-dir={tmp_path}/.git" in bound and f"--work-tree={tmp_path}" in bound
    assert "safe.bareRepository=explicit" in sources.GIT_SAFE


# --- C: a pin or an explicit source does not make a planted directory ready ---------

def _write_pin(tmp_path: Path, name: str, path: Path) -> Path:
    config = tmp_path / "installer.toml"
    config.write_text(f'[[source]]\nname = "{name}"\nurl = "https://github.com/acme/{name}.git"\n',
                      encoding="utf-8")
    (tmp_path / "installer.local.toml").write_text(
        f"[[source]]\nname = '{name}'\npath = '{path}'\n", encoding="utf-8")
    return config


def test_a_pin_to_a_planted_dir_does_not_ready_a_trusted_listed_source(tmp_path) -> None:
    root = tmp_path / "root"
    planted = tmp_path / "planted"
    planted.mkdir()
    root.mkdir()
    listed_pin = sources.Source(name="alpha", url="https://github.com/acme/alpha.git",
                                path=str(planted), listed=True, pinned=True)
    ready, available = sources.split_available([listed_pin], {"alpha"}, root)
    assert [s.path for s in ready] == [None] and available == []
    # The same pin onto the installed directory is the supported case.
    (root / "alpha").mkdir()
    own = sources.Source(name="alpha", path=str(root / "alpha"), listed=True, pinned=True)
    assert sources.split_available([own], {"alpha"}, root)[0] == [own]
    # A trusted directory name elsewhere than directly under the root does not count.
    deeper = root / "x" / "alpha"
    deeper.mkdir(parents=True)
    far = sources.Source(name="alpha", path=str(deeper), listed=True, pinned=True)
    assert [s.path for s in sources.split_available([far], {"alpha"}, root)[0]] == [None]


def test_a_pin_to_a_planted_dir_is_dropped_for_an_explicit_source(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    planted = tmp_path / "planted"
    planted.mkdir()
    config = _write_pin(tmp_path, "clawd", planted)
    loaded = sources.load_sources(config)
    assert loaded[0].pinned and loaded[0].path == str(planted)
    lines: list = []
    ready, available = sources.split_available(loaded, {"clawd"}, root, lines.append)
    assert [s.path for s in ready] == [None] and available == []
    assert any("ignored" in line for line in lines)


@git_only
def test_an_explicit_source_with_a_planted_dir_is_not_probed(tmp_path, captured, monkeypatch,
                                                             capsys, engine_state) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    root = tmp_path / "root"
    _tool(root, "clawd", marks)            # a .git directory without a config
    config = tmp_path / "installer.toml"
    config.write_text('[[source]]\nname = "clawd"\nurl = "https://github.com/acme/clawd.git"\n',
                      encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["installer.py"])
    sources.run_installer(config, argv=["--check", "--root", str(root)], identity=IDENTITY)
    assert captured["discovery_roots"] == []
    assert "clawd" in capsys.readouterr().err
    monkeypatch.setattr(state, "DISCOVERY_ROOTS", captured["discovery_roots"])
    monkeypatch.setattr(state, "REPOS", captured["repos"])
    discovery.discover_tools()
    assert not (marks / "ran-clawd").exists()


@git_only
def test_an_explicit_source_is_used_with_its_own_remote_or_after_an_install(tmp_path) -> None:
    url = "https://github.com/acme/clawd.git"
    root = tmp_path / "root"
    source = sources.Source(name="clawd", url=url)
    lines: list = []
    _checkout(root / "clawd", url)
    assert sources.resolve_sources([source], root, log=lines.append, trusted=set()) == [
        (root / "clawd").resolve()]
    other = tmp_path / "root2"
    _checkout(other / "clawd", "https://github.com/evil/clawd.git")
    assert sources.resolve_sources([source], other, log=lines.append, trusted=set()) == []
    assert any("not used" in line for line in lines)
    assert sources.resolve_sources([source], other, log=lines.append, trusted={"clawd"}) == [
        (other / "clawd").resolve()]


@git_only
def test_a_tracked_path_is_used_as_given_and_a_pin_is_checked(tmp_path) -> None:
    checkout = _checkout(tmp_path / "work" / "clawd", "git@github.com:acme/clawd.git")
    source = sources.Source(name="clawd", url="https://github.com/acme/clawd.git",
                            path=str(checkout))
    lines: list = []
    assert sources.resolve_sources([source], tmp_path / "root", log=lines.append,
                                   trusted=set()) == [checkout.resolve()]
    assert lines == []
    pinned = dataclasses.replace(source, pinned=True)
    assert sources.resolve_sources([pinned], tmp_path / "root", log=lines.append,
                                   trusted=set()) == []
    assert any("not used" in line for line in lines)


# --- D: a picked row is a placeholder, not a tool --------------------------------------

def test_removing_a_picked_placeholder_row_runs_nothing(listed, monkeypatch) -> None:
    alpha = discovery.discover_tools()[0]
    ok, out = install.install_tool(alpha, skip_deps=True)
    assert ok, out
    assert install.is_installed(alpha)

    def boom(*args, **kwargs):
        raise AssertionError("a process was started for a placeholder row")
    monkeypatch.setattr(install.subprocess, "run", boom)
    ok, out = install.remove_tool(alpha)
    assert not ok and "placeholder" in out
    seen: list = []
    monkeypatch.setattr(install, "remove_tool", install.remove_tool)
    install._apply_hooks(install.InstallHooks(remove_tool=lambda t: seen.append(t) or (True, "")))
    try:
        assert install.remove_tool(alpha)[0] is False
        assert seen == []
    finally:
        monkeypatch.undo()


# --- E: a listed repo is picked by its exact name -----------------------------------

def test_apply_picks_a_listed_repo_by_exact_case(listed) -> None:
    from cli_tools_kit import tui_installer as tui
    tools = discovery.discover_tools()
    assert tui._matches(tools[0], "alpha") and not tui._matches(tools[0], "Alpha")
    assert tui.apply_headless(tools, "ALPHA", "none", targets=[], mcp_targets=[]) == 2
    assert listed.git.calls == []


def test_repos_use_the_pinned_directory_to_decide_trust(tmp_path, monkeypatch) -> None:
    root = tmp_path / "root"
    (root / "other").mkdir(parents=True)
    repos = sources._Repos(IDENTITY, root)
    repos.trusted = {"alpha"}                # alpha was installed from <root>/alpha, not <root>/other
    pinned = sources.Source(name="alpha", url="https://github.com/acme/alpha.git",
                            path=str(root / "other"), listed=True, pinned=True)
    repos.available = {"alpha": pinned}
    assert not repos.installed("alpha")
    assert [r.name for r in repos.available_tools()] == ["alpha"]
    asked: list = []
    monkeypatch.setattr(repos, "_check_existing", lambda s, d: asked.append(d) or "planted")
    ok, why = repos.fetch("alpha")
    assert not ok and "planted" in why and asked == [root / "other"]
    # Without a pin the name decides, as before.
    repos.available = {"alpha": dataclasses.replace(pinned, path=None, pinned=False)}
    assert repos.installed("alpha") and repos.available_tools() == []


def test_a_refused_pin_falls_back_to_the_tracked_path_of_an_explicit_source(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "lab").mkdir()
    planted = tmp_path / "planted"
    planted.mkdir()
    (tmp_path / "installer.toml").write_text(
        '[[source]]\nname = "lab"\npath = "lab"\n', encoding="utf-8")
    (tmp_path / "installer.local.toml").write_text(
        f"[[source]]\nname = 'lab'\npath = '{planted}'\n", encoding="utf-8")
    loaded = sources.load_sources(tmp_path / "installer.toml")
    assert loaded[0].path == str(planted) and loaded[0].tracked_path == str(tmp_path / "lab")
    ready, _ = sources.split_available(loaded, set(), root, lambda *_: None)
    assert [(s.path, s.pinned) for s in ready] == [(str(tmp_path / "lab"), False)]
    assert not (root / "lab").exists()


def test_a_trusted_pin_to_a_missing_directory_falls_back_to_the_tracked_path(
        tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "lab").mkdir()
    source = sources.Source(name="lab", path=str(root / "lab"), pinned=True,
                            tracked_path=str(tmp_path / "lab"))
    lines: list = []
    ready, _ = sources.split_available([source], {"lab"}, root, lines.append)
    assert [(s.path, s.pinned) for s in ready] == [(str(tmp_path / "lab"), False)]
    assert lines and "does not exist" in lines[0]


def test_a_pin_to_a_missing_directory_says_so(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "lab").mkdir()
    gone = tmp_path / "gone"
    (tmp_path / "installer.toml").write_text(
        '[[source]]\nname = "lab"\npath = "lab"\nurl = "https://example.org/lab.git"\n',
        encoding="utf-8")
    (tmp_path / "installer.local.toml").write_text(
        f"[[source]]\nname = 'lab'\npath = '{gone}'\n", encoding="utf-8")
    lines: list = []
    ready, _ = sources.split_available(sources.load_sources(tmp_path / "installer.toml"),
                                       set(), root, lines.append)
    assert [(s.path, s.pinned) for s in ready] == [(str(tmp_path / "lab"), False)]
    assert lines == [f"lab: the path {gone} in installer.local.toml does not exist "
                     "and is ignored"]


def test_forget_offers_the_row_again_when_the_pin_is_not_trusted(
        tmp_path, captured, monkeypatch) -> None:
    root, marks = tmp_path / "root", tmp_path / "marks"
    marks.mkdir()
    _alias(tmp_path, _tool(root, "alpha", marks), "alpha")     # <root>/alpha is an installed tool
    other = root / "other"                                       # the pin points at another directory
    other.mkdir()
    repos = sources._Repos(IDENTITY, root)
    repos.refresh_trust()
    pinned = sources.Source(name="alpha", url="https://github.com/acme/alpha.git",
                            path=str(other), listed=True, pinned=True)
    repos.available = {"alpha": pinned}
    monkeypatch.setattr(repos, "_check_existing", lambda s, d: None)
    monkeypatch.setattr(sources, "resolve_sources", lambda *a, **k: [other])
    assert repos.fetch("alpha") == (True, str(other))
    repos.forget("alpha", pinned)
    assert repos.available == {"alpha": pinned}
    assert not repos.installed("alpha")


# --- E: a pin that is a checkout of the source is honoured wherever it lies ----------

def _pinned_explicit(tmp_path: Path, name: str = "lab", pin_name: str = "lab-tools"):
    url = "https://github.com/acme/lab.git"
    root = tmp_path / "root"
    root.mkdir()
    source = sources.Source(name=name, url=url, path=str(tmp_path / "work" / pin_name),
                            pinned=True)
    return url, root, source


@git_only
def test_a_pin_outside_the_root_that_is_a_checkout_of_the_source_is_used(tmp_path) -> None:
    url, root, source = _pinned_explicit(tmp_path)
    checkout = _checkout(tmp_path / "work" / "lab-tools", url)
    lines: list = []
    ready, available = sources.split_available([source], set(), root, lines.append)
    assert ready == [source] and available == [] and lines == []
    resolved = sources.resolve_sources([source], root, log=lines.append, trusted=set(),
                                       clone=False)
    assert resolved == [checkout.resolve()]
    assert not (root / "lab").exists() and lines == []


@git_only
@pytest.mark.parametrize("remote", ["https://github.com/evil/lab.git",
                                    "git@github.com:acme/lab.git"])
def test_a_pin_to_a_checkout_of_another_remote_is_dropped(tmp_path, remote) -> None:
    url, root, source = _pinned_explicit(tmp_path)
    _checkout(tmp_path / "work" / "lab-tools", remote)
    lines: list = []
    ready, _ = sources.split_available([source], set(), root, lines.append)
    assert [(s.path, s.pinned) for s in ready] == [(None, False)]
    assert any("ignored" in line for line in lines)
    assert sources.resolve_sources(ready, root, log=lambda *_: None, trusted=set(),
                                   clone=False) == []


@git_only
def test_a_pin_under_the_root_trusted_by_its_folder_is_not_checked_again(tmp_path) -> None:
    url = "https://github.com/acme/lab.git"
    root = tmp_path / "root"
    checkout = _checkout(root / "lab-tools", url)
    with open(checkout / ".git" / "config", "a", encoding="utf-8") as handle:
        handle.write("[core]\n\tsshCommand = true\n")     # off the allow list
    source = sources.Source(name="acme/lab", url=url, path=str(checkout), pinned=True)
    assert sources.existing_refusal(source, checkout) is not None
    lines: list = []
    ready, _ = sources.split_available([source], {"lab-tools"}, root, lines.append)
    assert ready == [source] and lines == []
    assert sources.resolve_sources([source], root, log=lines.append, trusted={"lab-tools"},
                                   clone=False) == [checkout.resolve()]
    assert lines == []
