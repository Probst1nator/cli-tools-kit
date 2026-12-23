"""The tool search behind ``--search``: ranking, the result and what it never does."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_tools_kit import catalog, discovery, host, install, plugins, sources, state, tui_installer
from cli_tools_kit.discovery import ToolEntry
from cli_tools_kit.tool_installer import command_words
from test_untrusted_repos import IDENTITY, _listing, _tool


def _row(key: str, desc: str, folder: str = "/srv/tools", **over) -> ToolEntry:
    fields = dict(
        name=key.title(), desktop_file=f"{key}.desktop",
        script_path=os.path.join(folder, key, "main.py"), args=[], icon="", description=desc,
        terminal=False, category="", tags=["CLI"], alias=key)
    fields.update(over)
    return ToolEntry(**fields)


@pytest.fixture
def rows(engine, monkeypatch: pytest.MonkeyPatch):
    """Hand search() these rows instead of scanning a tree."""
    monkeypatch.setattr(state, "REPOS", None)
    monkeypatch.setattr(state, "SKILL_TARGETS", [])
    monkeypatch.setattr(state, "ENTRY_SCRIPT", "/srv/tools/installer.py")

    def give(*tools: ToolEntry) -> None:
        def discover(run_pre: bool = True):
            assert not run_pre, "a search never runs the pre-discovery hook"
            return list(tools)
        monkeypatch.setattr(discovery, "discover_tools", discover)
    return give


def _alias(name: str, script: str, *args: str) -> None:
    """An installed alias: a line in the alias file, on Windows a shim."""
    argv = [sys.executable, script, *args]
    if host.IS_WINDOWS:
        folder = Path(state.IDENTITY.shim_path)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.cmd").write_text(
            f"@echo off\n{subprocess.list2cmdline(argv)} %*\n", encoding="utf-8")
    else:
        install._save_aliases({**install._load_aliases(), name: shlex.join(argv)})


def _skill_target(*have: str) -> tui_installer.SkillTarget:
    return tui_installer.SkillTarget(
        key="claude", label="Claude Code", installed=lambda tool: tool.skill_name in have,
        install=lambda tool: (True, ""), uninstall=lambda tool: (True, ""))


def _aliases_of(result: dict) -> list:
    return [hit["alias"] for hit in result["hits"]]


@pytest.mark.parametrize("query, first", [
    ("draw a plot from a csv", "plotkit"),
    ("ein Diagramm zeichnen", "diagramm"),
    ("Übersetzung", "translate"),
    ("ubersetzung", "translate"),
    ("pdfs", "pages"),
    ("datei", "converter"),
])
def test_ranking(rows, query: str, first: str) -> None:
    rows(_row("plotkit", "Draw a plot from a CSV file"),
         _row("diagramm", "Ein Diagramm aus Messwerten zeichnen"),
         _row("translate", "Übersetzung von Texten"),
         _row("pages", "Count the pages of a PDF"),
         _row("converter", "Konvertiert jede Audiodatei"))
    assert _aliases_of(catalog.search(query))[0] == first


def test_a_name_counts_more_than_a_description(rows) -> None:
    rows(_row("alpha", "Records audio"), _row("audio", "Plays a file"))
    assert _aliases_of(catalog.search("audio")) == ["audio", "alpha"]


@pytest.mark.parametrize("query", ["format", "thermal", "android", "youtube"])
def test_a_stop_word_in_a_description_is_no_match(rows, query: str) -> None:
    rows(_row("backup", "Make a copy for the files and folders you can use"))
    assert catalog.search(query)["matched"] == 0


def test_a_rare_word_counts_more_than_a_common_one(rows) -> None:
    rows(_row("first", "audio"), _row("second", "audio"), _row("third", "audio"),
         _row("fourth", "subtitles"))
    assert _aliases_of(catalog.search("audio subtitles"))[0] == "fourth"


@pytest.mark.parametrize("windows", [False, True])
def test_a_command_with_control_characters_or_too_long_is_not_shown(
        rows, monkeypatch: pytest.MonkeyPatch, windows: bool) -> None:
    monkeypatch.setattr(host, "IS_WINDOWS", windows)
    monkeypatch.setattr(install, "_load_aliases", lambda: {})
    rows(_row("ctrl", "noise", args=["a\n\x1b[31m"]),
         _row("long", "noise", args=["x" * catalog.COMMAND_MAX]))
    result = catalog.search("noise")
    assert [hit["run"] for hit in result["hits"]] == [None, None]
    assert "  run " not in catalog.as_text(result)


@pytest.mark.parametrize("arg, quoted", [
    ("C:\\R&D\\installer.py", '"C:\\R&D\\installer.py"'),
    ("plain", '"plain"'),
    ("C:\\dir\\", '"C:\\dir\\\\"'),
    ("two words", '"two words"'),
    ('say"x', '"say\\"x"'),
    ("", '""'),
])
def test_windows_quotes_every_argument(arg: str, quoted: str) -> None:
    assert catalog._quote(arg) == quoted


@pytest.mark.parametrize("bad", ["a\u0000b", "a\ud800b", "a\nb"])
def test_a_record_with_a_control_character_or_surrogate(tmp_path: Path, engine, bad: str) -> None:
    script = tmp_path / "bad.py"
    script.write_text(
        "import json\nprint(json.dumps([{'name': 'Fine', 'alias': %r, 'desktop_file': %r, "
        "'skill_name': %r, 'tags': ['CLI']}]))\n" % (bad, bad, bad), encoding="utf-8")
    [tool] = discovery.get_metadata_native(str(script), "")
    assert (tool.name, tool.alias, tool.desktop_file, tool.skill_name) == \
        ("Fine", "", "unknown.desktop", "")


@pytest.mark.skipif(os.name == "nt", reason="a named pipe in a folder exists only on POSIX")
def test_a_skill_md_that_is_a_named_pipe_is_not_opened(tmp_path: Path) -> None:
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    assert install.skill_md_field(str(pipe), "description") is None   # would block on open


def test_a_huge_skill_md_is_not_read_to_the_end(tmp_path: Path) -> None:
    big = tmp_path / "SKILL.md"
    big.write_text("---\nname: x\n" + "other: y\n" * 100000 + "description: late\n---\n",
                   encoding="utf-8")
    assert install.skill_md_field(str(big), "description") is None


def test_a_record_with_fields_of_the_wrong_type(tmp_path: Path, engine) -> None:
    script = tmp_path / "bad.py"
    script.write_text(
        "import json\nprint(json.dumps([{'name': 5, 'alias': ['x'], 'desktop_file': None, "
        "'skill_name': ['a'], 'tags': ['CLI']}]))\n", encoding="utf-8")
    [tool] = discovery.get_metadata_native(str(script), "")
    assert (tool.name, tool.alias, tool.desktop_file, tool.skill_name) == \
        ("Unknown", "", "unknown.desktop", "")


def test_a_long_skill_md_value_is_cut_while_reading(tmp_path: Path) -> None:
    path = tmp_path / "SKILL.md"
    path.write_text("---\ndescription: >\n" + ("  word\n" * 100_000) + "---\n",
                    encoding="utf-8")
    assert len(install.skill_md_field(str(path), "description")) < 2 * install.SKILL_FIELD_MAX


@pytest.mark.parametrize("query", ["", "   ", "a tool for the", "zzzznothing"])
def test_without_a_match_every_tool_is_listed(rows, query: str) -> None:
    rows(_row("alpha", "Records audio"), _row("beta", "Plays a file"))
    result = catalog.search(query)
    assert result["total"] == 2 and result["matched"] == 0 and "hits" not in result
    assert result["all"] == ["[ ] alpha: Records audio", "[ ] beta: Plays a file"]


@pytest.mark.parametrize("front", [
    "description: Turns speech into text",
    "description: 'Turns speech into text'",
    "description: >-\n  Turns speech\n\n  into text\nother: x",
    "description: |\n  Turns speech\n  into text",
])
def test_skill_md_text_finds_a_tool_and_is_not_returned(rows, tmp_path: Path, front: str) -> None:
    folder = tmp_path / "scribe"
    folder.mkdir()
    (folder / "SKILL.md").write_text(f"---\nname: scribe\n{front}\n---\nbody\n", encoding="utf-8")
    assert install.skill_md_field(str(folder / "SKILL.md"), "description") == \
        "Turns speech into text"
    rows(_row("scribe", "Writes", str(tmp_path), skill_name="scribe"), _row("beta", "Plays"))
    result = catalog.search("speech")
    assert _aliases_of(result) == ["scribe"]
    assert "speech" not in json.dumps(result)


def test_the_installed_skill_md_is_read_when_the_tool_has_none(rows) -> None:
    folder = Path(state.CLAUDE_SKILLS_DIR) / "scribe"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\ndescription: speech\n---\n", encoding="utf-8")
    rows(_row("scribe", "Writes", skill_name="scribe"))
    assert _aliases_of(catalog.search("speech")) == ["scribe"]


def test_installed_filter(rows, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "claude-config"
    (config / "plugins").mkdir(parents=True)
    (config / "plugins" / "installed_plugins.json").write_text("{}", encoding="utf-8")
    plugin = dict(alias="", tags=["Plugin"], claude_config_dir=str(config))
    monkeypatch.setattr(state, "SKILL_TARGETS", [_skill_target("skilled", "both")])
    rows(_row("plain", "x"),
         _row("skilled", "x", skill_name="skilled"),
         _row("unknown", "x", claude_plugin="unknown@market", **plugin),
         _row("both", "x", claude_plugin="both@market", skill_name="both", **plugin))

    def names(installed: str) -> list:
        return [line.split(":")[0].lower() for line in catalog.search(installed=installed)["all"]]

    assert names("yes") == ["[x] skilled", "[?] unknown", "[x] both"]
    assert names("no") == ["[ ] plain", "[?] unknown"]
    assert catalog.search(installed="no")["total"] == 2
    skilled = catalog.search("skilled")["hits"][0]["installed"]
    assert skilled == {"command": False, "skill": ["claude"]}


def test_two_records_of_one_script_and_the_run_command(rows, tmp_path: Path) -> None:
    script = str(tmp_path / "multi" / "main.py")
    rows(_row("first", "Records audio", script_path=script),
         _row("second", "Records video", script_path=script, args=["--video"]),
         _row("plug", "Records nothing", alias="", tags=["Plugin"],
              claude_plugin="plug@market", claude_config_dir=str(tmp_path / "no-config")),
         _row("listed", "Records later", source_repo="listed"))
    _alias("first", script, "--mine")

    hits = {hit["name"]: hit for hit in catalog.search("records")["hits"]}
    assert len(hits) == 4
    assert command_words(hits["First"]["run"]) == [sys.executable, script, "--mine"]
    assert command_words(hits["Second"]["run"]) == [sys.executable, script, "--video"]
    assert hits["Plug"]["run"] is None and hits["Listed"]["run"] is None
    assert hits["Listed"]["note"] == catalog.NOT_CHECKED


def test_an_alias_of_the_same_name_for_another_script_is_not_the_run_command(
        rows, tmp_path: Path) -> None:
    script = str(tmp_path / "mine" / "main.py")
    rows(_row("first", "Records audio", script_path=script, args=["--own"]))
    _alias("first", str(tmp_path / "other" / "main.py"), "--theirs")
    [hit] = catalog.search("records")["hits"]
    assert command_words(hit["run"]) == [sys.executable, script, "--own"]


def test_a_listed_repo_that_apply_would_not_pick_gets_no_install_command(rows) -> None:
    rows(_row("alpha", "thing one"),
         _row("fine", "thing two", name="Fine", source_repo="Fine"),
         _row("big", "thing three", name="Big", source_repo="ALL"),
         _row("twin", "thing four", name="Twin", source_repo="Alpha"))
    hits = {hit["name"]: hit for hit in catalog.search("thing")["hits"]}
    assert hits["Fine"]["install"] is not None
    assert hits["Big"]["install"] is None and hits["Twin"]["install"] is None


@pytest.mark.parametrize("root", [False, True])
def test_the_install_command_names_its_own_row(rows, monkeypatch, tmp_path: Path,
                                               root: bool) -> None:
    tools = [_row("clitool", "thing one"),
             _row("window", "thing two", alias="", tags=["GUI", "Icon"]),
             _row("plug", "thing three", alias="", tags=["Plugin"], claude_plugin="plug@market",
                  claude_config_dir=str(tmp_path / "no-config")),
             _row("Listed-Repo", "thing four", source_repo="Listed-Repo")]
    rows(*tools)
    monkeypatch.setattr(state, "ENTRY_SCRIPT", str(tmp_path / "my tools" / "installer.py"))
    if root:
        monkeypatch.setattr(state, "REPOS", SimpleNamespace(
            root=tmp_path / "the root", reload=lambda: None, installed=lambda name: False))

    hits = catalog.search("thing")["hits"]
    assert len(hits) == len(tools)
    for hit in hits:
        words = command_words(hit["install"])
        middle = ["--root", str(tmp_path / "the root")] if root else []
        assert words[:-2] == [sys.executable, state.ENTRY_SCRIPT, *middle]
        assert words[-2] == "--apply"
        assert [t.name for t in tools if tui_installer._matches(t, words[-1])] == [hit["name"]]


def test_text_is_cleaned_and_cut_and_the_limit_holds(rows) -> None:
    evil = "noise \x1b[31m\u202e\nred " + "x" * 500
    rows(*[_row(f"tool{i:02}", evil, name=evil) for i in range(60)])
    result = catalog.search("noise", limit=3)
    assert result["matched"] == 60 and len(result["hits"]) == 3
    hit = result["hits"][0]
    assert len(hit["does"]) == catalog.DOES_MAX and len(hit["name"]) == 80
    assert all(ch.isprintable() for ch in hit["does"] + hit["name"])
    assert len(catalog.search("noise", limit=999)["hits"]) == catalog.LIMIT_MAX
    line = catalog.search()["all"][0]
    assert len(line) <= len("[ ] tool00: ") + catalog.LINE_MAX


def test_as_text(rows, monkeypatch: pytest.MonkeyPatch) -> None:
    rows(_row("alpha", "Records audio"), _row("beta", "Plays a file"))
    hit = catalog.as_text(catalog.search("audio"), "audio")
    assert hit.startswith("1 of 1 matching tools\n\nAlpha (alpha)\n  Records audio\n")
    assert "  installed  command: no\n" in hit
    assert "  run        " in hit and "  install    " in hit

    miss = catalog.as_text(catalog.search("zzzz"), "zzzz")
    assert miss.splitlines()[0] == "No tool matches. All 2 tools ([x] installed, [?] unknown)"

    monkeypatch.setattr(catalog, "LIST_MAX", 1)
    cut = catalog.as_text(catalog.search())
    assert cut.splitlines() == [
        "2 tools ([x] installed, [?] unknown), the first 1", "[ ] alpha: Records audio"]


def test_without_a_wrapper_the_printed_install_command_runs(tmp_path: Path,
                                                            sandbox_home: Path) -> None:
    """``python3 -m cli_tools_kit install FILE``: the module cannot be run by path."""
    tree, folder, root = tmp_path / "tree", tmp_path / "org", tmp_path / "root"
    (tree / "greeter").mkdir(parents=True)
    folder.mkdir()
    (tree / "greeter" / "requirements.txt").write_text("", encoding="utf-8")
    (tree / "greeter" / "main.py").write_text(
        "import json\nprint(json.dumps([{'name': 'Greeter', 'desktop_file': 'greeter.desktop', "
        "'tags': ['CLI'], 'alias': 'greeter', 'desc': 'greets'}]))\n", encoding="utf-8")
    config = folder / "installer.toml"
    config.write_text(f"[[source]]\nname = \"tree\"\npath = '{tree}'\n", encoding="utf-8")
    kit = str(Path(catalog.__file__).resolve().parent.parent)
    env = dict(os.environ, PYTHONPATH=kit, TOOLS_INSTALLER_SKIP_DEPS="1")

    def run(argv: list) -> subprocess.CompletedProcess:
        return subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True,
                              timeout=180)

    found = run([sys.executable, "-m", "cli_tools_kit", "install", str(config),
                 "--root", str(root), "--search", "greets", "--json"])
    assert found.returncode == 0, found.stderr
    command = json.loads(found.stdout)["hits"][0]["install"]
    words = command_words(command)
    assert words[1:5] == ["-m", "cli_tools_kit", "install", str(config)]
    installed = run(words)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    assert "Done: 1 installed." in installed.stdout


def test_no_install_command_for_the_bare_engine(rows, monkeypatch: pytest.MonkeyPatch) -> None:
    rows(_row("alpha", "Records audio"))
    monkeypatch.setattr(state, "ENTRY_SCRIPT",
                        os.path.join(os.path.dirname(catalog.__file__), "gui_installer.py"))
    result = catalog.search("audio")
    assert result["hits"][0]["install"] is None
    assert "  install " not in catalog.as_text(result)


def test_a_search_leaves_stdin_to_nobody(tmp_path: Path, sandbox_home: Path) -> None:
    """A probe that reads stdin must not wait for the caller's open pipe."""
    tree = tmp_path / "tree"
    (tree / "reader").mkdir(parents=True)
    (tree / "reader" / "requirements.txt").write_text("", encoding="utf-8")
    (tree / "reader" / "main.py").write_text(
        "import json, sys\nsys.stdin.read()\nprint(json.dumps([{'name': 'Reader', "
        "'desktop_file': 'reader.desktop', 'tags': ['CLI'], 'alias': 'reader'}]))\n",
        encoding="utf-8")
    config = tmp_path / "installer.toml"
    config.write_text(f"[[source]]\nname = \"tree\"\npath = '{tree}'\n", encoding="utf-8")
    kit = str(Path(catalog.__file__).resolve().parent.parent)
    process = subprocess.Popen(
        [sys.executable, "-m", "cli_tools_kit", "install", str(config),
         "--root", str(tmp_path / "root"), "--search", "--json"],
        cwd=tmp_path, env=dict(os.environ, PYTHONPATH=kit), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        process.wait(timeout=90)   # stdin stays open the whole time
        assert json.loads(process.stdout.read())["total"] == 1
    finally:
        process.kill()
        process.stdin.close()
        process.stdout.close()


# --- nothing goes out -----------------------------------------------------------

@pytest.fixture
def guard(monkeypatch: pytest.MonkeyPatch) -> list:
    """Records every process but a probe and a local git read, and every connection.

    A record as well as an exception: discovery swallows exceptions.
    """
    seen: list = []
    real = subprocess.Popen

    class Guarded(real):
        def __init__(self, args, *rest, **kwargs):
            argv = [str(a) for a in args]
            probe = argv[0] == sys.executable and argv[2:] == ["--advertise"]
            git_read = Path(argv[0]).stem == "git" and "config" in argv and "clone" not in argv
            if not (probe or git_read):
                seen.append(argv)
                raise OSError("not in a search")
            super().__init__(args, *rest, **kwargs)

    def refuse(*args, **kwargs):
        seen.append(("refused", args))
        raise OSError("not in a search")

    monkeypatch.setattr(subprocess, "Popen", Guarded)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(plugins, "_claude", refuse)
    return seen


def _search(config: Path, root: Path, monkeypatch, capsys, *words: str) -> dict:
    monkeypatch.setattr(sys, "argv", ["installer.py"])
    sources.run_installer(config, argv=["--search", *words, "--json", "--root", str(root)],
                          identity=IDENTITY, entry_script=str(config.with_name("installer.py")))
    return json.loads(capsys.readouterr().out)


def test_a_search_sends_nothing_out(tmp_path: Path, sandbox_home: Path, engine_state, guard,
                                    monkeypatch, capsys) -> None:
    root, marks, tree = tmp_path / "root", tmp_path / "marks", tmp_path / "tree"
    marks.mkdir()
    _tool(root, "never-installed", marks)          # on disk, nobody installed from it
    (tree / "plug").mkdir(parents=True)
    (tree / "plug" / "requirements.txt").write_text("", encoding="utf-8")
    (tree / "plug" / "main.py").write_text(
        "import json\nprint(json.dumps([{'name': 'Plug', 'desktop_file': 'plug.desktop', "
        "'desc': 'a plug', 'tags': ['Plugin'], 'claude_plugin': 'plug@market', "
        "'claude_marketplace': 'acme/plug'}]))\n", encoding="utf-8")
    (sandbox_home / ".claude" / "plugins").mkdir(parents=True)
    (sandbox_home / ".claude" / "plugins" / "installed_plugins.json").write_text(
        "{}", encoding="utf-8")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    _listing(Path(IDENTITY.cache_path), "never-installed")
    config = tmp_path / "installer.toml"
    config.write_text(f"[[source]]\norg = \"acme\"\n[[source]]\nname = \"tree\"\n"
                      f"path = '{tree}'\n", encoding="utf-8")

    result = _search(config, root, monkeypatch, capsys, "never", "plug")

    hits = {hit["name"]: hit for hit in result["hits"]}
    assert hits["never-installed"]["note"] == catalog.NOT_CHECKED
    assert hits["Plug"]["installed"]["command"] is None
    assert guard == []
    assert not list(marks.iterdir()), "the listed repo's main.py ran"


def test_a_search_without_a_listing_or_a_root_creates_nothing(
        tmp_path: Path, sandbox_home: Path, engine_state, guard, monkeypatch, capsys) -> None:
    config = tmp_path / "installer.toml"
    config.write_text('[[source]]\norg = "acme"\n', encoding="utf-8")
    root = tmp_path / "missing"

    result = _search(config, root, monkeypatch, capsys)

    assert result == {"total": 0, "matched": 0, "all": []}
    assert guard == [] and not root.exists()
