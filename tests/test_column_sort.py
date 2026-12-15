"""Tests for column ordering in the GUI installer."""

from __future__ import annotations

from pathlib import Path

import pytest

import cli_tools_kit.gui_installer as gi
from cli_tools_kit import install, state


# --- Pure sort-logic tests (no display required) ------------------------------


def test_next_sort_state_three_state_cycle() -> None:
    # Tool defaults to ascending: A→Z, Z→A, grouped (None).
    assert gi._next_sort_state(None, False, "tool") == ("tool", False)
    assert gi._next_sort_state("tool", False, "tool") == ("tool", True)
    assert gi._next_sort_state("tool", True, "tool") == (None, False)

    # Numeric/boolean columns default to descending: high→low, low→high, grouped (None).
    for col in ("uses", "status", "skill", "mcp", "icon", "autostart"):
        assert gi._next_sort_state(None, False, col) == (col, True)
        assert gi._next_sort_state(col, True, col) == (col, False)
        assert gi._next_sort_state(col, False, col) == (None, False)

    # Switching to another column starts at that column's default direction.
    assert gi._next_sort_state("tool", True, "uses") == ("uses", True)
    assert gi._next_sort_state("uses", True, "tool") == ("tool", False)


def test_sort_group_items_keeps_ties_alphabetical() -> None:
    items = [("Zeta", 0), ("Alpha", 5), ("Beta", 0), ("Gamma", 5)]

    desc = gi._sort_group_items(
        items, "uses", True,
        value_fn=lambda x: x[1],
        name_fn=lambda x: x[0].casefold(),
    )
    assert [x[0] for x in desc] == ["Alpha", "Gamma", "Beta", "Zeta"]

    asc = gi._sort_group_items(
        items, "uses", False,
        value_fn=lambda x: x[1],
        name_fn=lambda x: x[0].casefold(),
    )
    assert [x[0] for x in asc] == ["Beta", "Zeta", "Alpha", "Gamma"]

    by_name_desc = gi._sort_group_items(
        items, "tool", True,
        value_fn=lambda x: x[0].casefold(),
        name_fn=lambda x: x[0].casefold(),
    )
    assert [x[0] for x in by_name_desc] == ["Zeta", "Gamma", "Beta", "Alpha"]


# --- Tk GUI integration tests (skipped when tkinter or display is absent) -----


@pytest.fixture
def tk_app(sandbox_home: Path, tmp_path: Path, monkeypatch):
    tkinter = pytest.importorskip("tkinter")
    try:
        root = tkinter.Tk()
    except tkinter.TclError as exc:
        pytest.skip(f"no display: {exc}")

    cfg_dir = tmp_path / "cfg"
    monkeypatch.setattr(state, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(state, "CONFIG_FILE", str(cfg_dir / "settings.json"))
    monkeypatch.setattr(state, "CUSTOM_ICONS_DIR", str(cfg_dir / "icons"))

    def script(name: str) -> Path:
        p = tmp_path / name / "main.py"
        p.parent.mkdir()
        p.write_text("", encoding="utf-8")
        return p

    def entry(name: str, category: str, **fields) -> gi.ToolEntry:
        base: dict = dict(
            name=name,
            desktop_file=f"{name.lower()}.desktop",
            script_path=str(script(name.lower().replace(" ", "_"))),
            args=[],
            icon="utilities-terminal",
            description=f"{name} description",
            terminal=False,
            category=category,
            capability=category.lower(),
        )
        base.update(fields)
        return gi.ToolEntry(**base)

    grouped_script = script("voice_group")
    tools = [
        entry("Zeta", "B-Group", tags=["CLI"], alias="zeta", skill_name="zeta"),
        entry("Alpha", "A-Group", tags=["CLI"], alias="alpha", mcp_name="alpha-mcp",
              mcp_command=["echo", "hi"]),
        entry("Mid", "B-Group", tags=["GUI", "Icon"], default_autostart=True),
        gi.ToolEntry(
            name="Voice", desktop_file="voice.desktop", script_path=str(grouped_script),
            args=[], icon="utilities-terminal", description="Voice parent",
            terminal=False, category="A-Group", capability="a-group", tags=["GUI", "Icon"],
        ),
        gi.ToolEntry(
            name="Voice (Private)", desktop_file="voice-priv.desktop",
            script_path=str(grouped_script), args=["--private"], icon="utilities-terminal",
            description="Voice child", terminal=False, category="A-Group",
            capability="a-group", tags=["GUI", "Icon"],
        ),
    ]

    # Deterministic usage counts and install states.
    monkeypatch.setattr(gi, "get_all_usage_counts",
                        lambda: {"zeta": 42, "alpha": 5, "mid": 100})
    installed_names = {"Zeta", "Mid"}
    stale_names = {"Mid"}
    monkeypatch.setattr(install, "is_installed", lambda t: t.name in installed_names)
    monkeypatch.setattr(install, "needs_update", lambda t: t.name in stale_names)

    errors: list = []
    root.report_callback_exception = lambda *exc: errors.append(exc)
    app = gi.InstallerApp(root, tools)
    root.update()
    yield root, app, errors
    root.destroy()


def _visible_group_order(app: gi.InstallerApp) -> list[str]:
    """Return parent tool names in their visual grid-row order (excluding hidden rows)."""
    placed = []
    for gd in app.tool_group_data:
        frame = gd["always_frames"][0]
        info = frame.grid_info()
        if info:
            placed.append((int(info["row"]), gd["tools"][0].name))
    placed.sort(key=lambda pair: pair[0])
    return [name for _, name in placed]


def _visible_categories(app: gi.InstallerApp) -> list[str]:
    return [name for name, frame in app.category_widgets.items() if frame.grid_info()]


def test_gui_column_sort_cycles_and_reorders_rows(tk_app) -> None:
    root, app, errors = tk_app

    # Default view is grouped by category: A-Group (Alpha, Voice), then B-Group (Zeta, Mid).
    assert _visible_categories(app) == ["a-group", "b-group"]
    default_order = _visible_group_order(app)
    assert default_order == ["Alpha", "Voice", "Zeta", "Mid"]

    # Sort by Uses (descending): Mid (100), Zeta (42), Alpha (5), Voice (0).
    app._on_sort_column("uses")
    root.update()
    assert _visible_categories(app) == []
    assert _visible_group_order(app) == ["Mid", "Zeta", "Alpha", "Voice"]
    assert app._header_labels["uses"].cget("text") == "Uses ▼"

    # Click Uses again -> ascending: Voice (0), Alpha (5), Zeta (42), Mid (100).
    app._on_sort_column("uses")
    root.update()
    assert _visible_group_order(app) == ["Voice", "Alpha", "Zeta", "Mid"]
    assert app._header_labels["uses"].cget("text") == "Uses ▲"

    # 3rd click -> back to grouped default with category bands restored.
    app._on_sort_column("uses")
    root.update()
    assert _visible_categories(app) == ["a-group", "b-group"]
    assert _visible_group_order(app) == default_order
    assert app._header_labels["uses"].cget("text") == "Uses"

    # Sort by Status (descending): Mid (Needs Update), Zeta (Installed), then Alpha & Voice (A→Z).
    app._on_sort_column("status")
    root.update()
    assert _visible_group_order(app) == ["Mid", "Zeta", "Alpha", "Voice"]
    assert app._header_labels["status"].cget("text") == "Status ▼"

    # Sort by Tool (ascending then descending).
    app._on_sort_column("tool")
    root.update()
    assert _visible_group_order(app) == ["Alpha", "Mid", "Voice", "Zeta"]
    assert app._header_labels["tool"].cget("text") == "Tool ▲"
    assert app._header_labels["status"].cget("text") == "Status"

    app._on_sort_column("tool")
    root.update()
    assert _visible_group_order(app) == ["Zeta", "Voice", "Mid", "Alpha"]
    assert app._header_labels["tool"].cget("text") == "Tool ▼"

    # Sort by Skill, MCP, Auto-Start.
    app._on_sort_column("skill")
    root.update()
    assert _visible_group_order(app)[0] == "Zeta"

    app._on_sort_column("mcp")
    root.update()
    assert _visible_group_order(app)[0] == "Alpha"

    app._on_sort_column("autostart")
    root.update()
    assert _visible_group_order(app)[0] == "Mid"

    assert errors == []


def test_gui_sort_preserves_unsaved_edits_search_and_theme_rebuild(tk_app) -> None:
    root, app, errors = tk_app

    # Toggle an unsaved install checkbox before sorting.
    alpha_key = "A-Group_Alpha"
    assert app.check_vars[alpha_key].get() is False
    app.check_vars[alpha_key].set(True)

    app._on_sort_column("uses")
    root.update()
    # Unsaved checkbox edit survives re-gridding.
    assert app.check_vars[alpha_key].get() is True

    # Combine search filter with active column sort.
    app.search_var.set("a")  # matches Alpha, Zeta, and Voice ("parent"/"Private") — not Mid
    root.update()
    assert _visible_group_order(app) == ["Zeta", "Alpha", "Voice"]  # 42 > 5 > 0

    # Clear search -> all 4 groups still sorted by Uses descending.
    app._clear_search()
    root.update()
    assert _visible_group_order(app) == ["Mid", "Zeta", "Alpha", "Voice"]

    # Theme rebuild preserves active sort state.
    app._apply_theme("light")
    root.update()
    assert app._sort_col == "uses"
    assert app._sort_desc is True
    assert _visible_group_order(app) == ["Mid", "Zeta", "Alpha", "Voice"]
    assert app._header_labels["uses"].cget("text") == "Uses ▼"

    assert errors == []


def test_mcp_sort_value_without_a_box_asks_the_harnesses(monkeypatch) -> None:
    from types import SimpleNamespace
    from cli_tools_kit import mcp_servers
    seen = []
    monkeypatch.setattr(mcp_servers, "registered_with",
                        lambda name, targets, argv=None: seen.append((name, argv)) or ["t"])
    app = SimpleNamespace(mcp_vars={}, _targets=lambda: ([], ["harness"]))
    value = lambda **kw: gi.InstallerApp._column_sort_value(  # noqa: E731
        app, SimpleNamespace(category="c", name="n", **kw), "mcp", {})
    assert value(mcp_name="m", mcp_command=["x"]) == 2 and seen == [("m", ["x"])]
    assert value(mcp_name="m", mcp_command=[]) == 0     # no box is drawn for it
