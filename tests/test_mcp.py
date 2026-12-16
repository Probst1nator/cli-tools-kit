"""MCP servers and skills per agent harness: the JSONC edit, the two built-in
MCP targets, the opencode skill target, and the screens' MCP rules.

No real harness runs: conftest's no_real_harnesses moves opencode's config to
a temp dir and replaces `claude` with a fake that edits a temp .claude.json.
"""

from __future__ import annotations

import json
import os
import queue
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List

import pytest

from cli_tools_kit import discovery, jsonc, mcp_servers, state
from cli_tools_kit import gui_installer as gi
from cli_tools_kit import tui_installer as tui
from cli_tools_kit.gui_installer import ToolEntry
from cli_tools_kit.testing import validate_advertise

ARGV = ["/venv/bin/python", "/repo/mcp_server/server.py"]


def _tool(name: str = "esc", mcp: str = "esc", argv=tuple(ARGV), skill: str = "") -> ToolEntry:
    return ToolEntry(
        name=name, desktop_file=f"{name}.desktop", script_path=f"/x/{name}/main.py", args=[],
        icon="system-run", description="", terminal=False, category="", capability="cli",
        tags=["CLI"], alias=name, skill_name=skill, mcp_name=mcp, mcp_command=tuple(argv))


# --- jsonc ---------------------------------------------------------------------

OPENCODE = """{
  // my settings
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "other": {"type": "local", "command": ["x"]}, /* keep me */
    "esc": {
      "type": "local",
      "command": ["/venv/bin/python", "/repo/mcp_server/server.py"]
    }
  },
}
"""


def test_jsonc_reads_comments_and_trailing_commas() -> None:
    data = jsonc.loads(OPENCODE)
    assert data["mcp"]["esc"]["command"] == ARGV
    assert jsonc.loads('{"url": "http://a//b", "s": "/* no */"}') == {
        "url": "http://a//b", "s": "/* no */"}


@pytest.mark.parametrize("text, expected", [
    ('{"mcp": {"esc": 1, "b": 2}}', {"mcp": {"b": 2}}),
    ('{"mcp": {"a": 1, "esc": [1, {"x": 2}]}}', {"mcp": {"a": 1}}),
    ('{"mcp": {"a": 1, "esc": 2,}}', {"mcp": {"a": 1}}),
    ('{"mcp": {"esc": {"type": "local"}}}', {"mcp": {}}),
])
def test_remove_member_keeps_the_rest_valid(text: str, expected: dict) -> None:
    assert jsonc.loads(jsonc.remove_member(text, ["mcp", "esc"])) == expected


def test_remove_member_keeps_comments_and_drops_whole_lines() -> None:
    out = jsonc.remove_member(OPENCODE, ["mcp", "esc"])
    assert "// my settings" in out and "/* keep me */" in out
    assert '"esc"' not in out and "server.py" not in out
    assert jsonc.loads(out)["mcp"] == {"other": {"type": "local", "command": ["x"]}}
    assert jsonc.remove_member(OPENCODE, ["mcp", "absent"]) is None
    assert jsonc.remove_member('{"x": 1}', ["mcp", "esc"]) is None


# --- opencode MCP target ---------------------------------------------------------

@pytest.fixture
def opencode_dir(no_real_harnesses: Path) -> Path:
    folder = no_real_harnesses / "opencode"
    folder.mkdir()
    return folder


def test_opencode_reads_the_file_opencode_writes(opencode_dir: Path) -> None:
    assert mcp_servers.opencode_config_file() == opencode_dir / "opencode.json"
    (opencode_dir / "opencode.jsonc").write_text(OPENCODE)
    assert mcp_servers.opencode_config_file() == opencode_dir / "opencode.jsonc"
    target = mcp_servers.opencode_target()
    assert target.registered() == {"other": ["x"], "esc": ARGV}


def test_an_unreadable_config_is_an_error_not_an_empty_one(opencode_dir: Path,
                                                            monkeypatch) -> None:
    config = opencode_dir / "opencode.json"
    config.write_text("{ broken")
    target = mcp_servers.opencode_target()
    with pytest.raises(mcp_servers.McpError):
        target.registered()
    assert mcp_servers.registered_with("esc", [target]) == []
    config.write_text(OPENCODE)
    assert "esc" in target.registered()
    config.write_text("{ half written")
    assert "esc" in target.registered()      # the last answer, while the file is rewritten


def test_an_unchanged_config_is_parsed_once(opencode_dir: Path, monkeypatch) -> None:
    config = opencode_dir / "opencode.json"
    config.write_text(OPENCODE)
    parsed: list = []
    real = mcp_servers._opencode_parse
    monkeypatch.setattr(mcp_servers, "_opencode_parse",
                        lambda text: parsed.append(1) or real(text))
    target = mcp_servers.opencode_target()
    assert target.registered() == target.registered()
    assert len(parsed) == 1
    config.write_text(OPENCODE.replace('"other"', '"another"'))
    assert "another" in target.registered() and len(parsed) == 2


def test_opencode_uninstall_keeps_a_symlinked_config_a_symlink(opencode_dir: Path,
                                                               tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "opencode.json"
    real.parent.mkdir()
    real.write_text(OPENCODE)
    try:
        (opencode_dir / "opencode.json").symlink_to(real)
    except OSError as exc:  # Windows without the symlink privilege
        pytest.skip(f"cannot create symlinks: {exc}")
    assert mcp_servers.opencode_target().uninstall("esc")[0]
    assert (opencode_dir / "opencode.json").is_symlink()
    assert "esc" not in jsonc.loads(real.read_text())["mcp"]
    assert [p.name for p in real.parent.iterdir()] == ["opencode.json"]


@pytest.mark.parametrize("have, want, add_missing, expected", [
    (None, True, True, "install"),
    (None, True, False, None),
    (ARGV, True, False, None),
    (["/old"], True, False, "install"),
    (ARGV, False, False, "remove"),
    (None, False, True, None),
])
def test_action(have, want, add_missing, expected) -> None:
    assert mcp_servers.action(have, ARGV, want, add_missing) == expected


def test_action_reports_an_unrecorded_server_with_the_same_command() -> None:
    assert mcp_servers.action(ARGV, ARGV, True, True, ours=False) == "foreign"
    assert mcp_servers.action(ARGV, ARGV, True, False, ours=False) is None
    assert mcp_servers.action(["/old"], ARGV, True, False, ours=False) is None   # box was ticked
    assert mcp_servers.action(["/old"], ARGV, True, True, ours=False) == "foreign"
    assert mcp_servers.action(ARGV, ARGV, True, True, ours=True) is None


def test_opencode_install_runs_mcp_add_and_uninstall_edits_the_file(
        opencode_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = opencode_dir / "opencode.jsonc"
    config.write_text(OPENCODE.replace('"esc"', '"old"'))
    os.chmod(config, 0o600)
    calls: List[List[str]] = []

    def fake_run(argv, env=None, timeout=60):
        calls.append(argv)
        data = jsonc.loads(config.read_text())
        name, command = argv[4], argv[6:]
        data["mcp"][name] = {"type": "local", "command": command}
        config.write_text(json.dumps(data))
        return SimpleNamespace(returncode=0, stdout="added", stderr="")
    monkeypatch.setattr(mcp_servers, "_opencode_exe", lambda: "/bin/opencode")
    monkeypatch.setattr(mcp_servers, "_run", fake_run)
    target = mcp_servers.opencode_target()

    assert target.install("esc", ARGV) == (True, "added")
    assert calls == [["/bin/opencode", "mcp", "add", "--pure", "esc", "--", *ARGV]]
    assert target.install("esc", ARGV)[0] and len(calls) == 1   # already current

    config.write_text(OPENCODE)
    ok, _ = target.uninstall("esc")
    assert ok and "esc" not in target.registered()
    assert "// my settings" in config.read_text()
    if os.name != "nt":   # Windows has no POSIX file modes
        assert config.stat().st_mode & 0o777 == 0o600
    assert target.uninstall("esc") == (True, "esc is not registered")


# --- Claude Code MCP target --------------------------------------------------------

@pytest.fixture
def fake_claude_mcp(no_real_harnesses: Path, monkeypatch: pytest.MonkeyPatch):
    """`claude mcp add-json|remove -s user` against the temp .claude.json."""
    config = no_real_harnesses / "claude.json"
    config.write_text(json.dumps({"numStartups": 3, "mcpServers": {}}))
    calls: List[List[str]] = []

    def fake(args):
        calls.append(args)
        data = json.loads(config.read_text())
        if args[0] == "add-json":
            data["mcpServers"][args[3]] = json.loads(args[4])
        elif args[0] == "remove":
            del data["mcpServers"][args[3]]
        config.write_text(json.dumps(data))
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(mcp_servers, "_claude", fake)
    return config, calls


def test_claude_target_adds_replaces_and_removes(fake_claude_mcp) -> None:
    config, calls = fake_claude_mcp
    target = mcp_servers.claude_code_target()
    assert target.install("esc", ARGV)[0]
    assert calls[-1][:4] == ["add-json", "-s", "user", "esc"]
    assert json.loads(calls[-1][4]) == {"type": "stdio", "command": ARGV[0], "args": ARGV[1:]}
    assert target.install("esc", ARGV)[0] and len(calls) == 1
    assert target.install("esc", ["/new/python", "s.py"])[0]
    assert [c[0] for c in calls] == ["add-json", "remove", "add-json"]
    assert target.uninstall("esc")[0]
    assert target.registered() == {}
    assert json.loads(config.read_text())["numStartups"] == 3


def test_apply_adds_new_harnesses_only_when_asked() -> None:
    have: Dict[str, Dict[str, List[str]]] = {"a": {"esc": ARGV}, "b": {}, "c": {"esc": ["/old"]}}

    def target(key: str) -> mcp_servers.McpTarget:
        def install(name, argv):
            have[key][name] = argv
            return True, ""

        def uninstall(name):
            del have[key][name]
            return True, ""
        return mcp_servers.McpTarget(key, key, lambda: True, lambda: dict(have[key]),
                                     install, uninstall)
    targets = [target(k) for k in "abc"]
    quiet = lambda *_a: None  # noqa: E731
    mcp_servers.record("c", "esc", ["/old"])     # the kit registered /old there earlier

    done = mcp_servers.apply("esc", ARGV, True, targets, add_missing=False, log=quiet)
    assert done == {"installed": 1, "removed": 0, "errors": 0}   # only c, which ran /old
    assert "esc" not in have["b"]
    mcp_servers.apply("esc", ARGV, True, targets, log=quiet)
    assert have["b"] == {"esc": ARGV}
    done = mcp_servers.apply("esc", ARGV, False, targets, log=quiet)
    # "a" runs the same command but the kit never registered it there: foreign.
    assert done["removed"] == 2 and have["a"] == {"esc": ARGV}
    assert not have["b"] and not have["c"]


# --- advertise and discovery -------------------------------------------------------

def test_mcp_name_needs_mcp_command() -> None:
    record = {"name": "x", "desktop_file": "x.desktop", "icon": "system-run", "desc": "x",
              "tags": ["CLI"], "alias": "x", "mcp_name": "x", "mcp_command": ARGV}
    assert validate_advertise([record]) == []
    del record["mcp_command"]
    assert validate_advertise([record]) == [
        "entry 0 (x): 'mcp_name' and 'mcp_command' go together"]
    record["mcp_command"] = ["python3", "server.py", " "]
    assert validate_advertise([record]) == [
        "entry 0 (x): mcp_command has an empty argument",
        "entry 0 (x): mcp_command needs absolute paths, got ['python3', 'server.py']"]
    record["mcp_command"] = [ARGV[0], 3]
    assert validate_advertise([record]) == [
        "entry 0 (x): 'mcp_command' must be a list of strings"]


def test_discovery_drops_a_server_without_its_command(tmp_path: Path) -> None:
    script = tmp_path / "main.py"
    records = [{"name": "a", "desktop_file": "a.desktop", "alias": "a", "tags": ["CLI"],
                "mcp_name": "a", "mcp_command": ARGV},
               {"name": "b", "desktop_file": "b.desktop", "alias": "b", "tags": ["CLI"],
                "mcp_name": "b"}]
    script.write_text(f"import json\nprint(json.dumps({records!r}))\n")
    a, b = discovery.get_metadata_native(str(script), "")
    assert (a.mcp_name, a.mcp_command) == ("a", tuple(ARGV))
    assert (b.mcp_name, b.mcp_command) == ("", ())


# --- the screens -----------------------------------------------------------------

def _fake_target(have: Dict[str, List[str]]) -> mcp_servers.McpTarget:
    def install(name, argv):
        have[name] = argv
        return True, ""
    return mcp_servers.McpTarget("fake", "Fake", lambda: True, lambda: dict(have),
                                 install, lambda name: (have.pop(name, None) is not None, ""))


def test_tui_plans_mcp_steps_for_active_targets_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gi, "is_installed", lambda t: True)
    monkeypatch.setattr(gi, "needs_update", lambda t: False)
    target = _fake_target({})
    row = tui.Row(_tool(), install=True, skill=False, mcp=True)
    assert tui.plan([row], [], set(), [target], set()) == []
    (step,) = tui.plan([row], [], set(), [target], {"fake"})
    assert step.kind == "mcp_install"
    result = tui.execute([step], lambda _m: None)
    assert result["mcp_install"] == 1 and target.registered() == {"esc": ARGV}
    row.mcp_was = True                  # what refresh_status sets after the Apply
    row.mcp = False
    assert [s.kind for s in tui.plan([row], [], set(), [target], {"fake"})] == ["mcp_remove"]


def test_tui_mcp_plan_follows_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ticked before: no new harness. Unticked: every harness. Untouched: nothing."""
    monkeypatch.setattr(gi, "is_installed", lambda t: True)
    monkeypatch.setattr(gi, "needs_update", lambda t: False)
    a, b = _fake_target({"esc": ARGV}), _fake_target({})
    a, b = a._replace(key="a"), b._replace(key="b")
    mcp_servers.record("a", "esc", ARGV)     # the kit registered it there
    (row,) = tui.default_rows([_tool()], mcp_targets=[a, b])
    assert row.mcp and row.mcp_was
    assert tui.plan([row], [], set(), [a, b], {"b"}) == []
    row.mcp = False
    assert [(s.kind, s.target.key) for s in tui.plan([row], [], set(), [a, b], set())] == [
        ("mcp_remove", "a")]

    def broken():
        raise mcp_servers.McpError("cannot read")
    unread = a._replace(registered=broken)
    (row,) = tui.default_rows([_tool()], mcp_targets=[unread])
    assert not row.mcp and not row.mcp_was
    assert tui.plan([row], [], set(), [unread], {"a"}) == []


def test_tui_refresh_reads_the_mcp_state_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gi, "is_installed", lambda t: True)
    monkeypatch.setattr(gi, "needs_update", lambda t: False)
    have: Dict[str, List[str]] = {}
    target = _fake_target(have)
    mcp_servers.record(target.key, "esc", ARGV)
    (row,) = tui.default_rows([_tool()], mcp_targets=[target])
    st = tui._State(rows=[row], targets=[], active=set(), title="", mcp_targets=[target])
    have["esc"] = ARGV
    st.refresh_status()
    assert row.mcp_was


def test_headless_apply_registers_only_with_named_harnesses(monkeypatch) -> None:
    monkeypatch.setattr(gi, "is_installed", lambda t: True)
    monkeypatch.setattr(gi, "needs_update", lambda t: False)
    have: Dict[str, List[str]] = {}
    target = _fake_target(have)
    assert tui.apply_headless([_tool()], "esc", "none", mcp_targets=[target]) == 0
    assert have == {}
    assert tui.apply_headless([_tool()], "esc", "none", mcp_keys="fake",
                              mcp_targets=[target]) == 0
    assert have == {"esc": ARGV}
    assert tui.apply_headless([_tool()], "esc", "none", mcp_keys="nope",
                              mcp_targets=[target]) == 2


def test_headless_apply_leaves_harnesses_it_was_not_given_alone(monkeypatch) -> None:
    monkeypatch.setattr(gi, "is_installed", lambda t: True)
    monkeypatch.setattr(gi, "needs_update", lambda t: False)
    named, other = {}, {"esc": ["/old"]}
    targets = [_fake_target(named)._replace(key="a"), _fake_target(other)._replace(key="b")]
    assert tui.apply_headless([_tool()], "esc", "none", mcp_keys="a", mcp_targets=targets) == 0
    assert named == {"esc": ARGV} and other == {"esc": ["/old"]}


def test_gui_apply_spreads_a_server_only_from_a_box_ticked_now(monkeypatch) -> None:
    pytest.importorskip("tkinter")
    from cli_tools_kit import install
    monkeypatch.setattr(install, "is_installed", lambda t: True)
    monkeypatch.setattr(install, "needs_update", lambda t: False)
    have: Dict[str, List[str]] = {}
    tool = _tool()
    key = f"{tool.category}_{tool.name}"
    app = SimpleNamespace(tools=[tool], _extract_hint_from_output=lambda _o: None,
                          _targets=lambda: ([], [_fake_target(have)]))
    run = lambda state, was: gi.InstallerApp._apply_worker(  # noqa: E731
        app, {key: True}, {}, {}, queue.Queue(), mcp_state={key: state}, mcp_was={key: was})

    run(True, True)     # ticked before, by another harness: nothing new here
    assert have == {}
    run(True, False)    # the user ticked it
    assert have == {"esc": ARGV}
    run(False, False)   # never ticked: e.g. the config could not be read at the start
    assert have == {"esc": ARGV}
    run(False, True)
    assert have == {}


# --- the opencode skill target -----------------------------------------------------

@pytest.fixture
def skill_dirs(tmp_path: Path, no_real_harnesses: Path, monkeypatch: pytest.MonkeyPatch):
    claude = tmp_path / "claude-skills"
    claude.mkdir()
    monkeypatch.setattr(gi, "CLAUDE_SKILLS_DIR", str(claude))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def write(tool):
        (claude / tool.skill_name).mkdir(exist_ok=True)
        (claude / tool.skill_name / "SKILL.md").write_text("---\nname: s\n---\nbody\n")
        return True, ""

    def remove(tool):
        import shutil
        shutil.rmtree(claude / tool.skill_name, ignore_errors=True)
        return True, ""
    monkeypatch.setattr(gi, "install_skill_for_tool", write)
    monkeypatch.setattr(gi, "uninstall_skill_for_tool", remove)
    return claude, no_real_harnesses / "opencode" / "skills"


def test_opencode_uses_the_claude_copy_when_it_reads_it(skill_dirs, monkeypatch) -> None:
    claude, own = skill_dirs
    tool = _tool(skill="s")
    target = tui.opencode_target()
    assert not target.installed(tool)
    gi.install_skill_for_tool(tool)
    assert target.installed(tool)
    assert target.install(tool) == (True, f"opencode reads {claude / 's'}")
    assert not own.exists()
    monkeypatch.setenv("OPENCODE_DISABLE_CLAUDE_CODE_SKILLS", "1")
    assert not target.installed(tool)


def test_opencode_gets_its_own_copy_without_the_claude_one(skill_dirs) -> None:
    claude, own = skill_dirs
    tool = _tool(skill="s")
    target = tui.opencode_target()
    ok, out = target.install(tool)
    assert ok, out
    assert (own / "s" / "SKILL.md").is_file()
    assert not (claude / "s").exists()      # the Claude Code target stays as it was
    assert target.installed(tool) and not target.stale(tool)
    assert target.uninstall(tool)[0] and not (own / "s").exists()


def test_gui_apply_writes_a_skill_to_each_harness_only_from_a_box_ticked_now(monkeypatch):
    pytest.importorskip("tkinter")
    from cli_tools_kit import install
    monkeypatch.setattr(install, "is_installed", lambda t: True)
    monkeypatch.setattr(install, "needs_update", lambda t: False)
    have = {"a": {"s"}, "b": set()}

    def target(key):
        return tui.SkillTarget(key, key, installed=lambda t: t.skill_name in have[key],
                               install=lambda t: (have[key].add(t.skill_name), (True, ""))[1],
                               uninstall=lambda t: (have[key].discard(t.skill_name), (True, ""))[1])
    tool = _tool(mcp="", argv=(), skill="s")
    key = f"{tool.category}_{tool.name}"
    app = SimpleNamespace(tools=[tool], _extract_hint_from_output=lambda _o: None,
                          _targets=lambda: ([target("a"), target("b")], []))
    run = lambda state, was: gi.InstallerApp._apply_worker(  # noqa: E731
        app, {key: True}, {}, {key: state}, queue.Queue(), skill_was={key: was})

    run(True, True)
    assert have == {"a": {"s"}, "b": set()}
    run(True, False)
    assert have == {"a": {"s"}, "b": {"s"}}
    run(False, True)
    assert have == {"a": set(), "b": set()}


def test_gui_apply_counts_a_skill_target_that_raises(monkeypatch) -> None:
    pytest.importorskip("tkinter")
    from cli_tools_kit import install
    monkeypatch.setattr(install, "is_installed", lambda t: True)
    monkeypatch.setattr(install, "needs_update", lambda t: False)

    def boom(tool):
        raise PermissionError("read-only config dir")
    target = tui.SkillTarget("a", "a", installed=lambda t: False, install=boom,
                             uninstall=boom)
    tool = _tool(mcp="", argv=(), skill="s")
    key = f"{tool.category}_{tool.name}"
    app = SimpleNamespace(tools=[tool], _extract_hint_from_output=lambda _o: None,
                          _targets=lambda: ([target], []))
    events: queue.Queue = queue.Queue()
    gi.InstallerApp._apply_worker(app, {key: True}, {}, {key: True}, events,
                                  skill_was={key: False})
    items = []
    while not events.empty():
        items.append(events.get())
    done = items[-1][1]
    assert done["errors"] == 1 and done["skills_installed"] == 0
    assert any("read-only config dir" in str(item) for item in items)
    assert not any("Unexpected error" in str(item) for item in items)


def test_tui_execute_counts_a_skill_target_that_raises() -> None:
    def boom(tool):
        raise PermissionError("read-only config dir")
    target = tui.SkillTarget("a", "a", installed=lambda t: False, install=boom,
                             uninstall=boom)
    lines: List[str] = []
    tool = _tool(mcp="", argv=(), skill="s")
    result = tui.execute([tui.Step("skill_install", tool, target),
                          tui.Step("skill_remove", tool, target)], lines.append)
    assert result["errors"] == 2
    assert "    read-only config dir" in lines


def test_window_builds_the_mcp_cell_and_apply_leaves_an_uninstalled_row_alone(
        sandbox_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real window: an MCP row registered elsewhere while its tool is not installed."""
    tkinter = pytest.importorskip("tkinter")
    try:
        root = tkinter.Tk()
    except tkinter.TclError as exc:
        pytest.skip(f"no display: {exc}")
    errors: list = []
    root.report_callback_exception = lambda *exc: errors.append(exc)
    from cli_tools_kit import state
    have: Dict[str, List[str]] = {"esc": ARGV}
    monkeypatch.setattr(state, "MCP_TARGETS", [_fake_target(have)])
    mcp_servers.record("fake", "esc", ARGV)
    script = tmp_path / "esc" / "main.py"
    script.parent.mkdir()
    script.write_text("", encoding="utf-8")
    tool = _tool()._replace(script_path=str(script), category="Smoke")
    plain = _tool(name="plain", mcp="", argv=())._replace(script_path=str(script),
                                                          category="Smoke")
    try:
        app = gi.InstallerApp(root, [tool, plain])
        root.update()
        key = f"{tool.category}_{tool.name}"
        assert errors == []
        assert ("mcp", 55) in gi.RIGHT_COLS
        assert set(app.mcp_vars) == {key}
        assert app.mcp_vars[key].get() and app.mcp_was[key]
        assert not app.check_vars[key].get()          # Install unticked, MCP still ticked
        check = {k: v.get() for k, v in app.check_vars.items()}
        check["Smoke_plain"] = True                   # an Apply for another row
        monkeypatch.setattr(gi, "install_tool", lambda t, skip_deps=False: (True, ""))
        events: queue.Queue = queue.Queue()
        gi.InstallerApp._apply_worker(app, check, {}, {}, events,
                                      mcp_state={key: True}, mcp_was=dict(app.mcp_was))
        assert have == {"esc": ARGV}
        while not events.empty():
            item = events.get()
        have.clear()                                  # removed elsewhere meanwhile
        app._finish_apply_changes(item[1])
        assert not app.mcp_was[key]                   # the next Apply starts from the host
    finally:
        root.destroy()


def test_the_window_uses_the_built_in_skill_targets_only(monkeypatch) -> None:
    from cli_tools_kit import state
    own = tui.SkillTarget("fauclaude", "fauclaude", installed=lambda t: False,
                          install=lambda t: (True, ""), uninstall=lambda t: (True, ""))
    monkeypatch.setattr(state, "SKILL_TARGETS", [tui.claude_target(), own])
    skill, _ = gi.InstallerApp._targets(SimpleNamespace(_harnesses=None))
    assert [t.key for t in skill] == ["claude"]     # opencode is not on this test host


def test_opencode_skill_uninstall_says_when_opencode_still_loads_it(skill_dirs) -> None:
    claude, own = skill_dirs
    tool = _tool(skill="s")
    target = tui.opencode_target()
    gi.install_skill_for_tool(tool)
    ok, out = target.uninstall(tool)
    assert not ok and str(claude / "s") in out


def test_opencode_own_copy_is_stale_once_the_tool_changes(skill_dirs, tmp_path: Path) -> None:
    claude, own = skill_dirs
    folder = tmp_path / "tool"
    folder.mkdir()
    (folder / "main.py").write_text("print(1)\n")
    tool = _tool(skill="s")._replace(script_path=str(folder / "main.py"))
    target = tui.opencode_target()
    assert target.install(tool)[0] and not (claude / "s").exists()
    assert not target.stale(tool)
    (folder / "state.json").write_text("{}")      # what the tool writes while it runs
    assert not target.stale(tool)
    (folder / "main.py").write_text("print(22)\n")
    assert target.stale(tool)
    assert target.install(tool)[0] and not target.stale(tool)
    assert target.uninstall(tool)[0]
    assert tui._opencode_marks() == {}


def _folder_tool(tmp_path: Path, name: str, skill: str = "s"):
    folder = tmp_path / name
    folder.mkdir()
    (folder / "main.py").write_text(f"print({name!r})\n")
    return _tool(name=name, skill=skill)._replace(script_path=str(folder / "main.py"))


def test_a_shared_legacy_mark_is_not_stale_for_a_tool_that_cannot_own_it(
        skill_dirs, tmp_path: Path, monkeypatch) -> None:
    claude, own = skill_dirs
    first, second = _folder_tool(tmp_path, "one"), _folder_tool(tmp_path, "two")
    target = tui.opencode_target()
    assert target.install(first)[0]
    marks = tui._opencode_marks()
    tui._write_marks({"s": next(iter(marks.values()))})        # the older, name-only mark
    monkeypatch.setattr(state, "DISCOVERED_TOOLS", [first, second])
    (tmp_path / "two" / "main.py").write_text("print('changed')\n")
    assert not target.stale(second)                            # two shares the name: not ours
    monkeypatch.setattr(state, "DISCOVERED_TOOLS", [second])
    assert target.stale(second)                                # unique name: taken over


def test_a_second_tool_with_the_same_skill_name_does_not_own_the_first_copy(
        skill_dirs, tmp_path: Path) -> None:
    claude, own = skill_dirs
    first, second = _folder_tool(tmp_path, "one"), _folder_tool(tmp_path, "two")
    target = tui.opencode_target()
    assert target.install(first)[0]
    copy = own / "s" / "SKILL.md"
    assert copy.is_file()
    ok, out = target.install(second)
    assert not ok and "not installed by this installer" in out
    ok, out = target.uninstall(second)
    assert not ok and copy.is_file()
    assert target.uninstall(first)[0] and not copy.exists()


def test_the_marks_live_in_the_config_directory_and_an_older_cache_file_moves(
        skill_dirs, tmp_path: Path, monkeypatch) -> None:
    claude, own = skill_dirs
    tool = _folder_tool(tmp_path, "one")
    marks = Path(tui._opencode_marks_file())
    legacy = Path(tui._opencode_legacy_marks_file())
    assert marks.parent != legacy.parent
    legacy.parent.mkdir(parents=True)
    # What an older version wrote: the skill name alone, the tool's signature as value.
    legacy.write_text(json.dumps({"s": tui._tool_signature(tool)}))
    (own / "s").mkdir(parents=True)
    (own / "s" / "SKILL.md").write_text("---\nname: s\n---\nold\n")
    assert tui.opencode_target().uninstall(tool)[0]       # the signature proves it is this tool's
    assert not legacy.exists() and marks.is_file()
    assert tui._opencode_marks() == {}


def test_an_older_mark_of_another_tool_is_not_taken_over(skill_dirs, tmp_path: Path) -> None:
    claude, own = skill_dirs
    tool = _folder_tool(tmp_path, "two")
    legacy = Path(tui._opencode_legacy_marks_file())
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({"s": "signature-of-some-other-tool"}))
    (own / "s").mkdir(parents=True)
    (own / "s" / "SKILL.md").write_text("---\nname: s\n---\nmine\n")
    ok, out = tui.opencode_target().install(tool)
    assert not ok and (own / "s" / "SKILL.md").read_text().endswith("mine\n")


def _old_copy(own: Path, tool, sig: str) -> Path:
    """A copy and an older-version mark (skill name alone) made with signature *sig*."""
    marks = Path(tui._opencode_marks_file())
    marks.parent.mkdir(parents=True, exist_ok=True)
    marks.write_text(json.dumps({tool.skill_name: sig}))
    (own / "s").mkdir(parents=True)
    (own / "s" / "SKILL.md").write_text("---\nname: s\n---\nold\n")
    return own / "s"


def test_an_older_mark_is_taken_over_by_an_unchanged_tool(skill_dirs, tmp_path: Path) -> None:
    claude, own = skill_dirs
    tool = _folder_tool(tmp_path, "one")
    copy = _old_copy(own, tool, tui._tool_signature(tool))
    assert not tui.opencode_target().stale(tool)
    assert tui.opencode_target().install(tool)[0]
    assert tui._opencode_marks() == {tui._mark_key(tool): tui._tool_signature(tool)}
    assert copy.is_dir()


def test_an_older_mark_is_taken_over_by_a_changed_tool_with_a_unique_name(
        skill_dirs, tmp_path: Path, monkeypatch) -> None:
    claude, own = skill_dirs
    tool = _folder_tool(tmp_path, "one")
    _old_copy(own, tool, "signature-before-the-tool-changed")
    monkeypatch.setattr(state, "DISCOVERED_TOOLS", [tool, _folder_tool(tmp_path, "two", "t")])
    target = tui.opencode_target()
    assert target.stale(tool)                       # the older mark is read, not ignored
    assert target.install(tool)[0] and not target.stale(tool)
    assert target.uninstall(tool)[0] and not (own / "s").exists()


def test_a_skill_the_kit_did_not_make_is_never_stale(skill_dirs, tmp_path: Path) -> None:
    claude, own = skill_dirs
    tool = _folder_tool(tmp_path, "one")
    (own / "s").mkdir(parents=True)
    (own / "s" / "SKILL.md").write_text("---\nname: s\n---\nmine\n")
    target = tui.opencode_target()
    assert target.installed(tool) and not target.stale(tool)


def test_an_unmarked_opencode_skill_is_not_stale_next_to_a_differing_claude_copy(
        skill_dirs, tmp_path: Path) -> None:
    claude, own = skill_dirs
    tool = _folder_tool(tmp_path, "one")._replace(skill_status="stale")
    (own / "s").mkdir(parents=True)
    (own / "s" / "SKILL.md").write_text("---\nname: s\n---\nmine\n")
    (claude / "s").mkdir()
    (claude / "s" / "SKILL.md").write_text("---\nname: s\n---\ndifferent\n")
    target = tui.opencode_target()
    assert target.installed(tool) and not target.stale(tool)


def test_an_older_mark_is_not_taken_over_by_a_changed_tool_with_a_shared_name(
        skill_dirs, tmp_path: Path, monkeypatch) -> None:
    claude, own = skill_dirs
    one, two = _folder_tool(tmp_path, "one"), _folder_tool(tmp_path, "two")
    copy = _old_copy(own, one, "signature-before-the-tool-changed")
    monkeypatch.setattr(state, "DISCOVERED_TOOLS", [one, two])
    target = tui.opencode_target()
    for act in (target.install, target.uninstall):
        ok, out = act(one)
        assert not ok and "several tools" in out and str(copy) in out
        assert "by hand" in out and "was not installed by this installer" not in out
    assert (copy / "SKILL.md").is_file()



def test_an_older_mark_without_discovery_says_why_it_is_left(skill_dirs, tmp_path: Path) -> None:
    claude, own = skill_dirs
    tool = _folder_tool(tmp_path, "one")
    copy = _old_copy(own, tool, "signature-before-the-tool-changed")
    ok, out = tui.opencode_target().install(tool)
    assert not ok and "no tool discovery has run" in out and "several tools" not in out
    assert (copy / "SKILL.md").is_file()

# --- what the opencode skill target may delete -------------------------------------

@pytest.mark.parametrize("name", ["..", ".", "a/b", "../x", "/etc", "a\\b", ""])
def test_opencode_skill_target_refuses_a_name_that_is_not_one_directory(
        skill_dirs, name: str) -> None:
    claude, own = skill_dirs
    config = own.parent                      # <config>/opencode
    (own / "keep").mkdir(parents=True)
    (config / "opencode.json").write_text("{}")
    (own / "keep" / "SKILL.md").write_text("mine")
    tool = _tool(skill=name)
    target = tui.opencode_target()
    assert target.install(tool)[0] is False
    assert target.uninstall(tool)[0] is False
    assert not target.installed(tool)
    assert not target.stale(tool)
    assert (config / "opencode.json").is_file()
    assert (own / "keep" / "SKILL.md").read_text() == "mine"


def test_opencode_skill_target_leaves_a_skill_it_did_not_install(skill_dirs) -> None:
    claude, own = skill_dirs
    (own / "s").mkdir(parents=True)
    (own / "s" / "SKILL.md").write_text("written by hand")
    tool = _tool(skill="s")
    target = tui.opencode_target()
    ok, out = target.install(tool)
    assert not ok and "not installed by this installer" in out
    ok, out = target.uninstall(tool)
    assert not ok and "not installed by this installer" in out
    assert (own / "s" / "SKILL.md").read_text() == "written by hand"


def test_opencode_skill_target_still_replaces_and_removes_its_own_copy(
        skill_dirs, tmp_path: Path) -> None:
    claude, own = skill_dirs
    tool = _tool(skill="s")
    target = tui.opencode_target()
    assert target.install(tool)[0]
    assert target.install(tool)[0]               # a copy it made is replaced
    assert target.uninstall(tool)[0] and not (own / "s").exists()


# --- a server of the same name that the kit did not register ---------------------------

def _servers(have: Dict[str, List[str]], key: str = "fake") -> mcp_servers.McpTarget:
    return _fake_target(have)._replace(key=key)


def test_a_server_the_user_registered_is_not_replaced_or_removed() -> None:
    mine = ["/usr/bin/node", "/home/me/my-esc/server.js"]
    have = {"esc": mine, "other": ["x"]}
    target = _servers(have)
    lines: list = []
    log = lambda msg, tag="info": lines.append(msg)  # noqa: E731

    assert mcp_servers.apply("esc", ARGV, True, [target], log=log) == {
        "installed": 0, "removed": 0, "errors": 0}
    assert mcp_servers.apply("esc", ARGV, False, [target], log=log) == {
        "installed": 0, "removed": 0, "errors": 0}
    assert have == {"esc": mine, "other": ["x"]}
    assert any("did not register" in line for line in lines)
    assert mcp_servers.registered_with("esc", [target], ARGV) == []      # box stays unticked
    assert mcp_servers.registered_with("esc", [target]) == [target]


def test_the_foreign_message_names_the_real_reason() -> None:
    lines: list = []
    log = lambda msg, tag="info": lines.append(msg)  # noqa: E731
    same = _servers({"esc": list(ARGV)})
    mcp_servers.apply("esc", ARGV, False, [same], log=log)
    assert "another command" not in lines[-1] and "did not register" in lines[-1]
    other = _servers({"esc": ["/usr/bin/node", "x.js"]})
    mcp_servers.apply("esc", ARGV, False, [other], log=log)
    assert "another command" in lines[-1]


def test_the_kit_replaces_and_removes_what_it_registered_itself() -> None:
    have: Dict[str, List[str]] = {}
    target = _servers(have)
    old = ["/old/python", "/old/server.py"]
    assert mcp_servers.apply("esc", old, True, [target], log=lambda *_: None)["installed"] == 1
    assert mcp_servers.is_ours("fake", "esc", old, ARGV)           # recorded
    # The tool moved: the command changed. What the kit wrote is replaced.
    assert mcp_servers.apply("esc", ARGV, True, [target], log=lambda *_: None)["installed"] == 1
    assert have == {"esc": ARGV}
    assert mcp_servers.apply("esc", ARGV, False, [target], log=lambda *_: None)["removed"] == 1
    assert have == {}
    assert not mcp_servers.is_ours("fake", "esc", old, ARGV)      # forgotten after removal


def test_the_same_command_without_a_record_is_not_adopted() -> None:
    """An older kit may have registered it, but the command alone proves nothing."""
    have = {"esc": list(ARGV)}
    target = _servers(have)
    assert mcp_servers.apply("esc", ARGV, True, [target], log=lambda *_: None)["installed"] == 0
    assert not mcp_servers.is_ours("fake", "esc", ARGV, ARGV)      # no record was made
    assert mcp_servers.apply("esc", ARGV, False, [target], log=lambda *_: None)[
        "removed"] == 0
    assert have == {"esc": ARGV}


def test_the_text_screen_leaves_a_foreign_server_alone(monkeypatch) -> None:
    monkeypatch.setattr(gi, "is_installed", lambda t: True)
    monkeypatch.setattr(gi, "needs_update", lambda t: False)
    have = {"esc": ["/usr/bin/node", "mine.js"]}
    target = _servers(have)
    row = tui.Row(_tool(), install=True, skill=False, mcp=True)
    steps = tui.plan([row], [], set(), [target], {"fake"})
    assert [s.kind for s in steps] == ["mcp_foreign"]
    lines: list = []
    result = tui.execute(steps, lines.append)
    assert "another command" in "\n".join(lines) and "left as it is" in "\n".join(lines)
    assert have == {"esc": ["/usr/bin/node", "mine.js"]} and not result.get("errors")
    row.mcp_was, row.mcp = True, False      # unticked: the reason is given, nothing removed
    assert [s.kind for s in tui.plan([row], [], set(), [target], {"fake"})] == ["mcp_foreign"]
    row.mcp_was, row.mcp = True, True       # ticked already: Apply stays quiet
    assert tui.plan([row], [], set(), [target], {"fake"}) == []


def test_a_ticked_box_is_not_nagged_about_a_foreign_server() -> None:
    lines: list = []
    target = _servers({"esc": ["/usr/bin/node", "x.js"]})
    log = lambda msg, tag="info": lines.append(msg)  # noqa: E731
    mcp_servers.apply("esc", ARGV, True, [target], add_missing=False, log=log)
    assert lines == []
    mcp_servers.apply("esc", ARGV, True, [target], add_missing=True, log=log)
    assert len(lines) == 1 and "left as it is" in lines[0]


def test_removal_of_only_a_skill_or_server_prunes_the_repo(monkeypatch) -> None:
    pruned: list = []
    monkeypatch.setattr(gi, "prune_repos", lambda tools: pruned.append(1))
    for key, hit in (("skill_remove", True), ("mcp_remove", True), ("install", False)):
        monkeypatch.setattr(tui, "execute", lambda steps, log, key=key: {key: 1})
        pruned.clear()
        events: queue.Queue = queue.Queue()
        tui._worker([], events, [])
        assert bool(pruned) is hit


def test_an_unreadable_harness_config_keeps_the_repo(monkeypatch) -> None:
    from cli_tools_kit import install

    def unreadable():
        raise mcp_servers.McpError("cannot read the config")

    seen: list = []
    monkeypatch.setattr(state, "REPOS", SimpleNamespace(
        prune=lambda tools, in_use: seen.extend(in_use(t) for t in tools)))
    monkeypatch.setattr(install, "is_installed", lambda t: False)
    monkeypatch.setattr(mcp_servers, "targets",
                        lambda: [SimpleNamespace(key="fake", registered=unreadable)])
    install.prune_repos([_tool()])
    assert seen == [True]


def test_uninstall_all_touches_only_tools_that_are_installed(monkeypatch, capsys) -> None:
    from cli_tools_kit import cli, install
    mine, theirs = _tool("one", mcp="one"), _tool("two", mcp="two")
    have = {"one": list(ARGV), "two": list(ARGV)}          # the same command, both registered
    target = _servers(have)
    mcp_servers.record("fake", "one", ARGV)
    mcp_servers.record("fake", "two", ARGV)
    monkeypatch.setattr(mcp_servers, "present", lambda targets_=None: [target])
    monkeypatch.setattr(install, "is_installed", lambda t: t.name == "one")
    monkeypatch.setattr(install, "remove_tool", lambda t: (True, ""))
    monkeypatch.setattr(install, "refresh_desktop_database", lambda: None)
    cli.cli_uninstall_all([mine, theirs])
    assert have == {"two": ARGV}


def test_a_ticked_foreign_box_counts_as_done_after_an_apply() -> None:
    target = _servers({"esc": ["/usr/bin/node", "x.js"]})
    assert mcp_servers.box_state("esc", [target], ARGV, True) is True       # said once
    assert mcp_servers.box_state("esc", [target], ARGV, False) is False     # unticked: no
    assert mcp_servers.box_state("other", [target], ARGV, True) is False    # nothing there
    mcp_servers.record("fake", "esc", ["/usr/bin/node", "x.js"])
    assert mcp_servers.box_state("esc", [target], ["/usr/bin/node", "x.js"], False) is True


def test_the_text_screen_says_foreign_once_per_tick(monkeypatch) -> None:
    monkeypatch.setattr(gi, "is_installed", lambda t: True)
    monkeypatch.setattr(gi, "needs_update", lambda t: False)
    target = _servers({"esc": ["/usr/bin/node", "mine.js"]})
    row = tui.Row(_tool(), install=True, skill=False, mcp=True)
    assert [s.kind for s in tui.plan([row], [], set(), [target], {"fake"})] == ["mcp_foreign"]
    state_ = SimpleNamespace(rows=[row], status={}, mcp_targets=[target])
    tui._State.refresh_status(state_)       # what the screen does after an Apply
    assert row.mcp_was is True
    assert tui.plan([row], [], set(), [target], {"fake"}) == []
