"""Claude Code hooks per tool: the settings.json edit, the register, discovery,
the validator and the screens' Hook column.

No real settings.json is read or written: conftest's no_real_harnesses moves
every hook target's settings.json and the register into a temp directory.
"""

from __future__ import annotations

import json
import os
import queue
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_tools_kit import ToolMetadata, claude_hooks, discovery
from cli_tools_kit import gui_installer as gi
from cli_tools_kit import tui_installer as tui
from cli_tools_kit.claude_hooks import HookSpec
from cli_tools_kit.gui_installer import ToolEntry
from cli_tools_kit.testing import validate_advertise

ARGV = ["/venv/bin/python", "/repo/host banner/host_banner.py", "--session-start"]
COMMAND = "/venv/bin/python '/repo/host banner/host_banner.py' --session-start"
SPEC = HookSpec("SessionStart", "", COMMAND, 0)
HAND = {"type": "command", "command": "echo hand-written"}


def _tool(name: str = "banner", specs=(SPEC,)) -> ToolEntry:
    return ToolEntry(
        name=name, desktop_file=f"{name}.desktop", script_path=f"/x/{name}/main.py", args=[],
        icon="system-run", description="", terminal=False, category="", capability="cli",
        tags=["CLI"], alias=name, claude_hooks=tuple(specs))


@pytest.fixture
def settings(no_real_harnesses: Path) -> Path:
    path = claude_hooks.claude_settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def target(settings: Path) -> claude_hooks.HookTarget:
    return claude_hooks.claude_code_target()


def _seed(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o640)


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# --- the sandbox ---------------------------------------------------------------

def test_no_test_reaches_the_real_settings_or_register(no_real_harnesses: Path) -> None:
    assert no_real_harnesses in claude_hooks.claude_settings_file().parents
    assert no_real_harnesses in claude_hooks.claude_settings_file("~/.claude-work").parents
    assert no_real_harnesses in claude_hooks.register_file().parents


# --- advertised specs ------------------------------------------------------------

def test_parse_joins_the_argv_with_shell_quoting_and_drops_bad_items() -> None:
    specs = claude_hooks.parse_advertised([
        {"event": "SessionStart", "command": ARGV},
        {"event": "PreToolUse", "matcher": "Bash", "command": ARGV, "timeout": 5},
        {"event": "SessionStart", "command": ARGV},                # a duplicate
        {"event": "NoSuchEvent", "command": ARGV},
        {"event": ["Stop"], "command": ARGV},                 # not a string
        {"event": "Stop", "command": ["python", "x.py"]},          # relative
        {"event": "Stop", "command": ARGV, "timeout": True},
        "not an object",
    ])
    assert specs == (SPEC, HookSpec("PreToolUse", "Bash", COMMAND, 5))
    assert claude_hooks.parse_advertised(None) == ()


@pytest.mark.parametrize("event", ["SessionStart", "SessionEnd", "UserPromptSubmit",
                                   "PreToolUse", "PostToolUse", "Notification", "Stop",
                                   "SubagentStop", "PreCompact"])
def test_the_common_events_are_known(event: str) -> None:
    assert event in claude_hooks.EVENTS


def test_validator_checks_claude_hooks() -> None:
    record = {"name": "Banner", "desktop_file": "banner.desktop", "icon": "x", "desc": "d",
              "tags": ["CLI"], "alias": "banner",
              "claude_hooks": [{"event": "SessionStart", "command": ARGV}]}
    assert validate_advertise([record]) == []
    record["claude_hooks"] = [{"event": "Sessionstart", "command": ["python", "b.py"],
                               "timeout": 0}]
    errors = validate_advertise([record])
    assert any("unknown event" in e for e in errors)
    assert any("absolute paths" in e for e in errors)
    assert any("timeout" in e for e in errors)
    record["claude_hooks"] = [{"event": {"Stop": 1}, "command": ARGV}]
    assert any("unknown event" in e for e in validate_advertise([record]))


def test_advertise_emits_claude_hooks_only_when_set(capsys) -> None:
    from cli_tools_kit import advertise
    plain = ToolMetadata(name="Banner", desktop_file="banner.desktop", icon="x", desc="d",
                         tags=["CLI"], alias="banner")
    with pytest.raises(SystemExit):
        advertise(plain)
    assert "claude_hooks" not in json.loads(capsys.readouterr().out)[0]
    hooks = [{"event": "SessionStart", "command": ARGV}]
    with pytest.raises(SystemExit):
        advertise(ToolMetadata(**{**plain.__dict__, "claude_hooks": hooks}))
    assert json.loads(capsys.readouterr().out)[0]["claude_hooks"] == hooks


def test_discovery_reads_the_hooks_and_the_cache_keeps_them(engine, fake_tree: Path,
                                                            monkeypatch) -> None:
    folder = fake_tree / "banner"
    folder.mkdir()
    meta = {"name": "Banner", "desktop_file": "banner.desktop", "icon": "x", "desc": "d",
            "tags": ["CLI"], "alias": "banner",
            "claude_hooks": [{"event": "SessionStart", "command": ARGV},
                             {"event": "Bogus", "command": ARGV}]}
    (folder / "main.py").write_text(
        f"import json, sys\nprint(json.dumps([{meta!r}]))\n", encoding="utf-8")
    (folder / "requirements.txt").write_text("", encoding="utf-8")
    first = {t.alias: t for t in engine.discover_tools(run_pre=False)}
    assert first["banner"].claude_hooks == (SPEC,)
    probed = []
    monkeypatch.setattr(discovery, "get_metadata_native",
                        lambda *a: probed.append(a) or [])
    second = {t.alias: t for t in engine.discover_tools(run_pre=False)}
    assert probed == []
    assert second["banner"].claude_hooks == (SPEC,)
    assert isinstance(second["banner"].claude_hooks[0], HookSpec)


# --- the settings.json edit ------------------------------------------------------

def test_install_merges_and_keeps_every_other_key(settings: Path, target) -> None:
    _seed(settings, {"model": "opus", "env": {"A": "1"},
                     "hooks": {"SessionStart": [{"hooks": [HAND]}]}, "theme": "dark"})
    assert claude_hooks.apply_target("banner", [SPEC], True, target)[0]
    data = _read(settings)
    assert list(data) == ["model", "env", "hooks", "theme"]
    assert data["env"] == {"A": "1"}
    assert data["hooks"]["SessionStart"] == [
        {"hooks": [HAND]}, {"hooks": [{"type": "command", "command": COMMAND}]}]
    if os.name != "nt":   # Windows has no POSIX file modes
        assert stat.S_IMODE(settings.stat().st_mode) == 0o640
    assert claude_hooks.installed_with("banner", [target]) == [target]


def test_install_is_idempotent(settings: Path, target) -> None:
    _seed(settings, {})
    claude_hooks.apply_target("banner", [SPEC], True, target)
    before = settings.read_bytes()
    stamp = settings.stat().st_mtime_ns
    assert not claude_hooks.needs_change("banner", [SPEC], True, target, True)
    assert claude_hooks.apply("banner", [SPEC], True, [target]) == {
        "installed": 0, "removed": 0, "errors": 0}
    claude_hooks.apply_target("banner", [SPEC], True, target)
    assert settings.read_bytes() == before and settings.stat().st_mtime_ns == stamp
    assert len(_read(settings)["hooks"]["SessionStart"]) == 1
    assert len(claude_hooks.load_register()["banner"]) == 1


def test_a_missing_settings_file_is_created_private(settings: Path, target) -> None:
    assert not settings.exists()
    claude_hooks.apply_target("banner", [SPEC], True, target)
    if os.name != "nt":
        assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    assert not settings.with_name("settings.json" + claude_hooks.BACKUP_SUFFIX).exists()


def test_the_first_write_keeps_one_backup(settings: Path, target) -> None:
    _seed(settings, {"model": "opus"})
    original = settings.read_bytes()
    claude_hooks.apply_target("banner", [SPEC], True, target)
    backup = settings.with_name("settings.json" + claude_hooks.BACKUP_SUFFIX)
    assert backup.read_bytes() == original
    if os.name != "nt":
        assert stat.S_IMODE(backup.stat().st_mode) == 0o640
    claude_hooks.apply_target("banner", [SPEC], False, target)
    assert backup.read_bytes() == original


def test_install_then_uninstall_restores_a_file_without_hooks(settings: Path, target) -> None:
    _seed(settings, {"model": "opus", "permissions": {"allow": []}})
    before = _read(settings)
    claude_hooks.apply_target("banner", [SPEC], True, target)
    claude_hooks.apply_target("banner", [SPEC], False, target)
    assert _read(settings) == before
    assert "banner" not in claude_hooks.load_register()


def test_uninstall_leaves_hand_written_hooks_alone(settings: Path, target) -> None:
    hand_same_group = {"hooks": [HAND]}
    _seed(settings, {"hooks": {"SessionStart": [hand_same_group],
                               "Stop": [{"hooks": [{"type": "command", "command": "x"}]}]}})
    claude_hooks.apply_target("banner", [SPEC], True, target)
    # Someone moves the kit's hook into their own group by hand, next to theirs.
    data = _read(settings)
    data["hooks"]["SessionStart"] = [{"hooks": [HAND, {"type": "command",
                                                       "command": COMMAND}]}]
    settings.write_text(json.dumps(data), encoding="utf-8")
    claude_hooks.apply_target("banner", [SPEC], False, target)
    assert _read(settings)["hooks"] == {
        "SessionStart": [{"hooks": [HAND]}],
        "Stop": [{"hooks": [{"type": "command", "command": "x"}]}]}


def test_an_identical_hook_written_by_hand_is_not_taken_over(settings: Path, target) -> None:
    mine = {"type": "command", "command": COMMAND}
    _seed(settings, {"hooks": {"SessionStart": [{"hooks": [mine]}]}})
    ok, out = claude_hooks.apply_target("banner", [SPEC], True, target)
    assert ok and "left alone" in out
    assert "banner" not in claude_hooks.load_register()
    assert claude_hooks.installed_with("banner", [target]) == []
    claude_hooks.apply_target("banner", [SPEC], False, target)
    assert _read(settings)["hooks"]["SessionStart"] == [{"hooks": [mine]}]


def test_a_registered_hook_gone_from_the_settings_counts_as_not_installed(
        settings: Path, target) -> None:
    _seed(settings, {})
    claude_hooks.apply_target("banner", [SPEC], True, target)
    _seed(settings, {"model": "opus"})                    # removed by hand
    assert claude_hooks.installed_with("banner", [target]) == []
    assert claude_hooks.load_register()["banner"]         # reading changes nothing
    # The next apply of a box that was ticked drops it and adds nothing.
    assert claude_hooks.needs_change("banner", [SPEC], True, target, add_missing=False)
    assert claude_hooks.apply_target("banner", [SPEC], True, target, add_missing=False)[0]
    assert "banner" not in claude_hooks.load_register()
    assert _read(settings) == {"model": "opus"}


def test_a_changed_command_replaces_the_old_entry(settings: Path, target) -> None:
    _seed(settings, {})
    claude_hooks.apply_target("banner", [SPEC], True, target)
    moved = SPEC._replace(command="/venv/bin/python /new/host_banner.py --session-start")
    assert claude_hooks.needs_change("banner", [moved], True, target, add_missing=False)
    claude_hooks.apply("banner", [moved], True, [target], add_missing=False)
    groups = _read(settings)["hooks"]["SessionStart"]
    assert [g["hooks"][0]["command"] for g in groups] == [moved.command]
    assert claude_hooks.registered("banner", "claude") == [moved.key]


def test_a_changed_timeout_is_updated_in_place(settings: Path, target) -> None:
    _seed(settings, {})
    claude_hooks.apply_target("banner", [SPEC], True, target)
    longer = SPEC._replace(timeout=5)
    assert claude_hooks.needs_change("banner", [longer], True, target, add_missing=False)
    claude_hooks.apply("banner", [longer], True, [target], add_missing=False)
    assert _read(settings)["hooks"]["SessionStart"] == [
        {"hooks": [{"type": "command", "command": COMMAND, "timeout": 5}]}]


def test_a_matcher_goes_into_the_group(settings: Path, target) -> None:
    spec = HookSpec("PreToolUse", "Bash", COMMAND, 10)
    claude_hooks.apply_target("banner", [spec], True, target)
    assert _read(settings)["hooks"]["PreToolUse"] == [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": COMMAND, "timeout": 10}]}]
    claude_hooks.apply_target("banner", [spec], False, target)
    assert _read(settings) == {}


def test_a_box_that_was_ticked_adds_no_new_harness(settings: Path, target) -> None:
    assert not claude_hooks.needs_change("banner", [SPEC], True, target, add_missing=False)
    assert claude_hooks.apply("banner", [SPEC], True, [target], add_missing=False) == {
        "installed": 0, "removed": 0, "errors": 0}
    assert not settings.exists()


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", '{"hooks": []}', '{"hooks": null}',
                                  '{"hooks": {"SessionStart": null}}',
                                  '{"hooks": {"Stop": {"hooks": []}}}'])
def test_a_bad_settings_file_is_left_unchanged(settings: Path, target, text: str) -> None:
    settings.write_text(text, encoding="utf-8")
    lines = []
    counts = claude_hooks.apply("banner", [SPEC], True, [target],
                                log=lambda msg, tag="info": lines.append((msg, tag)))
    assert counts["errors"] == 1 and lines[0][1] == "error"
    assert settings.read_text(encoding="utf-8") == text
    assert "banner" not in claude_hooks.load_register()


def test_a_group_whose_hooks_is_not_a_list_is_kept_and_skipped(settings: Path, target) -> None:
    odd = {"matcher": "startup", "hooks": 5}
    settings.write_text(json.dumps({"hooks": {"SessionStart": [odd]}}), encoding="utf-8")
    counts = claude_hooks.apply("banner", [SPEC], True, [target], log=lambda *a, **k: None)
    assert counts["errors"] == 0
    groups = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
    assert groups[0] == odd and len(groups) == 2


def test_a_failed_write_keeps_the_old_file_and_no_temp_file(settings: Path, target,
                                                             monkeypatch) -> None:
    _seed(settings, {"model": "opus"})
    before = settings.read_bytes()

    def broken(*_a):
        raise OSError("disk full")
    monkeypatch.setattr(claude_hooks.os, "replace", broken)
    counts = claude_hooks.apply("banner", [SPEC], True, [target], log=lambda *a: None)
    assert counts["errors"] == 1
    assert settings.read_bytes() == before
    assert sorted(p.name for p in settings.parent.iterdir()) == [
        "settings.json", "settings.json" + claude_hooks.BACKUP_SUFFIX]


def test_a_symlinked_settings_file_stays_a_symlink(settings: Path, target,
                                                   tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    _seed(real, {"model": "opus"})
    try:
        settings.symlink_to(real)
    except OSError as exc:
        pytest.skip(f"cannot create symlinks: {exc}")
    claude_hooks.apply_target("banner", [SPEC], True, target)
    assert settings.is_symlink()
    assert _read(real)["hooks"]["SessionStart"]


def test_reading_the_state_writes_nothing(settings: Path, target) -> None:
    _seed(settings, {})
    claude_hooks.apply_target("banner", [SPEC], True, target)
    _seed(settings, {})
    files = [settings, claude_hooks.register_file()]
    stamps = [p.stat().st_mtime_ns for p in files]
    claude_hooks.installed_with("banner", [target])
    claude_hooks.needs_change("banner", [SPEC], True, target, False)
    tui.default_rows([_tool()], preselect=False, hook_targets=[target])
    assert [p.stat().st_mtime_ns for p in files] == stamps


def test_the_register_is_kept_per_target(settings: Path, target, no_real_harnesses) -> None:
    other = claude_hooks.claude_code_target("~/.claude-work", key="work", label="Work")
    claude_hooks.apply("banner", [SPEC], True, [target, other])
    assert {e["target"] for e in claude_hooks.load_register()["banner"]} == {"claude", "work"}
    claude_hooks.apply("banner", [SPEC], False, [other])
    assert claude_hooks.registered("banner", "claude") == [SPEC.key]
    assert claude_hooks.registered("banner", "work") == []


# --- the screens ------------------------------------------------------------------

def test_tui_plans_hook_steps_like_mcp(settings: Path, target, monkeypatch) -> None:
    monkeypatch.setattr(gi, "is_installed", lambda t: True)
    monkeypatch.setattr(gi, "needs_update", lambda t: False)
    monkeypatch.setattr(gi, "refresh_desktop_database", lambda: None)
    row = tui.Row(_tool(), install=True, skill=False, hook=True)
    assert tui.plan([row], [], set(), hook_targets=[target], hook_active=set()) == []
    steps = tui.plan([row], [], set(), hook_targets=[target], hook_active={"claude"})
    assert [(s.kind, s.target.key) for s in steps] == [("hook_install", "claude")]
    result = tui.execute(steps, lambda _m: None)
    assert result.get("hook_install") == 1
    assert "1 hook sets written" in tui.summary(result)
    row.hook_was, row.hook = True, False
    steps = tui.plan([row], [], set(), hook_targets=[target], hook_active=set())
    assert [s.kind for s in steps] == ["hook_remove"]
    tui.execute(steps, lambda _m: None)
    assert _read(settings) == {}


def test_tui_shows_the_command(settings: Path) -> None:
    assert tui.hook_line(_tool()) == f"Hook SessionStart: {COMMAND}"
    assert tui.hook_line(_tool(specs=())) == ""


def test_headless_apply_writes_hooks_only_with_hook_target(settings: Path, target,
                                                           monkeypatch) -> None:
    monkeypatch.setattr(gi, "is_installed", lambda t: True)
    monkeypatch.setattr(gi, "needs_update", lambda t: False)
    monkeypatch.setattr(gi, "refresh_desktop_database", lambda: None)
    assert tui.apply_headless([_tool()], "banner", "none", hook_targets=[target]) == 0
    assert not settings.exists()
    assert tui.apply_headless([_tool()], "banner", "none", hook_keys="nope",
                              hook_targets=[target]) == 2
    assert tui.apply_headless([_tool()], "banner", "none", hook_keys="claude",
                              hook_targets=[target]) == 0
    assert _read(settings)["hooks"]["SessionStart"]


def test_gui_apply_writes_hooks_only_from_a_box_ticked_now(settings: Path, target,
                                                           monkeypatch) -> None:
    pytest.importorskip("tkinter")
    from cli_tools_kit import install
    monkeypatch.setattr(install, "is_installed", lambda t: True)
    monkeypatch.setattr(install, "needs_update", lambda t: False)
    monkeypatch.setattr(install, "refresh_desktop_database", lambda: None)
    tool = _tool()
    key = f"{tool.category}_{tool.name}"
    app = SimpleNamespace(tools=[tool], _extract_hint_from_output=lambda _o: None,
                          _targets=lambda: ([], []), _hook_targets=lambda: [target])

    def run(state: bool, was: bool) -> dict:
        events: queue.Queue = queue.Queue()
        gi.InstallerApp._apply_worker(app, {key: True}, {}, {}, events,
                                      hook_state={key: state}, hook_was={key: was})
        while not events.empty():
            item = events.get()
        return item[1]

    run(True, True)
    assert not settings.exists()
    assert run(True, False)["hook_installed"] == 1
    assert claude_hooks.installed_with(tool.name, [target]) == [target]
    run(False, False)
    assert claude_hooks.installed_with(tool.name, [target]) == [target]
    assert run(False, True)["hook_removed"] == 1
    assert _read(settings) == {}


def test_window_builds_the_hook_cell(settings: Path, target, sandbox_home: Path,
                                     tmp_path: Path, monkeypatch) -> None:
    tkinter = pytest.importorskip("tkinter")
    try:
        root = tkinter.Tk()
    except tkinter.TclError as exc:
        pytest.skip(f"no display: {exc}")
    errors: list = []
    root.report_callback_exception = lambda *exc: errors.append(exc)
    from cli_tools_kit import state
    monkeypatch.setattr(state, "HOOK_TARGETS", [target])
    claude_hooks.apply_target("banner", [SPEC], True, target)
    script = tmp_path / "banner" / "main.py"
    script.parent.mkdir()
    script.write_text("", encoding="utf-8")
    tool = _tool()._replace(script_path=str(script), category="Smoke")
    plain = _tool(name="plain", specs=())._replace(script_path=str(script), category="Smoke")
    try:
        app = gi.InstallerApp(root, [tool, plain])
        root.update()
        assert errors == []
        assert ("hook", 55) in gi.RIGHT_COLS
        assert set(app.hook_vars) == {"Smoke_banner"}
        assert app.hook_vars["Smoke_banner"].get() and app.hook_was["Smoke_banner"]
    finally:
        root.destroy()
