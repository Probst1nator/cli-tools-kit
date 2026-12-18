"""The alias file: what the writer emits is what the reader parses back.

A path or an argument with a space, a ``;`` or a ``'`` must stay one word all
the way through: written by ToolInstaller, read by the engine, matched against
the script, swept as an orphan, and run by a real shell.
"""

from __future__ import annotations

import json
import shutil
import sys
import subprocess
from pathlib import Path

import pytest

from cli_tools_kit import ToolInstaller, ToolMetadata, install, sweep
from cli_tools_kit.tool_installer import command_words, parse_alias_line

pytestmark = pytest.mark.usefixtures("linux_host")

ARGS = ["a b;touch PWNED", "it's", "x'y\"z", "$HOME"]


def _script(tmp_path: Path) -> Path:
    folder = tmp_path / "Bob's tools; x"
    folder.mkdir()
    script = folder / "t y.py"
    script.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    return script


def _install(engine, script: Path, args) -> None:
    installer = ToolInstaller(str(script), ToolMetadata(
        name="T", desktop_file="t.desktop", icon="x", desc="d", tags=["CLI"],
        alias="t1", args=list(args)), identity=engine.IDENTITY)
    installer.install()


def test_the_reader_returns_the_words_the_writer_took(engine, tmp_path: Path) -> None:
    script = _script(tmp_path)
    _install(engine, script, ARGS)
    cmd = install._load_aliases()["t1"]
    import sys
    assert command_words(cmd) == [sys.executable, str(script), *ARGS]


def test_saving_again_changes_nothing(engine, tmp_path: Path) -> None:
    """Each save used to wrap the quotes once more ('"'"' grew on every run)."""
    script = _script(tmp_path)
    _install(engine, script, ARGS)
    path = Path(engine.ALIASES_FILE)
    first = path.read_text(encoding="utf-8")
    for _ in range(3):
        install._save_aliases(install._load_aliases())
    assert path.read_text(encoding="utf-8") == first


def test_the_script_is_found_and_is_not_an_orphan(engine, tmp_path: Path) -> None:
    script = _script(tmp_path)
    _install(engine, script, ARGS)
    assert install._find_alias_for_script(str(script)) == "t1"
    assert sweep.find_orphan_aliases() == []
    script.unlink()
    assert [o.script_path for o in sweep.find_orphan_aliases()] == [str(script)]


@pytest.mark.skipif(shutil.which("bash") is None or sys.platform == "win32",
                    reason="needs bash; Windows reads shims, not the alias file")
def test_a_shell_runs_it_with_the_same_arguments(engine, tmp_path: Path) -> None:
    script = _script(tmp_path)
    _install(engine, script, ARGS)
    work = tmp_path / "work"
    work.mkdir()
    out = subprocess.run(
        ["bash", "-c", f"shopt -s expand_aliases\nsource '{engine.ALIASES_FILE}'\nt1 extra\n"],
        cwd=work, capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [*ARGS, "extra"]
    assert not (work / "PWNED").exists()          # the ";" did not start a command


def test_an_alias_line_from_an_older_version_still_reads() -> None:
    old = """alias t='/usr/bin/python3 "/opt/my tools/x.py" --a'"""
    assert parse_alias_line(old) == ("t", '/usr/bin/python3 "/opt/my tools/x.py" --a')
    assert command_words(parse_alias_line(old)[1]) == [
        "/usr/bin/python3", "/opt/my tools/x.py", "--a"]
    assert parse_alias_line("alias t='cmd'  # tag") == ("t", "cmd")
    assert parse_alias_line("# not an alias") is None
