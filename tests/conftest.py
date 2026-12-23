"""Shared pytest fixtures."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_credential_dialogs(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may open a password dialog: every git or ssh it spawns inherits this."""
    for key, value in (("GIT_TERMINAL_PROMPT", "0"), ("GIT_ASKPASS", ""), ("SSH_ASKPASS", ""),
                       ("SSH_ASKPASS_REQUIRE", "never"), ("GCM_INTERACTIVE", "never")):
        monkeypatch.setenv(key, value)


@pytest.fixture
def fake_crontab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a Path that acts as the user's crontab.

    Writes a shell shim named `crontab` into a tmp dir, points
    CronInstaller.CRONTAB_BIN at it, and returns the file the shim
    reads from / writes to. The shim mirrors real `crontab` semantics:
        crontab -l     → cat the file (rc=0), or rc=1 if missing
        crontab -      → read stdin, overwrite the file
    """
    if os.name == "nt":
        pytest.skip("crontab exists only on POSIX; CronInstaller is Linux-only")
    crontab_file = tmp_path / "user.crontab"
    shim = tmp_path / "crontab"
    shim.write_text(
        f"""#!/bin/sh
set -e
FILE="{crontab_file}"
case "$1" in
  -l)
    if [ -s "$FILE" ]; then
      cat "$FILE"
    else
      echo "no crontab for testuser" >&2
      exit 1
    fi
    ;;
  -)
    cat > "$FILE"
    ;;
  *)
    echo "unsupported: $@" >&2
    exit 2
    ;;
esac
"""
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    from cli_tools_kit import cron_installer
    monkeypatch.setattr(cron_installer.CronInstaller, "CRONTAB_BIN", str(shim))
    return crontab_file


@pytest.fixture
def sandbox_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect $HOME (and thereby ~/.local, ~/.tools_aliases, ~/.bashrc) to tmp."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # The Windows equivalents, so the shim directory and the Start Menu also
    # land under the sandbox when a test patches host.IS_WINDOWS.
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    # A tool's --install on Windows writes the user PATH in the registry; a
    # test must never do that to the machine it runs on.
    monkeypatch.setenv("CLI_TOOLS_KIT_SKIP_USER_PATH", "1")
    # os.path.expanduser caches its lookups via os.environ['HOME']; that's
    # fine because monkeypatch.setenv updates os.environ in-place.
    return home


@pytest.fixture
def linux_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take the Linux branches on any host.

    Every module reads ``host.IS_WINDOWS`` at call time, so a test of the
    .desktop, alias-file or display logic runs the same on the Windows CI
    runner. The Windows branches are covered by test_host.py.
    """
    from cli_tools_kit import host
    monkeypatch.setattr(host, "IS_WINDOWS", False)


# --- a small tool tree for the engine ------------------------------------------

_TOOL_TEMPLATE = '''\
import inspect, json, os, sys
META = {meta!r}
if "--advertise" in sys.argv:
    print(json.dumps([META]))
    sys.exit(0)
from cli_tools_kit import ToolInstaller, ToolMetadata
fields = inspect.signature(ToolMetadata).parameters
installer = ToolInstaller(__file__, ToolMetadata(**{{k: v for k, v in META.items() if k in fields}}))
skill = os.path.join(os.path.expanduser("~"), ".claude", "skills", META["name"].lower(), "SKILL.md")
if "--install" in sys.argv:
    installer.install()
elif "--remove" in sys.argv:
    installer.remove()
elif "--install-skill" in sys.argv:
    os.makedirs(os.path.dirname(skill), exist_ok=True)
    with open(skill, "w", encoding="utf-8") as fh:
        fh.write("---\\nname: x\\n---\\n")
elif "--uninstall-skill" in sys.argv:
    if os.path.exists(skill):
        os.remove(skill)
'''

FAKE_TOOLS = {
    "clitool": {"name": "Clitool", "desktop_file": "clitool.desktop", "icon": "x",
                "desc": "A CLI tool", "tags": ["CLI"], "alias": "clitool",
                "capability": "misc"},
    "guitool": {"name": "Guitool", "desktop_file": "guitool.desktop", "icon": "x",
                "desc": "A GUI tool", "tags": ["GUI", "Icon"], "capability": "misc"},
    "crontool": {"name": "Crontool", "desktop_file": "crontool.desktop", "icon": "x",
                 "desc": "A scheduled tool", "tags": ["CLI"], "alias": "crontool",
                 "cron_schedule": "@reboot", "capability": "misc"},
    "skilltool": {"name": "Skilltool", "desktop_file": "skilltool.desktop", "icon": "x",
                  "desc": "A tool with a skill", "tags": ["CLI"], "alias": "skilltool",
                  "skill_name": "skilltool", "capability": "misc"},
}


@pytest.fixture
def fake_tree(tmp_path: Path) -> Path:
    """Four tools in the flat layout, each installing itself via ToolInstaller."""
    root = tmp_path / "tree"
    for folder, meta in FAKE_TOOLS.items():
        tool = root / folder
        tool.mkdir(parents=True)
        (tool / "main.py").write_text(_TOOL_TEMPLATE.format(meta=meta), encoding="utf-8")
        (tool / "requirements.txt").write_text("# none\n", encoding="utf-8")
    return root


@pytest.fixture
def engine_state():
    """run() and the tests rebind the engine's module globals; put them back."""
    import cli_tools_kit.gui_installer as gi

    modules = (gi, *gi._ENGINE_MODULES)
    saved = [dict(m.__dict__) for m in modules]
    yield
    for module, before in zip(modules, saved):
        for name in set(module.__dict__) - set(before):
            del module.__dict__[name]
        module.__dict__.update(before)


@pytest.fixture
def engine(sandbox_home: Path, fake_tree: Path, monkeypatch: pytest.MonkeyPatch, engine_state):
    """gui_installer pointed at the sandbox and the fake tree, restored afterwards.

    Some of the engine's paths are fixed when the module is imported, so they
    are set here explicitly rather than left to follow $HOME.
    """
    import cli_tools_kit.gui_installer as gi
    from cli_tools_kit import InstallerIdentity, host

    monkeypatch.setenv("TOOLS_INSTALLER_SKIP_DEPS", "1")
    gi._apply_identity(InstallerIdentity(slug="acme-tools", title="Acme Tools"))
    if host.IS_WINDOWS:
        gi.APPS_DIR = host.start_menu_dir()
        gi.AUTOSTART_DIR = host.startup_dir()
    else:
        gi.APPS_DIR = str(sandbox_home / ".local" / "share" / "applications")
        gi.AUTOSTART_DIR = str(sandbox_home / ".config" / "autostart")
    gi.CLAUDE_SKILLS_DIR = str(sandbox_home / ".claude" / "skills")
    gi.ROOT_DIR = str(fake_tree)
    gi.DISCOVERY_ROOTS = []
    gi.DISCOVERER = None
    yield gi


@pytest.fixture(autouse=True)
def advertise_cache(tmp_path_factory: pytest.TempPathFactory,
                    monkeypatch: pytest.MonkeyPatch) -> Path:
    """Give every test its own empty --advertise cache, outside the real ~/.cache."""
    from cli_tools_kit import discovery
    path = tmp_path_factory.mktemp("advertise") / discovery.ADVERTISE_CACHE_NAME
    monkeypatch.setattr(discovery, "_advertise_cache_file", lambda: str(path))
    return path


@pytest.fixture(autouse=True)
def no_real_harnesses(tmp_path_factory: pytest.TempPathFactory,
                      monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the built-in skill, MCP and hook targets off this host's Claude Code and opencode.

    opencode's config dir moves to a temp XDG_CONFIG_HOME and its command is
    not found; Claude Code's .claude.json is a temp file and `claude` never
    runs. Every settings.json the hook targets edit lies under
    ``<xdg>/claude-config/<config dir>``, whatever config dir a target names,
    and the hook register is a temp file too. A test that wants a harness
    patches it back in.
    """
    from cli_tools_kit import claude_hooks, mcp_servers, state, tui_installer
    xdg = tmp_path_factory.mktemp("xdg")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setattr(mcp_servers, "_opencode_exe", lambda: None)
    monkeypatch.setattr(mcp_servers, "claude_config_file", lambda: xdg / "claude.json")
    monkeypatch.setattr(mcp_servers, "_last", {})
    monkeypatch.setattr(mcp_servers, "_record_file", lambda: xdg / mcp_servers.RECORD_NAME)
    from cli_tools_kit import sources
    monkeypatch.setattr(sources, "_record_file",
                        lambda identity: xdg / sources.INSTALLED_REPOS_NAME)
    monkeypatch.setattr(state, "DISCOVERED_TOOLS", None)
    monkeypatch.setattr(tui_installer, "_opencode_marks_file",
                        lambda: str(xdg / tui_installer.OPENCODE_MARKS_NAME))
    monkeypatch.setattr(tui_installer, "_opencode_legacy_marks_file",
                        lambda: str(xdg / "cache" / tui_installer.OPENCODE_MARKS_NAME))

    real_settings_file = claude_hooks.claude_settings_file

    def settings_file(config_dir: str = "") -> Path:
        real = real_settings_file(config_dir)
        return xdg / "claude-config" / real.parent.relative_to(real.anchor) / real.name
    monkeypatch.setattr(claude_hooks, "claude_settings_file", settings_file)
    monkeypatch.setattr(claude_hooks, "register_file",
                        lambda: xdg / claude_hooks.REGISTER_NAME)
    monkeypatch.setattr(claude_hooks, "_last", {})

    def no_claude(args):
        raise mcp_servers.McpError("tests do not run claude")
    monkeypatch.setattr(mcp_servers, "_claude", no_claude)
    return xdg


def pytest_terminal_summary(terminalreporter) -> None:
    """On GitHub, one annotation per failed test: readable without a sign-in, unlike the log."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for report in terminalreporter.getreports("failed") + terminalreporter.getreports("error"):
        crash = getattr(report.longrepr, "reprcrash", None)
        text = f"{report.nodeid}: {crash.message if crash else report.longrepr}"[:1000]
        text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        terminalreporter.write_line(f"::error::{text}")
