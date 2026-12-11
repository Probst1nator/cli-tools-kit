"""ROOT_DIR/.env is read, never exported: the tools the installer starts must not see it."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("dotenv")

NAME = "CTK_TEST_ENV_FILE_MARKER"


def _tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    tool = root / "echo"
    tool.mkdir(parents=True)
    # --advertise prints what the child sees of the variable in its description.
    (tool / "main.py").write_text(
        "import json, os, sys\n"
        f"seen = os.environ.get('{NAME}', 'unset')\n"
        "print(json.dumps([{'name': 'Echo', 'desktop_file': 'echo.desktop',\n"
        "                   'desc': seen, 'tags': ['CLI'], 'alias': 'echo'}]))\n",
        encoding="utf-8")
    (tool / "requirements.txt").write_text("# none\n", encoding="utf-8")
    (root / ".env").write_text(f"{NAME}=from-the-file\nOTHER=1\n", encoding="utf-8")
    return root


def test_the_env_file_is_read_into_a_dict_and_not_into_the_environment(
        tmp_path: Path, engine_state, monkeypatch) -> None:
    from cli_tools_kit import state
    monkeypatch.delenv(NAME, raising=False)
    monkeypatch.setattr(state, "ROOT_DIR", str(_tree(tmp_path)))
    state._load_env()
    assert state.ENV_FILE_VALUES[NAME] == "from-the-file"
    assert NAME not in os.environ


def test_a_tool_started_by_discovery_does_not_see_the_env_file(
        tmp_path: Path, engine_state, monkeypatch) -> None:
    from cli_tools_kit import discovery, state
    monkeypatch.delenv(NAME, raising=False)
    root = _tree(tmp_path)
    monkeypatch.setattr(state, "ROOT_DIR", str(root))
    state._load_env()
    entries = discovery.get_metadata_native(str(root / "echo" / "main.py"), "")
    assert [e.description for e in entries] == ["unset"]


def test_a_variable_the_user_set_still_reaches_the_tool(
        tmp_path: Path, engine_state, monkeypatch) -> None:
    from cli_tools_kit import discovery, state
    monkeypatch.setenv(NAME, "from-the-shell")
    root = _tree(tmp_path)
    monkeypatch.setattr(state, "ROOT_DIR", str(root))
    state._load_env()
    entries = discovery.get_metadata_native(str(root / "echo" / "main.py"), "")
    assert [e.description for e in entries] == ["from-the-shell"]
