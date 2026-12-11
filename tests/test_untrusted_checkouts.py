"""A checkout, a listing or a pin that arrives through a synced folder is not trusted.

A repo-local .git/config can run commands through git settings other than hooks
and fsmonitor; a path pin does not make a repo trusted; a directory that is
already there is not the repo the user picked; a wrapper that assigns
``install_tool`` cannot bypass the pick; alias, MCP and opencode records; a
wrapper with no trusted repo left scans nothing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_tools_kit import InstallerIdentity, discovery, install, sources, state, upgrade
from cli_tools_kit import tui_installer as tui
from test_untrusted_repos import (IDENTITY, TOPIC, _alias, _config, _Git, _listing,  # noqa: F401
                                  _tool, captured, listed)

git_only = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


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
    script.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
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
        f'[[source]]\nname = "BlogGen"\npath = "{root / pin_dir}"\n', encoding="utf-8")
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


def test_a_pin_outside_the_root_is_not_trusted_by_its_directory_name(tmp_path) -> None:
    other = tmp_path / "elsewhere" / "bloggen"
    other.mkdir(parents=True)
    root = tmp_path / "root"
    root.mkdir()
    source = sources.Source(name="BlogGen", path=str(other), listed=True)
    ready, available = sources.split_available([source], {"bloggen"}, root)
    assert available == [source] and ready == []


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
    assert tui._matches(alpha, "alpha") and tui._matches(alpha, " Alpha ")
    assert not tui._matches(alpha, "main") and not tui._matches(alpha, "alpha.desktop")


def test_a_listing_description_is_one_clean_line(tmp_path) -> None:
    nasty = "\x1b[31mred‮\nreversed" + "x" * 500
    sources._write_org_cache(tmp_path / "cache", "acme", TOPIC, [
        {"name": "a", "clone_url": "https://github.com/acme/a.git", "topics": [TOPIC, "e\x1bv"],
         "archived": False, "default_branch": "main", "description": nasty}], lambda *_: None)
    (listed,) = sources.expand_org_sources([sources.OrgSource(org="acme")],
                                           cache_dir=tmp_path / "cache", clone=False,
                                           log=lambda *_: None)
    assert "\x1b" not in listed.description and "‮" not in listed.description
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
