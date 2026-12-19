"""cli_tools_kit.testing: the protocol check tools run in their own tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cli_tools_kit.testing import (
    advertise_errors, assert_advertises, assert_repo_named_after_tool, repo_name,
    repo_name_errors, validate_advertise,
)

EXAMPLE_TOOL = (Path(__file__).resolve().parent.parent
                / "examples" / "org-installer" / "greeter" / "main.py")

GOOD = {"name": "Greeter", "desktop_file": "greeter.desktop", "icon": "x",
        "desc": "Say hello", "tags": ["CLI"], "alias": "greeter"}


def test_the_example_tool_advertises_correctly() -> None:
    assert_advertises(str(EXAMPLE_TOOL))


def test_a_valid_entry_has_no_errors() -> None:
    assert validate_advertise([GOOD]) == []
    assert validate_advertise(GOOD) == []   # a single object is tolerated
    assert validate_advertise([{**GOOD, "future_field": 1}]) == []
    assert validate_advertise([{**GOOD, "replaces": ["greet", "old.greeter"]}]) == []


@pytest.mark.parametrize("entry, needle", [
    ({k: v for k, v in GOOD.items() if k != "desc"}, "missing required field 'desc'"),
    ({**GOOD, "alias": ""}, "'alias' is required"),
    ({**GOOD, "tags": ["CLI", "Tray"]}, "unknown tags ['Tray']"),
    ({**GOOD, "terminal": "yes"}, "'terminal' must be bool"),
    ({**GOOD, "args": ["--a", 3]}, "'args' must be a list of strings"),
    ({**GOOD, "skill_status": "fresh"}, "skill_status must be one of"),
    ({**GOOD, "autostart_conditions": ["battery"]}, "unknown autostart_conditions"),
    ({**GOOD, "replaces": "greet"}, "'replaces' must be list"),
    ({**GOOD, "replaces": ["greet", "two words", 3]}, "replaces holds what is no single name"),
])
def test_each_protocol_break_is_named(entry: dict, needle: str) -> None:
    errors = validate_advertise([entry])
    assert any(needle in e for e in errors), errors


def test_an_empty_list_is_an_error() -> None:
    assert validate_advertise([]) != []


def test_a_slow_probe_is_reported(tmp_path: Path) -> None:
    script = tmp_path / "slow.py"
    script.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
    errors = advertise_errors(str(script), timeout=0.5)
    assert errors and "longer than 0.5s" in errors[0]


def test_output_besides_the_json_is_reported(tmp_path: Path) -> None:
    script = tmp_path / "chatty.py"
    script.write_text("print('loading...')\nprint('[]')\n", encoding="utf-8")
    errors = advertise_errors(str(script))
    assert errors and "no valid JSON" in errors[0]


# --- the repo is named after its tool ------------------------------------------

def _tool(folder: Path, script: str = "main.py", alias: str = "greeter") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "requirements.txt").write_text("", encoding="utf-8")
    (folder / script).write_text(
        "import json, sys\n"
        "if '--advertise' in sys.argv:\n"
        f"    print(json.dumps([{{'name': 'Greeter', 'desktop_file': '{alias}.desktop',"
        f" 'icon': 'x', 'desc': 'd', 'tags': ['CLI'], 'alias': '{alias}'}}]))\n",
        encoding="utf-8")
    return folder / script


def _checkout(folder: Path, url: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    subprocess.run(["git", "-C", str(folder), "remote", "add", "origin", url], check=True)
    return folder


@pytest.fixture
def no_ci_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    # The kit's own CI sets GITHUB_REPOSITORY to cli-tools-kit.
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)


def test_the_repo_name_comes_from_origin(tmp_path: Path, no_ci_repo: None) -> None:
    https = _checkout(tmp_path / "a", "https://github.com/acme/greeter.git")
    ssh = _checkout(tmp_path / "b", "git@github.com:acme/greeter")
    assert repo_name(str(https)) == "greeter" == repo_name(str(ssh))
    assert repo_name(str(tmp_path / "c")) is None


def test_github_repository_wins_over_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _checkout(tmp_path / "greeter", "https://github.com/acme/old.git")
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/greeter")
    assert repo_name(str(folder)) == "greeter"


def test_a_repo_named_after_its_tool_passes(tmp_path: Path, no_ci_repo: None) -> None:
    script = _tool(_checkout(tmp_path / "greeter", "https://github.com/acme/greeter.git"))
    assert repo_name_errors(str(script)) == []
    assert_repo_named_after_tool(str(script))


def test_a_repo_named_otherwise_fails(tmp_path: Path, no_ci_repo: None) -> None:
    script = _tool(_checkout(tmp_path / "hello", "https://github.com/acme/hello.git"))
    with pytest.raises(AssertionError, match=r"named 'hello', but its tool answers to \['Greeter', 'greeter'\]"):
        assert_repo_named_after_tool(str(script))


def test_a_clone_that_still_has_the_old_url_fails(tmp_path: Path, no_ci_repo: None) -> None:
    script = _tool(_checkout(tmp_path / "greeter", "https://github.com/acme/hello.git"))
    assert "git remote set-url origin" in repo_name_errors(str(script))[0]


def test_a_script_a_fresh_clone_would_not_find_fails(tmp_path: Path, no_ci_repo: None) -> None:
    # The checkout's folder still has the old name, which the script is named after.
    folder = _checkout(tmp_path / "old-greeter", "https://github.com/acme/greeter.git")
    _tool(folder, script="old_greeter.py")
    errors = repo_name_errors(str(folder))
    assert len(errors) == 1 and "main.py or greeter.py" in errors[0]
    _tool(folder, script="greeter.py")
    assert repo_name_errors(str(folder)) == []


def test_a_repo_of_several_tools_needs_no_one_name(tmp_path: Path, no_ci_repo: None) -> None:
    folder = _checkout(tmp_path / "suite", "https://github.com/acme/suite.git")
    _tool(folder / "greeter")
    _tool(folder / "waver", alias="waver")
    assert repo_name_errors(str(folder)) == []


def test_without_a_checkout_there_is_nothing_to_compare(tmp_path: Path, no_ci_repo: None) -> None:
    script = _tool(tmp_path / "loose")
    assert repo_name_errors(str(script)) == []
    assert "answers to" in repo_name_errors(str(script), repo="other")[0]


def test_a_repo_without_a_tool_fails(tmp_path: Path, no_ci_repo: None) -> None:
    folder = _checkout(tmp_path / "greeter", "https://github.com/acme/greeter.git")
    assert "no tool in" in repo_name_errors(str(folder))[0]
