"""Renaming a tool: `replaces` retires what the installer made under the old names.

PROTOCOL.md § Renaming a tool. Each case installs a tool of the fake tree under
its old names, rewrites the tool to advertise new ones, and checks that one
install (or one --check) leaves only the new ones behind.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from cli_tools_kit import ToolMetadata
from conftest import FAKE_TOOLS, _TOOL_TEMPLATE

POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="aliases, .desktop files and the "
                                "autostart symlink are the Linux artifacts")


@pytest.fixture(autouse=True)
def no_desktop_database(tmp_path_factory: pytest.TempPathFactory,
                        monkeypatch: pytest.MonkeyPatch) -> None:
    """update-desktop-database would add mimeinfo.cache to the sandbox's shortcut folder."""
    bin_dir = tmp_path_factory.mktemp("bin")
    stub = bin_dir / "update-desktop-database"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def _tools(gi) -> dict:
    return {t.alias or os.path.splitext(t.desktop_file)[0]: t
            for t in gi.discover_tools(run_pre=False)}


def _rename(tree: Path, folder: str, **changes) -> None:
    meta = dict(FAKE_TOOLS[folder], **changes)
    (tree / folder / "main.py").write_text(_TOOL_TEMPLATE.format(meta=meta), encoding="utf-8")


def _skill(home: Path, name: str, says: str) -> Path:
    path = home / ".claude" / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {says}\ndescription: x\n---\nbody\n", encoding="utf-8")
    return path


# --- the advertised field ------------------------------------------------------

def test_advertise_emits_replaces_only_when_set(capsys) -> None:
    from cli_tools_kit import advertise
    meta = ToolMetadata(name="X", desktop_file="x-kit.desktop", icon="x", desc="x",
                        tags=["CLI"], alias="x-kit")
    for value, expected in ((None, None), (["x"], ["x"])):
        with pytest.raises(SystemExit):
            advertise(ToolMetadata(**{**meta.__dict__, "replaces": value}))
        record = json.loads(capsys.readouterr().out)[0]
        assert record.get("replaces") == expected


def test_discovery_keeps_only_usable_former_names(tmp_path: Path) -> None:
    from cli_tools_kit import discovery
    script = tmp_path / "main.py"
    record = {"name": "X", "desktop_file": "x-kit.desktop", "icon": "x", "desc": "x",
              "tags": ["CLI"], "alias": "x-kit", "skill_name": "x-kit",
              "replaces": ["x", "x", "x-kit", "../up", ".hidden", "a/b", "", 3, "old.x"]}
    script.write_text(f"import json\nprint(json.dumps([{record!r}]))\n", encoding="utf-8")
    (entry,) = discovery.get_metadata_native(str(script), "misc")
    assert entry.replaces == ("x", "x-kit", "old.x")
    # Each kind is checked against its own current name, so "x-kit" retires nothing.


def test_a_tool_without_replaces_is_judged_as_before(engine) -> None:
    tool = _tools(engine)["clitool"]
    assert tool.replaces == ()
    assert engine.replaced_installs(tool) == []
    assert engine.retire_replaced(tool) == (True, "")


# --- alias, shortcut and autostart --------------------------------------------

@POSIX_ONLY
def test_a_renamed_alias_is_retired_by_the_install(engine, fake_tree: Path) -> None:
    assert engine.install_tool(_tools(engine)["clitool"], skip_deps=True)[0]
    _rename(fake_tree, "clitool", alias="clitool-kit", replaces=["clitool"])
    tool = _tools(engine)["clitool-kit"]
    assert engine.is_installed(tool) and engine.needs_update(tool)

    ok, out = engine.install_row(tool, skip_deps=True)
    assert ok, out
    assert "alias clitool retired" in out
    aliases = engine._load_aliases()
    assert "clitool" not in aliases and "clitool-kit" in aliases
    assert not engine.needs_update(tool)


@POSIX_ONLY
def test_a_renamed_shortcut_and_its_autostart_move_to_the_new_name(engine, fake_tree: Path) -> None:
    old = _tools(engine)["guitool"]
    assert engine.install_tool(old, skip_deps=True)[0]
    assert engine.enable_autostart(old)[0]
    _rename(fake_tree, "guitool", desktop_file="guitool-kit.desktop", replaces=["guitool"])
    tool = _tools(engine)["guitool-kit"]
    # Installed under the old name: --update-all and the screens treat it as installed.
    assert engine.is_installed(tool) and engine.needs_update(tool)
    assert not engine.is_autostart_enabled(tool)

    ok, out = engine.install_row(tool, skip_deps=True)
    assert ok, out
    assert sorted(os.listdir(engine.APPS_DIR)) == ["guitool-kit.desktop"]
    assert sorted(os.listdir(engine.AUTOSTART_DIR)) == ["guitool-kit.desktop"]
    assert engine.is_autostart_enabled(tool)
    assert not engine.needs_update(tool)


@POSIX_ONLY
def test_autostart_conditions_follow_the_rename(engine, fake_tree: Path) -> None:
    old = _tools(engine)["guitool"]._replace(autostart_conditions=["time_window"])
    window = {"time_window": {"from": "06:00", "to": "12:00"}}
    assert engine.install_tool(old, skip_deps=True)[0]
    engine.set_autostart_conditions(old, window)
    assert engine.enable_autostart(old)[0]
    _rename(fake_tree, "guitool", desktop_file="guitool-kit.desktop", replaces=["guitool"],
            autostart_conditions=["time_window"])
    tool = _tools(engine)["guitool-kit"]

    assert engine.install_row(tool, skip_deps=True)[0]
    assert engine.get_autostart_conditions(tool) == window
    assert engine.get_autostart_conditions(old) == {}
    entry = Path(engine.get_autostart_path(tool))
    assert not entry.is_symlink() and "X-CliToolsKit-Gated=true" in entry.read_text()
    assert not os.path.lexists(engine.get_autostart_path(old))


@POSIX_ONLY
def test_a_former_name_of_another_script_is_kept(engine, fake_tree: Path) -> None:
    """An alias called like a former name but starting another tool is not this tool's."""
    assert engine.install_tool(_tools(engine)["crontool"], skip_deps=True)[0]
    assert engine.install_tool(_tools(engine)["clitool"], skip_deps=True)[0]
    _rename(fake_tree, "clitool", alias="clitool-kit", replaces=["clitool", "crontool"])
    tool = _tools(engine)["clitool-kit"]

    assert engine.install_row(tool, skip_deps=True)[0]
    assert {"crontool", "clitool-kit"} <= set(engine._load_aliases())
    assert "clitool" not in engine._load_aliases()


@POSIX_ONLY
def test_a_former_name_another_row_uses_now_is_kept(engine, fake_tree: Path) -> None:
    """Two records of one script: the name one gave up and the other took stays."""
    assert engine.install_tool(_tools(engine)["clitool"], skip_deps=True)[0]
    _rename(fake_tree, "clitool", alias="clitool-kit", replaces=["clitool"])
    second = dict(FAKE_TOOLS["clitool"], name="Second")      # alias clitool
    first = dict(FAKE_TOOLS["clitool"], alias="clitool-kit", replaces=["clitool"])
    (fake_tree / "clitool" / "main.py").write_text(
        _TOOL_TEMPLATE.format(meta=first).replace("print(json.dumps([META]))",
                                                  f"print(json.dumps([META, {second!r}]))"),
        encoding="utf-8")
    tool = _tools(engine)["clitool-kit"]

    assert engine.former_names(tool) == []
    assert engine.install_row(tool, skip_deps=True)[0]
    assert {"clitool", "clitool-kit"} <= set(engine._load_aliases())


@POSIX_ONLY
def test_removing_a_renamed_tool_removes_the_old_names_too(engine, fake_tree: Path) -> None:
    old = _tools(engine)["guitool"]
    assert engine.install_tool(old, skip_deps=True)[0]
    assert engine.enable_autostart(old)[0]
    _rename(fake_tree, "guitool", desktop_file="guitool-kit.desktop", replaces=["guitool"])
    tool = _tools(engine)["guitool-kit"]

    ok, out = engine.remove_row(tool)
    assert ok, out
    assert os.listdir(engine.APPS_DIR) == []
    assert not os.listdir(engine.AUTOSTART_DIR)
    assert not engine.is_installed(tool)


# --- skills ------------------------------------------------------------------

def _renamed_skilltool(engine, fake_tree: Path):
    _rename(fake_tree, "skilltool", name="Skilltool-kit", alias="skilltool-kit",
            skill_name="skilltool-kit", replaces=["skilltool"])
    return _tools(engine)["skilltool-kit"]


def test_the_claude_target_moves_a_renamed_skill(engine, fake_tree: Path,
                                                 sandbox_home: Path) -> None:
    from cli_tools_kit import tui_installer
    old = _skill(sandbox_home, "skilltool", "skilltool")
    tool = _renamed_skilltool(engine, fake_tree)
    (target,) = [t for t in tui_installer.default_targets() if t.key == "claude"]
    assert target.installed(tool) and target.stale(tool)

    ok, out = target.install(tool)
    assert ok, out
    assert "skill skilltool retired" in out
    assert not old.parent.exists()
    assert (sandbox_home / ".claude" / "skills" / "skilltool-kit" / "SKILL.md").exists()
    assert target.installed(tool) and not target.stale(tool)


def test_a_skill_that_only_shares_the_old_name_is_left_alone(engine, fake_tree: Path,
                                                             sandbox_home: Path) -> None:
    from cli_tools_kit import tui_installer
    theirs = _skill(sandbox_home, "skilltool", "something-else")
    tool = _renamed_skilltool(engine, fake_tree)
    (target,) = [t for t in tui_installer.default_targets() if t.key == "claude"]
    assert not target.installed(tool)

    assert target.install(tool)[0]
    assert theirs.exists()
    ok, msg = engine.retire_skill(tool, "skilltool")
    assert not ok and "left as it is" in msg and theirs.exists()


def test_the_opencode_target_retires_its_own_old_copy(engine, fake_tree: Path,
                                                      sandbox_home: Path) -> None:
    from cli_tools_kit import tui_installer
    target = tui_installer.with_replaces(tui_installer.opencode_target())
    ok, out = target.install(_tools(engine)["skilltool"])
    assert ok and "copied the skill" in out, out
    tool = _renamed_skilltool(engine, fake_tree)
    old_own = Path(tui_installer._opencode_own_dir(tool._replace(skill_name="skilltool")))
    assert old_own.is_dir() and target.installed(tool) and target.stale(tool)

    ok, out = target.install(tool)
    assert ok, out
    assert not old_own.exists()
    assert "skilltool" not in tui_installer._opencode_marks()
    assert target.installed(tool) and not target.stale(tool)


def test_the_opencode_target_ignores_an_old_copy_in_the_shared_dirs(
        engine, fake_tree: Path, sandbox_home: Path) -> None:
    from cli_tools_kit import tui_installer
    shared = _skill(sandbox_home, "skilltool", "skilltool")
    tool = _renamed_skilltool(engine, fake_tree)
    target = tui_installer.with_replaces(tui_installer.opencode_target())
    assert tui_installer._former_skills(target, tool) == []
    assert not target.installed(tool)
    assert shared.exists()


def test_a_wrapper_target_without_retire_is_unchanged(engine) -> None:
    from cli_tools_kit import tui_installer
    target = tui_installer.SkillTarget(key="x", label="x", installed=lambda t: False,
                                       install=lambda t: (True, ""),
                                       uninstall=lambda t: (True, ""))
    assert tui_installer.with_replaces(target) is target
    wrapped = tui_installer.with_replaces(tui_installer.claude_target())
    assert tui_installer.with_replaces(wrapped) is wrapped


def test_uninstalling_removes_the_old_skill_too(engine, fake_tree: Path,
                                                sandbox_home: Path) -> None:
    from cli_tools_kit import tui_installer
    old = _skill(sandbox_home, "skilltool", "skilltool")
    tool = _renamed_skilltool(engine, fake_tree)
    (target,) = [t for t in tui_installer.default_targets() if t.key == "claude"]

    ok, out = target.uninstall(tool)
    assert ok, out
    assert not old.parent.exists()
    assert not target.installed(tool)


# --- one login-time --check does all of it --------------------------------------

@POSIX_ONLY
def test_check_finishes_a_rename_in_one_run(engine, fake_tree: Path, sandbox_home: Path,
                                            monkeypatch) -> None:
    monkeypatch.setattr(engine, "_notify_send", lambda *a, **k: None)
    tools = _tools(engine)
    for name in ("clitool", "guitool", "skilltool"):
        assert engine.install_tool(tools[name], skip_deps=True)[0]
    assert engine.enable_autostart(tools["guitool"])[0]
    _skill(sandbox_home, "skilltool", "skilltool")
    _rename(fake_tree, "clitool", alias="clitool-kit", replaces=["clitool"])
    _rename(fake_tree, "guitool", desktop_file="guitool-kit.desktop", replaces=["guitool"])
    _renamed_skilltool(engine, fake_tree)

    assert engine.cli_check() == 0
    assert sorted(engine._load_aliases()) == ["clitool-kit", "skilltool-kit"]
    assert sorted(os.listdir(engine.APPS_DIR)) == ["guitool-kit.desktop"]
    assert sorted(os.listdir(engine.AUTOSTART_DIR)) == ["guitool-kit.desktop"]
    assert sorted(os.listdir(sandbox_home / ".claude" / "skills")) == ["skilltool-kit"]
    log = Path(engine.CHECK_LOG).read_text()
    assert "FAILED" not in log and "skill skilltool retired" in log
    for name in ("Clitool", "Guitool", "Skilltool"):   # crontool was never installed
        assert f"new tool  {name}" not in log


def test_replaces_survives_the_advertise_cache(engine, fake_tree: Path) -> None:
    _rename(fake_tree, "clitool", alias="clitool-kit", replaces=["clitool"])
    assert _tools(engine)["clitool-kit"].replaces == ("clitool",)
    assert _tools(engine)["clitool-kit"].replaces == ("clitool",)   # answered from the cache


def test_protocol_documents_replaces() -> None:
    root = Path(__file__).resolve().parent.parent
    protocol = (root / "PROTOCOL.md").read_text(encoding="utf-8")
    assert "| `replaces` |" in protocol and "## Renaming a tool" in protocol
