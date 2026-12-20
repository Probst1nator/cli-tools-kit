"""Tests for the Windows paths in cli_tools_kit.host.

These run on Linux: ``host.IS_WINDOWS`` is patched where a Windows decision is
under test, and the registry is a fake object, so nothing here needs a Windows
machine or the ``winreg`` module.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from cli_tools_kit import host, InstallerIdentity, ToolInstaller, ToolMetadata


# --- shims -------------------------------------------------------------------

def test_write_shims_writes_both_launchers(tmp_path: Path) -> None:
    shim_dir = tmp_path / "bin"
    paths = host.write_shims(
        str(shim_dir), "mytool",
        r"C:\Python\python.exe", r"C:\tools\mytool\main.py", ["--clip"],
    )
    assert [os.path.basename(p) for p in paths] == ["mytool.cmd", "mytool"]

    cmd = (shim_dir / "mytool.cmd").read_text()
    assert cmd.splitlines()[0] == "@echo off"
    assert r'"C:\Python\python.exe" "C:\tools\mytool\main.py" "--clip" %*' \
        in cmd.splitlines()[1]

    sh = (shim_dir / "mytool").read_text()
    assert sh.splitlines()[0] == "#!/bin/sh"
    # Git Bash reads a backslash as an escape, so the paths carry forward slashes.
    assert sh.splitlines()[1] == (
        'exec "C:/Python/python.exe" "C:/tools/mytool/main.py" --clip "$@"'
    )
    assert "\\" not in sh


def test_write_shims_without_args(tmp_path: Path) -> None:
    host.write_shims(str(tmp_path), "plain", "/usr/bin/python3", "/opt/t/main.py")
    assert (tmp_path / "plain.cmd").read_text().splitlines()[1] == \
        '"/usr/bin/python3" "/opt/t/main.py" %*'
    assert (tmp_path / "plain").read_text().splitlines()[1] == \
        'exec "/usr/bin/python3" "/opt/t/main.py" "$@"'


def test_remove_shims_is_idempotent(tmp_path: Path) -> None:
    host.write_shims(str(tmp_path), "gone", "python", "main.py")
    assert len(host.remove_shims(str(tmp_path), "gone")) == 2
    assert host.remove_shims(str(tmp_path), "gone") == []
    assert host.remove_shims(str(tmp_path), "never-existed") == []


# --- the user PATH -----------------------------------------------------------

class FakeKey:
    def __init__(self, store: dict) -> None:
        self.store = store


class FakeRegistry:
    """Just enough of winreg for ensure_user_path."""

    HKEY_CURRENT_USER = 1
    KEY_READ = 0x20019
    KEY_WRITE = 0x20006
    REG_EXPAND_SZ = 2

    def __init__(self, path_value=None) -> None:
        self.store = {} if path_value is None else {"Path": (path_value, 2)}
        self.closed = 0

    def OpenKey(self, root, sub, reserved, access):
        assert (root, sub) == (self.HKEY_CURRENT_USER, "Environment")
        return FakeKey(self.store)

    def QueryValueEx(self, key, name):
        if name not in key.store:
            raise OSError("not found")
        return key.store[name]

    def SetValueEx(self, key, name, reserved, type_, value):
        key.store[name] = (value, type_)

    def CloseKey(self, key):
        self.closed += 1


def test_ensure_user_path_appends_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", r"C:\Windows")
    reg = FakeRegistry(r"C:\Windows;C:\Windows\System32")
    target = r"C:\Users\me\AppData\Local\acme\bin"

    assert host.ensure_user_path(target, reg=reg) is True
    stored, kind = reg.store["Path"]
    assert stored.split(";")[-1] == target
    assert kind == FakeRegistry.REG_EXPAND_SZ
    assert os.environ["PATH"].startswith(target)

    # A second call finds it already there and leaves the registry alone.
    assert host.ensure_user_path(target, reg=reg) is False
    assert reg.store["Path"][0] == stored
    assert os.environ["PATH"].startswith(target)


def test_ensure_user_path_compares_case_insensitively() -> None:
    reg = FakeRegistry(r"C:\Users\Me\AppData\Local\Acme\Bin")
    assert host.ensure_user_path(r"c:\users\me\appdata\local\acme\bin", reg=reg) is False


def test_ensure_user_path_with_no_existing_value() -> None:
    reg = FakeRegistry()
    assert host.ensure_user_path(r"C:\shims", reg=reg) is True
    assert reg.store["Path"][0] == r"C:\shims"
    assert reg.closed == 1


# --- hints and directories ---------------------------------------------------

def test_shell_hint_per_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host, "IS_WINDOWS", True)
    assert host.shell_hint() == "Open a new terminal"
    monkeypatch.setattr(host, "IS_WINDOWS", False)
    assert host.shell_hint() == "Open a new shell, or run: source ~/.bashrc"


def test_shim_path_comes_from_the_slug(sandbox_home: Path) -> None:
    ident = InstallerIdentity(slug="acme-tools")
    assert Path(ident.shim_path) == sandbox_home / "AppData/Local/acme-tools/bin"
    assert host.shim_dir(ident) == ident.shim_path


def test_start_menu_and_startup_dirs(sandbox_home: Path) -> None:
    programs = sandbox_home / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs"
    assert Path(host.start_menu_dir()) == programs
    assert Path(host.startup_dir()) == programs / "Startup"


def test_prefer_tui_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_tools_kit import tui_installer

    monkeypatch.setattr(host, "IS_WINDOWS", True)
    # No DISPLAY on Windows, and tkinter ships with Python: only --tui forces
    # the text screen.
    assert tui_installer.prefer_tui(environ={}) is False
    assert tui_installer.prefer_tui(force_tui=True, environ={}) is True
    assert tui_installer.prefer_tui(force_gui=True, environ={}) is False

    monkeypatch.setattr(host, "IS_WINDOWS", False)
    assert tui_installer.prefer_tui(environ={}) is True


# --- the installer on Windows ------------------------------------------------

def test_cli_tool_installs_shims_on_windows(sandbox_home: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host, "IS_WINDOWS", True)
    added: list = []
    monkeypatch.setattr(host, "ensure_user_path",
                        lambda directory, reg=None: added.append(directory) or False)

    script_dir = sandbox_home / "fake_tool"
    script_dir.mkdir()
    script = script_dir / "main.py"
    script.write_text("# dummy\n")

    identity = InstallerIdentity(slug="acme-tools")
    installer = ToolInstaller(
        script_path=str(script),
        metadata=ToolMetadata(
            name="Fake Tool", desktop_file="fake_tool.desktop",
            icon="utilities-terminal", desc="A fake tool for tests",
            tags=["CLI"],
        ),
        identity=identity,
    )
    installer.install()

    shim_dir = Path(identity.shim_path)
    assert (shim_dir / "fake_tool.cmd").exists()
    assert (shim_dir / "fake_tool").exists()
    assert str(script) in (shim_dir / "fake_tool.cmd").read_text()
    assert added == [str(shim_dir)]
    # No alias file and no ~/.bashrc line on Windows.
    assert not (sandbox_home / ".acme_tools_aliases").exists()
    assert not (sandbox_home / ".bashrc").exists()

    installer.remove()
    assert not (shim_dir / "fake_tool.cmd").exists()
    assert not (shim_dir / "fake_tool").exists()


def _lnk(arguments: str) -> bytes:
    """A minimal Unicode .lnk with an ID list, link info, a working dir and
    arguments, laid out as MS-SHLLINK describes."""
    flags = 0x01 | 0x02 | 0x10 | 0x20 | 0x80
    header = (0x4C).to_bytes(4, "little") + bytes(16) + flags.to_bytes(4, "little")
    header += bytes(0x4C - len(header))
    id_list = (4).to_bytes(2, "little") + b"\xab" * 4
    link_info = (8).to_bytes(4, "little") + b"\xcd" * 4

    def string(text: str) -> bytes:
        return len(text).to_bytes(2, "little") + text.encode("utf-16-le")

    return header + id_list + link_info + string(r"C:\work") + string(arguments)


def test_shortcut_arguments_reads_the_lnk(tmp_path: Path) -> None:
    args = r'"/k" "C:\venv\python.exe" "C:\Tools\ww3claude\main.py"'
    lnk = tmp_path / "tool.lnk"
    lnk.write_bytes(_lnk(args))
    assert host.shortcut_arguments(str(lnk)) == args

    lnk.write_bytes(_lnk(args)[:-10])
    assert host.shortcut_arguments(str(lnk)) is None
    lnk.write_bytes(b"[Desktop Entry]\n")
    assert host.shortcut_arguments(str(lnk)) is None
    assert host.shortcut_arguments(str(tmp_path / "missing.lnk")) is None


def test_a_shortcut_into_another_tools_folder_needs_an_update(
        sandbox_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_tools_kit import install
    from cli_tools_kit.discovery import ToolEntry

    monkeypatch.setattr(host, "IS_WINDOWS", True)
    tool = ToolEntry(name="Tool", desktop_file="tool.desktop",
                     script_path=r"C:\New-Root\tool\main.py", args=[], icon="",
                     description="", terminal=True, category="", tags=["CLI", "Icon"])
    lnk = Path(install.tool_shortcut_path(tool))
    lnk.parent.mkdir(parents=True, exist_ok=True)
    lnk.write_bytes(_lnk(r'"/k" "C:\py.exe" "C:\Old-Root\tool\main.py"'))
    assert install.needs_update(tool)
    lnk.write_bytes(_lnk(r'"/k" "C:\py.exe" "C:\New-Root\tool\main.py"'))
    assert not install.needs_update(tool)


@pytest.mark.parametrize("on_desktop", [True, False])
def test_icon_tool_gets_its_ico_and_a_desktop_copy_on_windows(
        sandbox_home: Path, monkeypatch: pytest.MonkeyPatch, on_desktop: bool) -> None:
    monkeypatch.setattr(host, "IS_WINDOWS", True)
    desktop = sandbox_home / "Desktop"
    monkeypatch.setattr(host, "desktop_dir", lambda: str(desktop))
    written: list = []

    def fake_write_shortcut(lnk_path, target, args="", icon=None, terminal=False,
                            workdir=None):
        written.append((lnk_path, icon))
        Path(lnk_path).parent.mkdir(parents=True, exist_ok=True)
        Path(lnk_path).write_bytes(b"lnk")
        return True

    monkeypatch.setattr(host, "write_shortcut", fake_write_shortcut)

    script_dir = sandbox_home / "fake_tool"
    script_dir.mkdir()
    script = script_dir / "main.py"
    script.write_text("# dummy\n")
    (script_dir / "icon.png").write_bytes(b"png")
    (script_dir / "icon.ico").write_bytes(b"ico")

    installer = ToolInstaller(
        script_path=str(script),
        metadata=ToolMetadata(
            name="Fake Tool", desktop_file="fake_tool.desktop",
            icon=str(script_dir / "icon.png"), desc="A fake tool for tests",
            terminal=True, tags=["CLI", "Icon"], desktop_shortcut=on_desktop,
        ),
        identity=InstallerIdentity(slug="acme-tools"),
    )
    installer.install()

    start_menu = Path(host.start_menu_dir()) / "fake_tool.lnk"
    assert written == [(str(start_menu), str(script_dir / "icon.ico"))]
    assert (desktop / "fake_tool.lnk").exists() is on_desktop

    installer.remove()
    assert not start_menu.exists()
    assert not (desktop / "fake_tool.lnk").exists()


# --- text encoding -----------------------------------------------------------

def test_harden_stdio_turns_unencodable_output_into_question_marks() -> None:
    """A Windows pipe is cp1252, which has no ✓; --list used to die on it."""
    import io

    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")
    host.harden_stdio([stream])
    print(" [✓] Greeter", file=stream)
    stream.flush()
    assert raw.getvalue() == b" [?] Greeter\n"


def test_tool_output_reaches_the_kit_whatever_the_parent_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool printing an emoji must not die in its own print, and the kit
    must read the text back intact. PYTHONIOENCODING=cp1252 stands in for a
    Windows pipe on any host."""
    import cli_tools_kit.gui_installer as gi

    script = tmp_path / "tool" / "main.py"
    script.parent.mkdir()
    script.write_text("import sys\nprint('✅ installed')\nsys.exit(0)\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    tool = gi.ToolEntry(name="Tool", desktop_file="tool.desktop", script_path=str(script),
                        args=[], icon="", description="", terminal=False, category="")
    ok, output = gi.install_tool(tool, skip_deps=True)
    assert ok, output
    assert output == "✅ installed"


def test_symbol_falls_back_to_ascii_where_the_stream_cannot_encode_it() -> None:
    import io

    cp1252 = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    utf8 = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    assert host.symbol("✓", "x", cp1252) == "x"
    assert host.symbol("✓", "x", utf8) == "✓"


def test_write_shortcut_tries_once_more_after_a_failed_call(tmp_path, monkeypatch):
    lnk = tmp_path / "menu" / "tool.lnk"
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 1)
        lnk.write_bytes(b"L")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(host.subprocess, "run", fake_run)
    assert host.write_shortcut(str(lnk), "python.exe", '"main.py"')
    assert len(calls) == 2


def test_write_shortcut_fails_when_powershell_says_yes_but_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(host.subprocess, "run",
                        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0))
    assert not host.write_shortcut(str(tmp_path / "tool.lnk"), "python.exe")


def test_write_shortcut_gives_up_at_once_without_powershell(tmp_path, monkeypatch):
    calls = []

    def missing(cmd, **kwargs):
        calls.append(cmd)
        raise FileNotFoundError("powershell")

    monkeypatch.setattr(host.subprocess, "run", missing)
    assert not host.write_shortcut(str(tmp_path / "tool.lnk"), "python.exe")
    assert len(calls) == 1
