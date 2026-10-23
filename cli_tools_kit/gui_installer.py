#!/usr/bin/env python3
"""
Reusable tkinter GUI installer engine.

Autodetects tools that speak the cli-tools-kit ``--advertise`` protocol and
offers batch management of their desktop shortcuts / bash aliases / skills.

This module used to live as ``tools/installer.py``; it was lifted into
cli-tools-kit so multiple project trees can share one full-featured GUI instead
of each maintaining a forked copy. It is driven entirely by module-level
configuration (``state.py``) which a thin wrapper sets via ``run(...)`` before
launching:

    # tools/installer.py
    from cli_tools_kit import gui_installer as gi
    gi.run(root_dir=HERE, entry_script=__file__)

    # AutomatedAlchemy/installer.py — flat tree + repo-cache + skill-only check
    gi.DISCOVERER = alchemy_discoverer
    gi.PRE_DISCOVERY = ensure_repos
    gi.CHECK_RECONCILE_SHORTCUTS = False
    ...
    gi.run(root_dir=HERE, entry_script=__file__, window_title="...")

Standalone (``python -m cli_tools_kit.gui_installer`` / the ``cli-tool-installer``
console script) it scans the current working directory with the default
``tools_*/<tool>/main.py`` layout. Other layouts are supported through the
``discoverer`` hook, and ``group_by`` chooses whether the GUI bands rows by the
advertised ``capability`` (default) or by the ``category`` the discoverer
assigned.

The engine behind the window lives in its own modules: ``state`` (the
configuration above), ``settings``, ``discovery``, ``install``, ``sweep``
(orphans), ``autostart``, ``icons`` and ``cli`` (``main``, ``run``). This module
holds the tkinter window, ``InstallerApp``, and still answers for every name
that moved, so ``gi.IDENTITY`` and ``gi.install_tool = ...`` keep working.
"""

# Annotations are deferred so the module imports without Pillow. Several
# signatures mention ImageTk/Image, which are None when Pillow is absent;
# evaluating them at def time made "pip install cli-tools-kit" (no [gui]
# extra) fail at import, despite the icon code degrading fine at runtime.
from __future__ import annotations

import os
import sys
import subprocess
import queue
import threading
from concurrent.futures import ThreadPoolExecutor

# tkinter is a separate package on Debian/Ubuntu (python3-tk) and absent on
# servers. The headless paths and the curses screen (tui_installer) must keep
# working without it, so the import is optional; main() picks the screen.
try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    _HAVE_TK = True
except ImportError:  # pragma: no cover - exercised only where python3-tk is missing
    tk = ttk = filedialog = messagebox = None
    _HAVE_TK = False
from typing import Dict, List, Optional

from . import host, state, settings, discovery, install, sweep, autostart, icons, cli
from . import startup_timing, upgrade
from .autostart_gate import (
    _parse_hhmm,
    current_ssids,
)

from .icons import Image, ImageTk, _HAVE_PIL  # None/False without Pillow

# Usage tracking (optional - graceful fallback if module missing)
try:
    from _shared.usage_tracker import get_all_usage_counts
except ImportError:
    def get_all_usage_counts() -> Dict[str, int]:
        return {}


def _gemini_client():
    """(GeminiClient, ModelTier) from the tree's ``_shared.gemini``, or (None, None).

    Imported on first use, not with this module: it loads google.generativeai,
    about 1.5 s, and only the icon dialog's prompt variations need it.
    """
    try:
        from _shared.gemini import GeminiClient, ModelTier
    except ImportError:
        return None, None
    return GeminiClient, ModelTier


def _file_snapshot(path: str):
    """(content, mode) of a file, or None when it does not exist or cannot be read."""
    try:
        with open(path, "rb") as f:
            return f.read(), os.stat(path).st_mode
    except OSError:
        return None


# ================= LAYOUT =================

DEBUG_LAYOUT = False  # Set to True to color-code layout frames for debugging

# Right-hand table columns — (key, pixel width) — shared by the header row and
# every tool row via InstallerApp._build_right_cells, so the 1px column grid
# lines align across header, single, parent and child rows.
RIGHT_COLS = (
    ("uses", 55),
    ("status", 115),
    ("skill", 65),
    ("mcp", 55),
    ("hook", 55),
    ("icon", 50),
    ("autostart", 85),
)

# The texts each right-hand column shows. A column is made wide enough for its
# longest text in the current font, so "✗ Not installed" is not cut off when
# the display scaling makes the font larger than the widths above assume.
# Header texts include the sort arrow (" ▼") so clicking a column to sort never
# clips the label or shifts column widths.
_COLUMN_TEXTS = {
    "uses": ("Uses ▼", "9999"),
    "status": ("Status ▼", "✓ Installed", "✗ Not installed", "⟳ Needs Update",
               "⟳ Skill update", "⟳ Update + skill"),
    "skill": ("Skill ▼",),
    "mcp": ("MCP ▼",),
    "hook": ("Hook ▼",),
    "icon": ("Icon ▼",),
    "autostart": ("Auto-Start ▼",),
}

# Sortable columns: (key, header_label, default_descending).
# Clicking a column cycles: default direction → reversed → default grouped view.
_SORT_COLUMNS = (
    ("tool", "Tool", False),
    ("uses", "Uses", True),
    ("status", "Status", True),
    ("skill", "Skill", True),
    ("mcp", "MCP", True),
    ("hook", "Hook", True),
    ("icon", "Icon", True),
    ("autostart", "Auto-Start", True),
)
_SORT_LABELS = {key: label for key, label, _ in _SORT_COLUMNS}
_SORT_DEFAULT_DESC = {key: desc for key, _, desc in _SORT_COLUMNS}


def _next_sort_state(current_col: Optional[str], current_desc: bool,
                     clicked_col: str) -> tuple[Optional[str], bool]:
    """Return (next_col, next_desc) for a 3-state column header click cycle."""
    default_desc = _SORT_DEFAULT_DESC.get(clicked_col, False)
    if current_col != clicked_col:
        return clicked_col, default_desc
    if current_desc == default_desc:
        return clicked_col, not default_desc
    return None, False


def _sort_group_items(items: list, col: str, descending: bool,
                      value_fn, name_fn) -> list:
    """Return *items* ordered by *col* with A→Z *name_fn* tie-breaking."""
    if col == "tool":
        return sorted(items, key=name_fn, reverse=descending)
    # Timsort is stable: sort by A→Z name first so ties stay alphabetical
    # regardless of whether the primary column is ascending or descending.
    by_name = sorted(items, key=name_fn)
    return sorted(by_name, key=value_fn, reverse=descending)

_DEBUG_CELL_COLORS = {
    "uses": "#00ffff",
    "status": "#0000ff",
    "skill": "#00ff88",
    "mcp": "#88ff00",
    "hook": "#ff8800",
    "icon": "#ffff00",
    "autostart": "#ff00ff",
}

# Outer left/right margin of the tools table. Header, category bands and tool
# rows all use the same margin (via _table_row_surface) so the table's outer
# edges form one continuous line.
TABLE_PADX = (10, 20)

# ttk style swaps applied to a row's widgets while hovered (base → hover
# variant), plus the reverse for restore. The hover variants only tint the
# widget backgrounds to the row-highlight color — no size or text-color change.
# See _set_row_emphasis / _apply_theme.
_ROW_HOVER_STYLES = {
    "Card.TFrame": "CardHover.TFrame",
    "Card.TLabel": "CardHover.TLabel",
    "CardToolName.TLabel": "CardHoverToolName.TLabel",
    "CardMuted.TLabel": "CardHoverMuted.TLabel",
    "Card.TCheckbutton": "CardHover.TCheckbutton",
}
_ROW_HOVER_STYLES_REV = {v: k for k, v in _ROW_HOVER_STYLES.items()}


# ================= GUI APPLICATION =================

class InstallerApp:
    # Theme definitions: emoji, name, colors
    THEMES = {
        "light": {
            "emoji": "☀️",
            "name": "Light",
            "bg": "#f5f5f5",
            "fg": "#2c3e50",
            "title": "#2980b9",
            "category": "#e67e22",
            "accent": "#3498db",
            "muted": "#7f8c8d",
            "success": "#27ae60",
            "error": "#e74c3c",
            "tag_gui": "#3498db",   # Blue for GUI
            "tag_cli": "#8e44ad",   # Purple for CLI
            "tag_icon": "#27ae60",  # Green for Icon
            "canvas_bg": "#f5f5f5",
            "panel": "#ffffff",
            "panel2": "#ececec",
            "border": "#dcdcdc",
            "log_bg": "#1e1e1e",
            "log_fg": "#d4d4d4",
        },
        "dark": {
            "emoji": "🌙",
            "name": "Dark",
            "bg": "#1e1e1e",
            "fg": "#d4d4d4",
            "title": "#61afef",
            "category": "#e5c07b",
            "accent": "#61afef",
            "muted": "#5c6370",
            "success": "#98c379",
            "error": "#e06c75",
            "tag_gui": "#61afef",   # Blue for GUI
            "tag_cli": "#c678dd",   # Purple for CLI
            "tag_icon": "#98c379",  # Green for Icon
            "canvas_bg": "#1e1e1e",
            "panel": "#282c34",
            "panel2": "#22262d",
            "border": "#3a3f4b",
            "log_bg": "#282c34",
            "log_fg": "#abb2bf",
        },
        "forest": {
            "emoji": "🌲",
            "name": "Forest",
            "bg": "#1a2f1a",
            "fg": "#c8e6c9",
            "title": "#81c784",
            "category": "#a5d6a7",
            "accent": "#66bb6a",
            "muted": "#6b8e6b",
            "success": "#4caf50",
            "error": "#ef5350",
            "tag_gui": "#64b5f6",   # Blue for GUI
            "tag_cli": "#ba68c8",   # Purple for CLI
            "tag_icon": "#81c784",  # Green for Icon
            "canvas_bg": "#1a2f1a",
            "panel": "#234023",
            "panel2": "#1e371e",
            "border": "#335633",
            "log_bg": "#0d1f0d",
            "log_fg": "#a5d6a7",
        },
        "ocean": {
            "emoji": "🌊",
            "name": "Ocean",
            "bg": "#0a1929",
            "fg": "#b2ebf2",
            "title": "#4dd0e1",
            "category": "#80deea",
            "accent": "#26c6da",
            "muted": "#546e7a",
            "success": "#26a69a",
            "error": "#ef5350",
            "tag_gui": "#4dd0e1",   # Cyan for GUI
            "tag_cli": "#ce93d8",   # Purple for CLI
            "tag_icon": "#26a69a",  # Teal for Icon
            "canvas_bg": "#0a1929",
            "panel": "#0f2740",
            "panel2": "#0c2034",
            "border": "#1c3a57",
            "log_bg": "#001e3c",
            "log_fg": "#80deea",
        },
        "sunset": {
            "emoji": "🌅",
            "name": "Sunset",
            "bg": "#2d1b2d",
            "fg": "#ffd6e0",
            "title": "#ff8a80",
            "category": "#ffab91",
            "accent": "#ff7043",
            "muted": "#8d6e8d",
            "success": "#c5e1a5",
            "error": "#ff5252",
            "tag_gui": "#ff8a80",   # Coral for GUI
            "tag_cli": "#ea80fc",   # Pink for CLI
            "tag_icon": "#c5e1a5",  # Light green for Icon
            "canvas_bg": "#2d1b2d",
            "panel": "#3d283d",
            "panel2": "#342134",
            "border": "#523a52",
            "log_bg": "#1a0a1a",
            "log_fg": "#ffccbc",
        },
    }

    def __init__(self, root: tk.Tk, tools: List[discovery.ToolEntry]):
        self.root = root
        self.root.withdraw()  # Hide until properly sized
        self.tools = tools
        self.root.title(state.WINDOW_TITLE)
        self._set_window_icon()
        saved_theme = settings.load_config().get("theme", "ocean")
        self.current_theme = saved_theme if saved_theme in self.THEMES else "ocean"

        self.check_vars: Dict[str, tk.BooleanVar] = {}
        self.autostart_vars: Dict[str, tk.BooleanVar] = {}  # Autostart checkboxes
        self.autostart_gears: Dict[str, ttk.Label] = {}  # ⚙ beside the checkbox, for tools with conditions
        self.skill_vars: Dict[str, tk.BooleanVar] = {}      # Per-row "Skill" checkbox (only for tools with skill_name)
        self.mcp_vars: Dict[str, tk.BooleanVar] = {}        # Per-row "MCP" checkbox (only for tools with mcp_name)
        self.hook_vars: Dict[str, tk.BooleanVar] = {}       # Per-row "Hook" checkbox (only for tools with claude_hooks)
        # Each box's state when the row was built: a box that was already
        # ticked adds no new harness on Apply (_apply_worker).
        self.skill_was: Dict[str, bool] = {}
        self.mcp_was: Dict[str, bool] = {}
        self.hook_was: Dict[str, bool] = {}
        self._harnesses = None   # (skill targets, MCP targets) this host has; see _targets()
        self._hook_harnesses = None   # hook targets this host has; see _hook_targets()
        self.status_labels: Dict[str, ttk.Label] = {}
        self.icon_labels: Dict[str, ttk.Label] = {}  # For displaying tool icons
        self.icon_cache: Dict[str, Optional[ImageTk.PhotoImage]] = {}  # Prevent GC
        self.tools_by_key: Dict[str, discovery.ToolEntry] = {}  # For icon click lookup
        self.tk_frames: List[tk.Frame] = []  # tk.Frame instances that need bg updates on theme change
        self.tk_widgets: List[tk.Widget] = []  # Other tk widgets that need bg updates
        with startup_timing.phase("usage counts"):
            self.usage_counts: Dict[str, int] = get_all_usage_counts()  # Tool usage statistics

        # What upgrade.check() found; the strip above the table shows it and
        # survives a theme rebuild.
        self._upgrade_items: List[upgrade.Item] = []
        self._versions_checking = False   # an upgrade.check() thread is running
        self._check_again: Optional[bool] = None   # a check asked for meanwhile; its force

        # Search/filter and column-sort tracking
        self.search_var = tk.StringVar()
        self.category_widgets: Dict[str, tk.Widget] = {}  # category_name -> frame
        self._category_order: List[str] = []
        self.tool_group_data: list = []  # list of dicts with filter info
        self._sort_col: Optional[str] = None
        self._sort_desc: bool = False
        self._header_labels: Dict[str, ttk.Label] = {}

        # Index tools by key for quick lookup
        for tool in tools:
            key = f"{tool.category}_{tool.name}"
            self.tools_by_key[key] = tool

        # Detect orphaned shortcuts (fast operation)
        with startup_timing.phase("orphan sweep"):
            self.orphan_desktops = sweep.find_orphan_desktop_files()
            self.orphan_aliases = sweep.find_orphan_aliases()

        self._col_widths = self._column_widths()
        self._wrap_held = False   # see _position_window
        with startup_timing.phase("rows and widgets"):
            self._setup_ui()
        with startup_timing.phase("size and layout"):
            self._position_window()
        self.root.deiconify()  # Show now that it's properly sized
        if startup_timing.ACTIVE:
            # A --startup-time run ends at the first frame. The three steps
            # below would come due inside that frame's update() and could
            # rewrite shortcuts or reach the network.
            return

        # Show orphan warning after window is visible
        if self.orphan_desktops or self.orphan_aliases:
            self.root.after(100, self._show_orphan_warning)

        # Apply pending local updates on this launch, visibly logged (see
        # _maybe_auto_update_on_startup). Runs after the orphan warning so the
        # two don't fight over the log/dialog at the same tick.
        self.root.after(200, self._maybe_auto_update_on_startup)

        # Newer installer, tool repos or kit: asks git and pip off the main
        # thread, over the network at most once a day (see upgrade.check).
        self.root.after(300, self._start_upgrade_check)

    # Standard freedesktop icon sizes. wm iconphoto silently fails to set
    # _NET_WM_ICON at all when handed only a source-resolution (e.g. 512x512)
    # image on some Tk/X11 combinations, so multiple smaller sizes are passed
    # and the window manager picks the one it wants.
    _ICON_SIZES = (16, 24, 32, 48, 64, 128)

    def _set_window_icon(self) -> None:
        """Apply SELF_DESKTOP_ICON to the live window (taskbar/titlebar).

        SELF_DESKTOP_ICON is otherwise only written into the .desktop file's
        Icon= line, so a run straight from a terminal showed the generic Tk
        icon instead. Only an absolute image path can be used here (a
        freedesktop icon *name* has no file to load without a theme lookup).
        """
        icon_path = state.SELF_DESKTOP_ICON
        if not icon_path or not os.path.isabs(icon_path) or not os.path.isfile(icon_path):
            return
        try:
            if _HAVE_PIL:
                source = Image.open(icon_path).convert("RGBA")
                images = [ImageTk.PhotoImage(source.resize((size, size), Image.LANCZOS))
                          for size in self._ICON_SIZES]
            else:
                images = [tk.PhotoImage(file=icon_path)]
            self.root.iconphoto(True, *images)
            self._icon_photos = images  # keep references; Tk drops the icon otherwise
        except Exception:
            pass  # cosmetic only; never block startup over a bad/unsupported icon

    def _column_widths(self) -> Dict[str, int]:
        """RIGHT_COLS widths, scaled with the display and fitted to their texts.

        The pixel widths in RIGHT_COLS were chosen at Tk's 96 dpi scaling.
        They grow with the scaling and never drop below what the column's
        longest text needs in the default font.
        """
        from tkinter import font as tkfont  # noqa: PLC0415 — tkinter is optional at import
        font = tkfont.nametofont("TkDefaultFont")
        scale = max(1.0, float(self.root.tk.call("tk", "scaling")) / (96 / 72))
        widths = {}
        for key, base in RIGHT_COLS:
            text = max((font.measure(t) for t in _COLUMN_TEXTS.get(key, ())), default=0)
            widths[key] = max(round(base * scale), text + 16)
        return widths

    def _get_primary_monitor_geometry(self) -> tuple[int, int, int, int]:
        """Get primary monitor geometry (x, y, width, height). Falls back to tkinter defaults."""
        try:
            import subprocess
            result = subprocess.run(
                ["xrandr", "--query"],
                capture_output=True, text=True, timeout=2
            )
            for line in result.stdout.splitlines():
                if " primary " in line:
                    # Parse: "DP-0 connected primary 2560x1440+0+0 ..."
                    parts = line.split()
                    for part in parts:
                        if "x" in part and "+" in part:
                            # Format: WIDTHxHEIGHT+X+Y
                            geom = part.split("+")
                            dims = geom[0].split("x")
                            return int(geom[1]), int(geom[2]), int(dims[0]), int(dims[1])
        except Exception:
            pass
        # Fallback: assume single monitor at origin
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def _position_window(self):
        """Size the window to what every row asks for, within the monitor.

        The width is the widest of the title row, the footer and the tool
        table. The height is the fixed rows plus the table, measured after the
        width is set, because tool descriptions wrap to the width and a wider
        table is shorter. Both stay within 90% of the monitor, which leaves
        room for panels and the title bar; beyond that the table scrolls. The
        minimum size keeps the footer's buttons from being cut off.

        The descriptions' <Configure> handlers are held through both layout
        passes. Left live, each re-wraps its label to the width of the layout
        in progress, which changes that width and fires them again: the first
        pass took 14 s for 50 rows that way. Once the window is shown they set
        the exact wrap.

        The table's canvas item is hidden for both passes. Its frame still
        reports the size it asks for, but Tk does not lay it out or draw it
        while the window is hidden, and it first appears at the canvas width.
        Mapped during the passes, it could keep a wider width and cut off the
        right-hand columns.
        """
        self._wrap_held = True
        self.canvas.itemconfigure(self.canvas_window, state="hidden")
        self.root.update_idletasks()
        mon_x, mon_y, mon_width, mon_height = self._get_primary_monitor_geometry()
        avail_w, avail_h = int(mon_width * 0.9), int(mon_height * 0.9)

        # The root's request covers the title, search and footer rows; the table
        # sits in a canvas and is not part of it. The table's own request is no
        # use either: until the window is drawn every description asks for one
        # long line. So the table counts with its fixed columns plus room for
        # the tool names. A name line (name, tag pills, domain) cannot wrap:
        # the window grows until the longest one fits, by at most 500 px of
        # text width, and beyond that the name is cut.
        scale = max(1.0, float(self.root.tk.call("tk", "scaling")) / (96 / 72))
        scrollbar_w = self.scrollbar.winfo_reqwidth()
        fixed_cols = sum(self._col_widths.values()) + len(RIGHT_COLS)
        table_w = 40 + scrollbar_w + sum(TABLE_PADX) + 2 + fixed_cols   # 2: row border
        overhead = table_w + 70   # padding, checkbox
        names_w = max((table_w + row.winfo_reqwidth() - info.winfo_reqwidth()
                       + line.winfo_reqwidth() for row, info, line in self._name_rows),
                      default=0)
        rows_w = self.root.winfo_reqwidth()
        window_width = min(max(rows_w, overhead + round(300 * scale),
                               min(names_w, overhead + round(500 * scale))), avail_w)

        # Wrap the descriptions for that width before measuring the height.
        for label in self._desc_labels:
            label.configure(wraplength=max(100, window_width - overhead))
        self.root.update_idletasks()

        fixed_h = self.root.winfo_reqheight() - self.outer_frame.winfo_reqheight()
        content_h = fixed_h + self.scrollable_frame.winfo_reqheight()
        window_height = min(content_h, avail_h)
        self.canvas.itemconfigure(self.canvas_window, state="normal")
        if content_h > avail_h:
            self.scrollbar.grid(row=0, column=1, sticky="ns")
        else:
            self.scrollbar.grid_forget()

        x = mon_x + (mon_width - window_width) // 2
        y = mon_y + (mon_height - window_height) // 2
        self.root.geometry(f"{window_width}x{window_height}+{x}+{y}")
        self.root.minsize(min(rows_w, avail_w), min(fixed_h + 150, window_height))
        self.root.resizable(True, True)
        self._wrap_held = False

        # Always enable mouse wheel scrolling
        self._bind_mousewheel()

        # Bind to canvas configure to dynamically show/hide scrollbar on resize
        self.canvas.bind("<Configure>", self._on_canvas_configure)

    def _bind_mousewheel(self):
        """Bind mouse wheel events for scrolling."""
        def _on_mousewheel(event):
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        def _on_mousewheel_linux(event):
            if event.num == 4:
                self.canvas.yview_scroll(-1, "units")
            elif event.num == 5:
                self.canvas.yview_scroll(1, "units")

        # Linux uses Button-4 and Button-5 for scroll
        self.canvas.bind_all("<Button-4>", _on_mousewheel_linux)
        self.canvas.bind_all("<Button-5>", _on_mousewheel_linux)
        # Windows/Mac use MouseWheel
        self.canvas.bind_all("<MouseWheel>", _on_mousewheel)

    def _fit_canvas_width(self):
        """Stretch the scrollable content to the canvas' current width.

        The canvas window item keeps the width it is given, so without this the
        table falls back to its requested width — the minimum every column
        needs — and leaves the right of the window empty.
        """
        width = self.canvas.winfo_width()
        if width > 1:
            self.canvas.itemconfig(self.canvas_window, width=width)

    def _on_canvas_configure(self, event):
        """Handle canvas resize: adjust content width and show/hide scrollbar."""
        # Make content fill canvas width
        self.canvas.itemconfig(self.canvas_window, width=event.width)

        # Show scrollbar only when content exceeds visible height
        bbox = self.canvas.bbox("all")
        if bbox:
            content_height = bbox[3] - bbox[1]
            canvas_height = event.height
            if content_height > canvas_height:
                self.scrollbar.grid(row=0, column=1, sticky="ns")
            else:
                self.scrollbar.grid_forget()

    def _create_checkbox_images(self, theme: dict):
        """Create custom checkbox images with thicker checkmark.

        Runs on every theme/accent application. ttk elements can't be
        redefined in place, so each pass registers a fresh, uniquely-named
        image element and repoints the TCheckbutton layout at it — this is
        what makes the checkmark follow theme switches and 🎨 accent picks.
        """
        # Skip if the palette that drives the images hasn't changed.
        sig = (theme.get("panel", theme["bg"]), theme["fg"], theme["accent"])
        if getattr(self, "_checkbox_images_sig", None) == sig:
            return
        self._checkbox_images_sig = sig

        size = 14
        # Store references to prevent garbage collection. Older generations
        # stay referenced too — their elements remain registered in ttk.
        if not hasattr(self, '_checkbox_image_refs'):
            self._checkbox_image_refs = []
        self._checkbox_images = {}

        # Colors from theme. Box interior uses the card "panel" surface so
        # the indicator blends into the card rows it sits on.
        bg = theme.get("panel", theme["bg"])
        fg = theme["fg"]
        accent = theme["accent"]

        # Create unchecked box
        unchecked = tk.PhotoImage(width=size, height=size)
        unchecked.put(fg, to=(0, 0, size, 1))  # top
        unchecked.put(fg, to=(0, size-1, size, size))  # bottom
        unchecked.put(fg, to=(0, 0, 1, size))  # left
        unchecked.put(fg, to=(size-1, 0, size, size))  # right
        unchecked.put(bg, to=(1, 1, size-1, size-1))  # fill
        self._checkbox_images['unchecked'] = unchecked

        # Create checked box with thick checkmark
        checked = tk.PhotoImage(width=size, height=size)
        checked.put(accent, to=(0, 0, size, 1))  # top
        checked.put(accent, to=(0, size-1, size, size))  # bottom
        checked.put(accent, to=(0, 0, 1, size))  # left
        checked.put(accent, to=(size-1, 0, size, size))  # right
        checked.put(bg, to=(1, 1, size-1, size-1))  # fill

        # Draw thick checkmark (multiple pixels wide)
        for offset in range(-1, 2):  # -1, 0, 1 for 3px thickness
            # Short leg of check: from (3,7) to (5,9)
            for i in range(3):
                x, y = 3 + i, 7 + i
                if 1 <= x + offset < size - 1 and 1 <= y < size - 1:
                    checked.put(accent, to=(x + offset, y, x + offset + 1, y + 1))
            # Long leg of check: from (5,9) to (11,3)
            for i in range(7):
                x, y = 5 + i, 9 - i
                if 1 <= x + offset < size - 1 and 1 <= y < size - 1:
                    checked.put(accent, to=(x + offset, y, x + offset + 1, y + 1))
        self._checkbox_images['checked'] = checked
        self._checkbox_image_refs += [unchecked, checked]

        # Register a fresh element (old ones can't be redefined) and repoint
        # the shared TCheckbutton layout at it. Derived styles like
        # Card.TCheckbutton fall back to this layout automatically.
        seq = getattr(self, '_checkbox_element_seq', 0) + 1
        self._checkbox_element_seq = seq
        element = f"custom.indicator{seq}"
        self.style.element_create(element, "image", unchecked,
                                  ("selected", checked), sticky="w")
        self.style.layout("TCheckbutton", [
            ("Checkbutton.padding", {"sticky": "nswe", "children": [
                (element, {"side": "left", "sticky": ""}),
                ("Checkbutton.label", {"side": "left", "sticky": "nswe"})
            ]})
        ])

    @staticmethod
    def _mix_hex(a: str, b: str, frac: float) -> str:
        """Blend hex color *a* toward *b* by *frac* (0..1) and return hex."""
        def to_rgb(h):
            h = h.lstrip("#")
            return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
        ar, ag, ab = to_rgb(a)
        br, bg, bb = to_rgb(b)
        r = round(ar + (br - ar) * frac)
        g = round(ag + (bg - ag) * frac)
        bl = round(ab + (bb - ab) * frac)
        return f"#{r:02x}{g:02x}{bl:02x}"

    @staticmethod
    def _derive_theme(stock: dict, base_hex: str) -> dict:
        """Re-derive a whole theme from a base color.

        Every color slot keeps its lightness (contrast structure) and
        roughly its saturation from the stock theme, but is re-hued to the
        base color's hue — so one pick re-tints the entire UI, scaled by
        the base's saturation (a gray base gives a monochrome theme).
        Semantic colors (success/error) are kept; the CLI/Icon tag badges
        get fixed hue offsets so the three tags stay distinguishable.
        """
        import colorsys

        def hex_to_rgb(h):
            h = h.lstrip("#")
            return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))

        base_h, _base_l, base_s = colorsys.rgb_to_hls(*hex_to_rgb(base_hex))
        sat_scale = 0.25 + 0.75 * base_s  # gray base → desaturated theme

        def rehue(hex_color, hue_offset=0.0, min_s=0.0):
            h, l, s = colorsys.rgb_to_hls(*hex_to_rgb(hex_color))
            s = min(1.0, max(s, min_s) * sat_scale)
            r, g, b = colorsys.hls_to_rgb((base_h + hue_offset) % 1.0, l, s)
            return f"#{round(r * 255):02x}{round(g * 255):02x}{round(b * 255):02x}"

        derived = dict(stock)
        # Surfaces: subtle tint of the base hue at the stock lightness.
        for slot in ("bg", "canvas_bg", "panel", "panel2", "border", "log_bg"):
            derived[slot] = rehue(stock[slot], min_s=0.18)
        # Text: faint tint so it harmonises without losing readability.
        for slot in ("fg", "muted", "log_fg"):
            derived[slot] = rehue(stock[slot], min_s=0.10)
        # Highlights: full re-hue; accent is the picked color itself.
        for slot in ("title", "category", "tag_gui"):
            derived[slot] = rehue(stock[slot], min_s=0.45)
        derived["accent"] = base_hex
        derived["tag_cli"] = rehue(stock["tag_cli"], hue_offset=1 / 3, min_s=0.45)
        derived["tag_icon"] = rehue(stock["tag_icon"], hue_offset=-1 / 3, min_s=0.45)
        # success / error / emoji / name stay stock (semantic).
        return derived

    def _select_theme(self, theme_name: str):
        """Explicit theme-button click: reset any accent override, then apply."""
        cfg = settings.load_config()
        overrides = cfg.get("accent_overrides", {})
        had_override = overrides.pop(theme_name, None) is not None
        if had_override:
            cfg["accent_overrides"] = overrides
            settings.save_config(cfg)
        self._apply_theme(theme_name)
        # Same theme re-clicked to shed its override: _apply_theme won't
        # rebuild (no name change), so rebuild here to drop the old accent.
        if had_override and theme_name == self.current_theme:
            self._rebuild_ui()

    def _pick_accent(self):
        """🎨 button: pick a base color the whole theme is re-derived from."""
        from tkinter import colorchooser
        rgb = colorchooser.askcolor(color=self.theme["accent"], parent=self.root,
                                    title="Theme base color")[1]
        if not rgb:
            return
        cfg = settings.load_config()
        cfg.setdefault("accent_overrides", {})[self.current_theme] = rgb
        settings.save_config(cfg)
        # _rebuild_ui → _setup_ui → _apply_theme re-derives the palette
        # from the stored base color.
        self._rebuild_ui()

    def _apply_theme(self, theme_name: str):
        """Apply a color theme to the UI. On theme change, rebuilds entire UI."""
        if theme_name not in self.THEMES:
            return

        old_theme = getattr(self, 'current_theme', None)
        self.current_theme = theme_name
        cfg = settings.load_config()
        cfg["theme"] = theme_name
        settings.save_config(cfg)
        # Effective theme dict: stock palette, or — when the 🎨 picker set a
        # base color for this theme (persisted in config) — a full palette
        # re-derived from that base color.
        t = dict(self.THEMES[theme_name])
        override = cfg.get("accent_overrides", {}).get(theme_name)
        if override:
            t = self._derive_theme(t, override)
        self.theme = t

        # Configure ttk styles with theme colors
        self.style.configure(".", background=t["bg"], foreground=t["fg"])
        self.style.configure("TFrame", background=t["bg"])
        self.style.configure("TLabel", background=t["bg"], foreground=t["fg"])
        self.style.configure("TCheckbutton", background=t["bg"], foreground=t["fg"])
        self.style.configure("TButton", background=t["bg"])
        self.style.configure("Header.TLabel", font=("", 12, "bold"), foreground=t["fg"])
        self.style.configure("HeaderSortActive.TLabel", font=("", 12, "bold"), foreground=t["accent"], background=t["bg"])
        self.style.configure("Title.TLabel", font=("", 18, "bold"), foreground=t["title"])
        self.style.configure("ToolName.TLabel", font=("", 10, "bold"), background=t["bg"], foreground=t["fg"])
        self.style.configure("Category.TLabel", font=("", 11, "bold"), foreground=t["category"], background=t["bg"])
        self.style.configure("Accent.TButton", font=("", 10, "bold"))
        self.style.configure("Muted.TLabel", foreground=t["muted"], background=t["bg"])
        self.style.configure("SortActive.TLabel", foreground=t["accent"], background=t["bg"])
        self.style.configure("Success.TLabel", foreground=t["success"], background=t["bg"])
        # Tag badge styles
        self.style.configure("TagGUI.TLabel", font=("", 8, "bold"), foreground=t["tag_gui"], background=t["bg"])
        self.style.configure("TagCLI.TLabel", font=("", 8, "bold"), foreground=t["tag_cli"], background=t["bg"])
        self.style.configure("TagIcon.TLabel", font=("", 8, "bold"), foreground=t["tag_icon"], background=t["bg"])
        self.style.configure("Theme.TButton", padding=2)
        # Card styles — tool rows render on a "panel" surface one step
        # lighter than the window bg, with a thin "border" outline.
        self.style.configure("Card.TFrame", background=t["panel"])
        self.style.configure("Card.TLabel", background=t["panel"], foreground=t["fg"])
        self.style.configure("CardToolName.TLabel", font=("", 10, "bold"),
                             background=t["panel"], foreground=t["fg"])
        self.style.configure("CardMuted.TLabel", foreground=t["muted"], background=t["panel"])
        # The ⚙ on an autostart row: accent once conditions are configured, so
        # a glance at the column says which tools are gated.
        self.style.configure("CardAccent.TLabel", foreground=t["accent"], background=t["panel"])
        self.style.configure("Card.TCheckbutton", background=t["panel"], foreground=t["fg"])
        self.style.map("Card.TCheckbutton", background=[("active", t["panel"])])
        # Hover-emphasis card styles — a row lifts onto a slightly accent-tinted
        # surface while hovered. Backgrounds only: the name keeps its normal font
        # and color so nothing resizes or recolors. Swapped in per-row by
        # _bind_row_hover; the panel color is stashed on the theme so tk-frame
        # backgrounds can match.
        panel_hover = self._mix_hex(t["panel"], t["accent"], 0.14)
        t["panel_hover"] = panel_hover
        self.style.configure("CardHover.TFrame", background=panel_hover)
        self.style.configure("CardHover.TLabel", background=panel_hover, foreground=t["fg"])
        self.style.configure("CardHoverToolName.TLabel", font=("", 10, "bold"),
                             background=panel_hover, foreground=t["fg"])
        self.style.configure("CardHoverMuted.TLabel", foreground=t["muted"], background=panel_hover)
        self.style.configure("CardHover.TCheckbutton", background=panel_hover, foreground=t["fg"])
        self.style.map("CardHover.TCheckbutton", background=[("active", panel_hover)])
        # LabelFrame styling for dialogs
        self.style.configure("TLabelframe", background=t["bg"], foreground=t["fg"])
        self.style.configure("TLabelframe.Label", background=t["bg"], foreground=t["accent"])
        # Scrollbar styling - make it visible and theme-aware
        scrollbar_trough = t["bg"]
        scrollbar_thumb = t["muted"]
        scrollbar_thumb_active = t["accent"]
        self.style.configure("TScrollbar",
                             background=scrollbar_thumb,
                             troughcolor=scrollbar_trough,
                             bordercolor=scrollbar_trough,
                             arrowcolor=t["fg"],
                             width=14)
        self.style.map("TScrollbar",
                       background=[("active", scrollbar_thumb_active),
                                   ("pressed", scrollbar_thumb_active)])
        # Custom checkbox images with thicker checkmark
        self._create_checkbox_images(t)

        self.root.configure(bg=t["bg"])

        # If theme changed (not initial setup), rebuild the entire UI
        if old_theme is not None and old_theme != theme_name:
            self._rebuild_ui()

    def _rebuild_ui(self):
        """Destroy and recreate the entire UI for clean theme switch."""
        # Tear down any open update tooltip / pending timer before its anchor dies.
        self._hide_update_tip()
        # Save current window geometry
        geometry = self.root.geometry()

        # Clear all tracking lists
        self.check_vars.clear()
        self.autostart_vars.clear()
        self.autostart_gears.clear()
        self.skill_vars.clear()
        self.mcp_vars.clear()
        self.hook_vars.clear()
        self.skill_was.clear()
        self.mcp_was.clear()
        self.hook_was.clear()
        self._harnesses = None
        self._hook_harnesses = None
        icons.clear_cache()
        self.status_labels.clear()
        self.icon_labels.clear()
        self.tk_frames.clear()
        self.tk_widgets.clear()
        self.category_widgets.clear()
        self._category_order.clear()
        self.tool_group_data.clear()
        self._header_labels.clear()

        # Destroy all children of root
        for child in self.root.winfo_children():
            child.destroy()

        # Rebuild UI
        self._setup_ui()

        # Restore window geometry
        self.root.geometry(geometry)

        # _setup_ui built a new canvas, and the old one died with the old UI.
        # The mouse wheel is bound to the widget by name, so re-bind it, and
        # give the new window item the canvas width at once: without it the
        # table keeps its requested width, which is the sum of the minimum
        # column widths, and sits at the left with empty space to its right.
        self._bind_mousewheel()
        self.root.update_idletasks()
        self._fit_canvas_width()

    def _setup_ui(self):
        # Configure styles
        self.style = ttk.Style()
        if "clam" in self.style.theme_names():
            self.style.theme_use("clam")
        self._apply_theme(self.current_theme)
        
        # Configure the root window weight
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)

        main_container = ttk.Frame(self.root, padding="20")
        main_container.grid(row=0, column=0, sticky="nsew")
        main_container.columnconfigure(0, weight=1)
        main_container.rowconfigure(3, weight=1)

        # Title
        title_frame = ttk.Frame(main_container)
        title_frame.grid(row=0, column=0, pady=(0, 10), sticky="ew")

        ttk.Label(title_frame, text=state.WINDOW_TITLE, style="Title.TLabel").pack(side="left")
        self.tools_count_label = ttk.Label(title_frame, text=f"({len(self.tools)} tools found)", style="Muted.TLabel")
        self.tools_count_label.pack(side="left", padx=10, pady=(10, 0))

        # Theme buttons (right side)
        theme_frame = ttk.Frame(title_frame)
        theme_frame.pack(side="right")
        t = self.theme
        self.theme_buttons = {}
        for theme_name, theme_data in self.THEMES.items():
            btn = tk.Button(
                theme_frame,
                width=2,
                relief="flat",
                bd=0,
                highlightthickness=0,
                bg=t["bg"],
                activebackground=t["accent"],
                cursor="hand2",
                command=lambda tn=theme_name: self._select_theme(tn)
            )
            self._set_emoji_face(btn, theme_data["emoji"])
            btn.pack(side="left", padx=2)
            self.theme_buttons[theme_name] = btn

        # Base-color picker — re-derives the whole current theme from one
        # picked color, persisted per theme; re-clicking the emoji resets.
        accent_btn = tk.Button(
            theme_frame,
            width=2,
            relief="flat",
            bd=0,
            highlightthickness=0,
            bg=t["bg"],
            fg=t["accent"],
            activebackground=t["accent"],
            cursor="hand2",
            command=self._pick_accent,
        )
        self._set_emoji_face(accent_btn, "🎨")
        accent_btn.pack(side="left", padx=(8, 2))
        self._attach_tooltip(accent_btn,
                             "Re-tint this theme from a base color "
                             "(re-click the theme emoji to reset)")

        # Upgrade strip — only gridded while upgrade.check() has found something.
        self.upgrade_bar = tk.Frame(main_container, bg=t["panel"], highlightthickness=1,
                                    highlightbackground=t["accent"])
        self._render_upgrade_bar()

        # Search bar
        search_frame = ttk.Frame(main_container)
        search_frame.grid(row=2, column=0, pady=(0, 10), sticky="ew")

        self.search_entry = tk.Entry(
            search_frame, textvariable=self.search_var,
            font=("", 11), bg=t["panel"], fg=t["fg"],
            insertbackground=t["fg"], relief="flat",
            highlightthickness=1, highlightcolor=t["accent"],
            highlightbackground=t["muted"],
        )
        self.search_entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.tk_widgets.append(self.search_entry)

        # Placeholder text
        self._search_placeholder = "Search tools..."
        self._search_has_focus = False
        # search_var persists across theme rebuilds — reset to a single
        # placeholder only when no real query is stored, never append.
        current_query = self.search_var.get()
        if not current_query or current_query.startswith(self._search_placeholder):
            self.search_entry.delete(0, tk.END)
            self.search_entry.insert(0, self._search_placeholder)
            self.search_entry.config(fg=t["muted"])
        else:
            self.search_entry.config(fg=t["fg"])

        def _on_search_focus_in(event):
            self._search_has_focus = True
            if self.search_entry.get() == self._search_placeholder:
                self.search_entry.delete(0, tk.END)
                self.search_entry.config(fg=t["fg"])

        def _on_search_focus_out(event):
            self._search_has_focus = False
            if not self.search_entry.get():
                self.search_entry.insert(0, self._search_placeholder)
                self.search_entry.config(fg=t["muted"])

        self.search_entry.bind("<FocusIn>", _on_search_focus_in)
        self.search_entry.bind("<FocusOut>", _on_search_focus_out)
        # search_var survives rebuilds — register the filter trace only once,
        # or every theme switch stacks another copy.
        if not getattr(self, "_search_trace_added", False):
            self.search_var.trace_add("write", lambda *_: self._apply_search_filter())
            self._search_trace_added = True

        # Clear button
        self.search_clear_btn = tk.Button(
            search_frame, text="✕", font=("", 10),
            relief="flat", bd=0, highlightthickness=0,
            bg=t["panel"], fg=t["muted"],
            activebackground=t["panel"], activeforeground=t["fg"],
            cursor="hand2",
            command=self._clear_search,
        )
        self.search_clear_btn.pack(side="left", padx=(0, 0))
        self.tk_widgets.append(self.search_clear_btn)

        # Scrollable Area
        self.outer_frame = ttk.Frame(main_container, relief="flat")
        self.outer_frame.grid(row=3, column=0, sticky="nsew")
        self.outer_frame.columnconfigure(0, weight=1)
        self.outer_frame.rowconfigure(0, weight=1)

        bg_color = self.root.cget("bg")
        self.canvas = tk.Canvas(self.outer_frame, highlightthickness=0, bg=bg_color)
        self.scrollbar = ttk.Scrollbar(self.outer_frame, orient="vertical", command=self.canvas.yview)
        self.scrollable_frame = ttk.Frame(self.canvas)
        
        self.scrollable_frame.bind(
            "<Configure>",
            lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        )

        self.canvas_window = self.canvas.create_window((0, 0), window=self.scrollable_frame, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        # Make scrollable frame expand to fill canvas width
        self.scrollable_frame.columnconfigure(0, weight=1)

        # Group rows by the GROUP_BY field (`capability` by default, `category`
        # when the wrapper bands by its own label), then by script_path within
        # each band. Both fields are always populated (get_metadata_native falls
        # back to the folder label), so this never keys on "". Sorted so the band
        # headers are stable across runs.
        # NB: must not reuse `t` here — it holds the theme dict for the whole
        # of _setup_ui (footer, log box and search-focus closures read it).
        tools_by_group: Dict[str, List[discovery.ToolEntry]] = {}
        for entry in self.tools:
            tools_by_group.setdefault(discovery._group_label(entry), []).append(entry)

        # Convert to groups within each band
        categories: Dict[str, List[discovery.ToolGroup]] = {}
        for group_label in sorted(tools_by_group):
            categories[group_label] = discovery.group_tools(tools_by_group[group_label])
        self._category_order = list(categories.keys())

        self._desc_labels: List[ttk.Label] = []  # wrapped to the width in _position_window
        self._name_rows: list = []  # (row, info frame, name line), measured in _position_window
        self.expand_vars: Dict[str, tk.BooleanVar] = {}  # Track expanded state
        self.children_frames: Dict[str, ttk.Frame] = {}  # Track child frames for show/hide

        # Column headers — the first row of the tools table (draws the top line).
        # Every header is clickable to sort by that column (3-state cycle:
        # default direction → reversed → grouped by category).
        header_container = ttk.Frame(self.scrollable_frame)
        header_container.grid(row=0, column=0, sticky="ew", pady=(5, 0))
        theme_bg = self.theme["bg"]
        header_row = self._table_row_surface(header_container, theme_bg, top_line=True)

        # Left: Checkbox spacer
        ttk.Label(header_row, text="", width=3).pack(side="left", padx=(10, 10))

        # Right side headers container (pack right so it claims space first)
        right_headers = tk.Frame(header_row, bg=theme_bg, highlightthickness=0)
        right_headers.pack(side="right", fill="y")
        self.tk_frames.append(right_headers)

        # Tool name header (takes remaining space)
        tool_hdr = ttk.Label(header_row, text="Tool", style="Header.TLabel", cursor="hand2")
        tool_hdr.pack(side="left", fill="x", expand=True, pady=4)
        tool_hdr.bind("<Button-1>", lambda _e: self._on_sort_column("tool"))
        self._header_labels["tool"] = tool_hdr

        # Fixed-width column headers on the shared table grid
        header_cells = self._build_right_cells(right_headers, theme_bg)
        for col_key, text in (("uses", "Uses"), ("status", "Status"),
                              ("skill", "Skill"), ("mcp", "MCP"), ("hook", "Hook"),
                              ("icon", "Icon"),
                              ("autostart", "Auto-Start")):
            cell = header_cells[col_key]
            cell.configure(cursor="hand2")
            lbl = ttk.Label(cell, text=text, style="Muted.TLabel",
                            anchor="center", cursor="hand2")
            lbl.pack(expand=True, fill="both")
            cell.bind("<Button-1>", lambda _e, c=col_key: self._on_sort_column(c))
            lbl.bind("<Button-1>", lambda _e, c=col_key: self._on_sort_column(c))
            self._header_labels[col_key] = lbl

        current_row = 1
        for category, cat_groups in categories.items():
            # Category header — a full-width section band inside the table,
            # on the window bg so it reads darker than the panel-bg tool rows.
            cat_container = ttk.Frame(self.scrollable_frame)
            cat_container.grid(row=current_row, column=0, sticky="ew")
            band = self._table_row_surface(cat_container, theme_bg)

            accent_bar = tk.Frame(band, bg=self.theme["accent"], width=3, height=14)
            accent_bar.pack(side="left", padx=(8, 8), pady=7)
            self.tk_frames.append(accent_bar)
            ttk.Label(band, text=category.upper(), style="Category.TLabel").pack(side="left")
            self.category_widgets[category] = cat_container

            current_row += 1

            for group in cat_groups:
                current_row = self._render_tool_group(group, current_row)

        self.canvas.grid(row=0, column=0, sticky="nsew")
        # Bound here rather than only in _position_window, which runs once at
        # startup: a theme switch rebuilds the UI, and the new canvas needs the
        # binding that keeps the table as wide as the window.
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        # Scrollbar initially hidden - will be shown in _position_window if needed

        # Footer / Buttons
        footer = ttk.Frame(main_container, padding=(0, 20, 0, 0))
        footer.grid(row=4, column=0, sticky="ew")

        # Packed first: when the window is narrower than the footer, pack takes
        # the space from the widgets packed last, so Apply stays visible.
        self._apply_btn = ttk.Button(footer, text="Apply Changes", style="Accent.TButton", command=self._apply_changes)
        self._apply_btn.pack(side="right", padx=5)
        self._apply_highlighted = False
        self._op_in_progress = False  # guards against overlapping bulk operations

        ttk.Button(footer, text="Select All", command=self._select_all).pack(side="left", padx=5)
        ttk.Button(footer, text="Select None", command=self._select_none).pack(side="left", padx=5)

        ttk.Separator(footer, orient="vertical").pack(side="left", fill="y", padx=15)

        # Stale-shortcut indicator (the "Update all" replacement): a count badge —
        # an "N updates pending" pill that falls back to a muted "Up to date", with a
        # hover tooltip detailing which tools drifted and when. Local-only (orphan
        # cleanup + .desktop/alias refresh, no pip).
        self._build_update_btn(footer)

        # "Reinstall deps" is the deliberate, network-touching pip action — kept in
        # its own group (own separator) so it reads as distinct from the local badge.
        ttk.Separator(footer, orient="vertical").pack(side="left", fill="y", padx=15)
        self._reinstall_btn = ttk.Button(footer, text="Reinstall deps", command=self._reinstall_deps)
        self._reinstall_btn.pack(side="left", padx=5)
        self._attach_tooltip(
            self._reinstall_btn,
            "Reinstall dependencies (network)\n\n"
            "Runs 'pip install' from PyPI for every installed tool, then refreshes "
            "all shortcuts. Use this after pulling new code or when a tool fails to "
            "launch with a missing-module error.\n\n"
            "Unlike the update badge (local shortcut refresh, no network), this "
            "reaches the internet and confirms before running.")

        # Collapsible Log Area
        self.log_expanded = tk.BooleanVar(value=False)

        log_container = ttk.Frame(main_container)
        log_container.grid(row=5, column=0, sticky="nsew", pady=(15, 0))
        log_container.columnconfigure(0, weight=1)

        # Header row (clickable to expand/collapse)
        log_header = ttk.Frame(log_container)
        log_header.grid(row=0, column=0, sticky="ew")
        log_header.columnconfigure(1, weight=1)

        self.log_toggle_icon = ttk.Label(log_header, text="▶", font=("", 10), cursor="hand2")
        self.log_toggle_icon.grid(row=0, column=0, padx=(0, 5))

        self.log_toggle_label = ttk.Label(log_header, text="Operation Log", font=("", 10, "bold"),
                                          foreground="#7f8c8d", cursor="hand2")
        self.log_toggle_label.grid(row=0, column=1, sticky="w")

        self.log_copy_btn = ttk.Button(log_header, text="📋 Copy", command=self._copy_log)
        self.log_clear_btn = ttk.Button(log_header, text="Clear", command=self._clear_log)

        # Bind click events to toggle
        for widget in (self.log_toggle_icon, self.log_toggle_label):
            widget.bind("<Button-1>", lambda e: self._toggle_log())

        # Log content frame (hidden by default)
        self.log_content_frame = ttk.Frame(log_container)
        self.log_content_frame.columnconfigure(0, weight=1)
        self.log_content_frame.rowconfigure(0, weight=1)

        self.log_text = tk.Text(self.log_content_frame, height=8, wrap="word", font=("monospace", 9),
                                bg=t["log_bg"], fg=t["log_fg"], insertbackground=t["fg"],
                                relief="flat", highlightthickness=1,
                                highlightbackground=t["border"], highlightcolor=t["border"])
        log_scrollbar = ttk.Scrollbar(self.log_content_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scrollbar.set)

        self.log_text.grid(row=0, column=0, sticky="nsew", pady=(5, 0))
        log_scrollbar.grid(row=0, column=1, sticky="ns", pady=(5, 0))

        # Enable Ctrl+A to select all
        def select_all_log(event):
            self.log_text.tag_add(tk.SEL, "1.0", tk.END)
            self.log_text.mark_set(tk.INSERT, "1.0")
            self.log_text.see(tk.INSERT)
            return "break"
        self.log_text.bind("<Control-a>", select_all_log)

        # Configure log text tags for colored output (theme-derived)
        self.log_text.tag_configure("info", foreground=t["log_fg"])
        self.log_text.tag_configure("success", foreground=t["success"])
        self.log_text.tag_configure("error", foreground=t["error"])
        self.log_text.tag_configure("warning", foreground=t["category"])
        self.log_text.tag_configure("header", foreground=t["muted"], font=("monospace", 9, "bold"))

        # Replay log history so theme rebuilds don't wipe the log.
        for msg, tag in getattr(self, "_log_history", []):
            self.log_text.insert("end", msg + "\n", tag)
        self.log_text.see("end")

        indicator_frame = ttk.Frame(main_container)
        indicator_frame.grid(row=6, column=0, sticky="ew", pady=(10, 0))

        self.status_bar = ttk.Label(indicator_frame, text="Ready", foreground=t["muted"], font=("", 9, "italic"))
        self.status_bar.pack(side="left")

        # Dynamic command hint (right side) - shown when tools suggest commands
        self.hint_frame = ttk.Frame(indicator_frame)
        # Initially hidden - will be shown when a command hint is set
        self.hint_command = None  # The command to copy

        self.hint_label = ttk.Label(
            self.hint_frame,
            text="",
            font=("monospace", 9),
            foreground="#7f8c8d"
        )
        self.hint_label.pack(side="left", padx=(0, 5))

        self.hint_copy_btn = ttk.Button(
            self.hint_frame,
            text="📋",
            width=3,
            command=self._copy_hint_command
        )
        self.hint_copy_btn.pack(side="left")

        self._update_status_labels()
        if self._sort_col is not None:
            self._update_sort_headers()
            self._layout_table()

    def _set_emoji_face(self, button: tk.Button, emoji_char: str, size: int = 20) -> None:
        """Put an emoji on a button as a color image, falling back to its text.

        Tk draws a character with one foreground color, so an emoji set as text
        comes out as the monochrome glyph. Rendering it through PIL keeps the
        color, which is the whole point of the theme and accent buttons.
        """
        photo = None
        try:
            cache_file = os.path.join(
                icons._get_emoji_cache_dir(), f"btn_{ord(emoji_char[0]):x}_{size}.png"
            )
            if not os.path.exists(cache_file):
                icons.render_emoji_icon(emoji_char, cache_file, size=size)
            if os.path.exists(cache_file):
                photo = ImageTk.PhotoImage(file=cache_file)
        except Exception:
            photo = None

        if photo is not None:
            # The cache keeps the only reference; without it Tk shows a blank
            # button as soon as the image is collected.
            self.icon_cache[f"emoji_{emoji_char}_{size}"] = photo
            button.config(image=photo, text="", width=size + 8, height=size + 4)
        else:
            button.config(text=emoji_char, font=("", 14), width=2)

    def _get_tool_icon(self, icon_name_or_path: str) -> Optional[ImageTk.PhotoImage]:
        """Get or load a tool icon, using cache to prevent garbage collection."""
        if icon_name_or_path in self.icon_cache:
            return self.icon_cache[icon_name_or_path]

        with startup_timing.total("icon lookup and load"):
            photo = icons.load_icon_image(icon_name_or_path, size=24)
        self.icon_cache[icon_name_or_path] = photo
        return photo

    def _get_effective_icon(self, tool: discovery.ToolEntry) -> tuple[str, Optional[ImageTk.PhotoImage]]:
        """Get the effective icon for a tool, checking custom icons first.

        Returns:
            Tuple of (icon_name_or_path, PhotoImage or None)
        """
        key = f"{tool.category}_{tool.name}"
        custom_path = settings.get_custom_icon_path(key)
        if custom_path:
            return custom_path, self._get_tool_icon(custom_path)
        return tool.icon, self._get_tool_icon(tool.icon)


    def _show_autostart_conditions_dialog(self, tool_key: str):
        """Edit when a tool may autostart — the ⚙ beside its Auto-Start box.

        Shows only the conditions the tool advertises. Values are stored per
        host in the installer's autostart.json, never in the tool's repo.
        """
        tool = self.tools_by_key.get(tool_key)
        if not tool or not tool.autostart_conditions:
            return

        t = self.theme
        bg, fg, accent, muted = t["bg"], t["fg"], t["accent"], t["muted"]
        input_bg = t.get("canvas_bg", bg)

        saved = autostart.get_autostart_conditions(tool)

        dialog = tk.Toplevel(self.root)
        dialog.title(f"Auto-Start conditions — {tool.name}")
        dialog.configure(background=bg)
        dialog.transient(self.root)
        dialog.resizable(False, False)

        body = tk.Frame(dialog, bg=bg, padx=18, pady=16)
        body.pack(fill=tk.BOTH, expand=True)

        tk.Label(body, text=tool.name, bg=bg, fg=fg,
                 font=("", 12, "bold")).pack(anchor="w")
        tk.Label(body, text="Start at login only when all ticked conditions hold.",
                 bg=bg, fg=muted, font=("", 9)).pack(anchor="w", pady=(0, 12))

        # --- time_window -------------------------------------------------
        window_enabled = tk.BooleanVar(value="time_window" in saved)
        from_var = tk.StringVar(value=saved.get("time_window", {}).get("from", "06:00"))
        to_var = tk.StringVar(value=saved.get("time_window", {}).get("to", "12:00"))

        if "time_window" in tool.autostart_conditions:
            box = tk.Frame(body, bg=bg)
            box.pack(fill="x", anchor="w", pady=(0, 10))
            tk.Checkbutton(box, text="Only within a time window", variable=window_enabled,
                           bg=bg, fg=fg, selectcolor=input_bg, activebackground=bg,
                           activeforeground=fg, highlightthickness=0,
                           font=("", 10)).pack(anchor="w")
            row = tk.Frame(box, bg=bg)
            row.pack(anchor="w", padx=(24, 0), pady=(2, 0))
            tk.Label(row, text="from", bg=bg, fg=muted).pack(side="left")
            tk.Entry(row, textvariable=from_var, width=7, bg=input_bg, fg=fg,
                     insertbackground=fg, justify="center").pack(side="left", padx=4)
            tk.Label(row, text="to", bg=bg, fg=muted).pack(side="left")
            tk.Entry(row, textvariable=to_var, width=7, bg=input_bg, fg=fg,
                     insertbackground=fg, justify="center").pack(side="left", padx=4)
            tk.Label(row, text="(24h, e.g. 06:00)", bg=bg, fg=muted,
                     font=("", 8)).pack(side="left", padx=(6, 0))

        # --- network -----------------------------------------------------
        net_enabled = tk.BooleanVar(value="network" in saved)
        ssid_var = tk.StringVar(
            value=", ".join(saved.get("network", {}).get("ssids", [])))
        grace_var = tk.StringVar(
            value=str(saved.get("network", {}).get("grace_seconds", 120)))

        if "network" in tool.autostart_conditions:
            box = tk.Frame(body, bg=bg)
            box.pack(fill="x", anchor="w", pady=(0, 10))
            tk.Checkbutton(box, text="Only on these Wi-Fi networks", variable=net_enabled,
                           bg=bg, fg=fg, selectcolor=input_bg, activebackground=bg,
                           activeforeground=fg, highlightthickness=0,
                           font=("", 10)).pack(anchor="w")
            row = tk.Frame(box, bg=bg)
            row.pack(anchor="w", fill="x", padx=(24, 0), pady=(2, 0))
            tk.Entry(row, textvariable=ssid_var, width=34, bg=input_bg, fg=fg,
                     insertbackground=fg).pack(side="left")
            tk.Label(row, text="SSIDs, comma-separated", bg=bg, fg=muted,
                     font=("", 8)).pack(side="left", padx=(6, 0))

            row2 = tk.Frame(box, bg=bg)
            row2.pack(anchor="w", padx=(24, 0), pady=(4, 0))
            tk.Label(row2, text="wait up to", bg=bg, fg=muted).pack(side="left")
            tk.Entry(row2, textvariable=grace_var, width=5, bg=input_bg, fg=fg,
                     insertbackground=fg, justify="center").pack(side="left", padx=4)
            tk.Label(row2, text="s after login for the network to connect",
                     bg=bg, fg=muted).pack(side="left")

            current = current_ssids()
            if current:
                hint = tk.Label(box, text=f"connected now: {', '.join(current)}",
                                bg=bg, fg=accent, font=("", 8), cursor="hand2")
                hint.pack(anchor="w", padx=(24, 0), pady=(3, 0))
                hint.bind("<Button-1>",
                          lambda _e: ssid_var.set(", ".join(current)))

        status = tk.Label(body, text="", bg=bg, fg=muted, font=("", 9))
        status.pack(anchor="w", pady=(4, 0))

        def collect() -> Optional[dict]:
            """Build the conditions dict, or None when the input is invalid."""
            out = {}
            if "time_window" in tool.autostart_conditions and window_enabled.get():
                start, end = from_var.get().strip(), to_var.get().strip()
                if _parse_hhmm(start) is None or _parse_hhmm(end) is None:
                    status.config(text="Times must look like 06:00.", fg="#e06c75")
                    return None
                out["time_window"] = {"from": start, "to": end}
            if "network" in tool.autostart_conditions and net_enabled.get():
                ssids = [s.strip() for s in ssid_var.get().split(",") if s.strip()]
                if not ssids:
                    status.config(text="Name at least one SSID.", fg="#e06c75")
                    return None
                try:
                    grace = max(0, int(float(grace_var.get().strip() or 0)))
                except ValueError:
                    status.config(text="The wait must be a number of seconds.",
                                  fg="#e06c75")
                    return None
                out["network"] = {"ssids": ssids, "grace_seconds": grace}
            return out

        def on_save():
            conditions = collect()
            if conditions is None:
                return
            autostart.set_autostart_conditions(tool, conditions)
            self._refresh_autostart_gear(tool_key)
            dialog.destroy()

        buttons = tk.Frame(body, bg=bg)
        buttons.pack(fill="x", pady=(14, 0))
        tk.Button(buttons, text="Save", command=on_save, bg=accent, fg=bg,
                  relief="flat", padx=16, pady=4,
                  activebackground=accent).pack(side="right")
        tk.Button(buttons, text="Cancel", command=dialog.destroy, bg=input_bg,
                  fg=fg, relief="flat", padx=12, pady=4,
                  activebackground=input_bg).pack(side="right", padx=(0, 8))

        dialog.update_idletasks()
        # Centre on the main window rather than the screen, so it lands where
        # the user is looking on a multi-monitor desktop.
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dialog.winfo_width()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dialog.winfo_height()) // 3
        dialog.geometry(f"+{max(0, x)}+{max(0, y)}")
        dialog.grab_set()

    def _refresh_autostart_gear(self, tool_key: str) -> None:
        """Recolor a row's ⚙ so a configured tool reads as configured."""
        gear = self.autostart_gears.get(tool_key)
        tool = self.tools_by_key.get(tool_key)
        if gear is None or tool is None:
            return
        style = "CardAccent.TLabel" if autostart.get_autostart_conditions(tool) else "CardMuted.TLabel"
        try:
            gear.configure(style=style)
        except tk.TclError:
            pass

    def _show_icon_dialog(self, tool_key: str):
        """Show dialog to customize a tool's icon."""
        tool = self.tools_by_key.get(tool_key)
        if not tool:
            return

        t = self.theme
        bg, fg, accent, muted = t["bg"], t["fg"], t["accent"], t["muted"]
        input_bg = t.get("canvas_bg", bg)

        dialog = tk.Toplevel(self.root)
        dialog.title(f"Customize Icon - {tool.name}")
        dialog.geometry("600x800")
        dialog.configure(background=bg)
        dialog.update_idletasks()

        # Create scrollable container
        outer_frame = tk.Frame(dialog, bg=bg)
        outer_frame.pack(fill=tk.BOTH, expand=True)

        canvas = tk.Canvas(outer_frame, bg=bg, highlightthickness=0)
        scrollbar = tk.Scrollbar(outer_frame, orient=tk.VERTICAL, command=canvas.yview)
        content_frame = tk.Frame(canvas, bg=bg)

        content_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas_window = canvas.create_window((0, 0), window=content_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        # Make content fill canvas width
        def on_canvas_configure(event):
            canvas.itemconfig(canvas_window, width=event.width)
        canvas.bind("<Configure>", on_canvas_configure)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # Bind mouse wheel scrolling
        def on_mousewheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        def on_mousewheel_linux(event):
            if event.num == 4:
                canvas.yview_scroll(-1, "units")
            elif event.num == 5:
                canvas.yview_scroll(1, "units")
        canvas.bind_all("<MouseWheel>", on_mousewheel)
        canvas.bind_all("<Button-4>", on_mousewheel_linux)
        canvas.bind_all("<Button-5>", on_mousewheel_linux)

        # Cleanup function for scroll events
        def cleanup_scroll_bindings():
            canvas.unbind_all("<MouseWheel>")
            canvas.unbind_all("<Button-4>")
            canvas.unbind_all("<Button-5>")

        # State for generated images
        generated_images = []  # List of generated image paths
        selected_image = [None]  # Currently selected image path
        dialog._photos = []  # Keep references to prevent GC

        # Find available models
        models_dir = os.path.join(state.ROOT_DIR, "tools_personal", "diffusers_gui", "models")
        available_models = []
        if os.path.exists(models_dir):
            available_models = [f for f in os.listdir(models_dir) if f.endswith('.safetensors')]

        # Grid preview area (for multiple generated images)
        grid_frame = tk.Frame(content_frame, bg=bg)
        grid_frame.pack(fill=tk.BOTH, expand=True, padx=20, pady=(20, 5))

        # Current icon display
        current_frame = tk.Frame(grid_frame, bg=bg)
        current_frame.pack(pady=(0, 10))

        icon_path, _ = self._get_effective_icon(tool)
        preview_photo = icons.load_icon_image(icon_path, size=96)
        if preview_photo:
            dialog._photos.append(preview_photo)

        current_label = tk.Label(current_frame, text="Current Icon:", bg=bg, fg=muted, font=("", 9))
        current_label.pack()
        preview_label = tk.Label(current_frame, image=preview_photo if preview_photo else None,
                                 text="[No Icon]" if not preview_photo else "",
                                 bg=bg, fg=fg, font=("", 16))
        preview_label.pack()

        custom_path = settings.get_custom_icon_path(tool_key)
        src = f"Custom: {os.path.basename(custom_path)}" if custom_path else f"Default: {tool.icon}"
        source_label = tk.Label(current_frame, text=src, bg=bg, fg=muted, font=("", 9))
        source_label.pack()

        # Generated images grid container
        gen_grid_label = tk.Label(grid_frame, text="Generated Images (click to select):", bg=bg, fg=fg, font=("", 10, "bold"))
        gen_grid_container = tk.Frame(grid_frame, bg=bg)
        grid_cells = []  # List of (frame, model_label, image_label, step_label) tuples for grid cells
        cell_size = [150]  # Default cell size, will be calculated dynamically
        grid_cols = [2]  # Number of columns in grid

        def setup_grid(count):
            """Setup grid parameters and clear existing cells."""
            nonlocal grid_cells
            # Hide and clear existing grid
            gen_grid_label.pack_forget()
            gen_grid_container.pack_forget()
            for cell_data in grid_cells:
                cell_data[0].destroy()
            grid_cells = []

            # Fixed cell size, calculate columns to fit available width
            cell_size[0] = 120
            padding = 6
            # Use grid_frame width (already has padding applied)
            dialog.update_idletasks()
            available_width = grid_frame.winfo_width()
            if available_width < 200:
                available_width = 540  # fallback before dialog is rendered
            grid_cols[0] = max(1, available_width // (cell_size[0] + padding))

            # Configure grid columns to expand evenly
            for c in range(grid_cols[0]):
                gen_grid_container.columnconfigure(c, weight=1)

        def create_cell(index):
            """Create a single grid cell at the given index."""
            # Show grid containers and recalculate columns when first cell is created
            if not grid_cells:
                gen_grid_label.pack(pady=(10, 5))
                gen_grid_container.pack(fill=tk.X)
                # Recalculate columns based on actual current width
                dialog.update_idletasks()
                available_width = grid_frame.winfo_width()
                if available_width > 200:
                    grid_cols[0] = max(1, available_width // (cell_size[0] + 6))
                    for c in range(grid_cols[0]):
                        gen_grid_container.columnconfigure(c, weight=1)

            row, col = index // grid_cols[0], index % grid_cols[0]
            cell_frame = tk.Frame(gen_grid_container, bg=muted, bd=3, relief=tk.FLAT)
            cell_frame.grid(row=row, column=col, padx=4, pady=4, sticky="nsew")

            # Model name label (above image)
            model_label = tk.Label(cell_frame, text="", bg=bg, fg=muted, font=("", 7))
            model_label.pack(padx=2, pady=(2, 0))

            # Image label - use pixel dimensions, not character dimensions
            image_label = tk.Label(cell_frame, text="Starting...", bg=bg, fg=muted, font=("", 9))
            image_label.pack(padx=2, pady=2)

            # Step progress label (overlaid at bottom)
            step_label = tk.Label(cell_frame, text="", bg=bg, fg=accent, font=("", 8, "bold"))
            step_label.pack()

            grid_cells.append((cell_frame, model_label, image_label, step_label))

        def update_grid_cell(index, image_path, step_info=None, model_name=None):
            """Update a specific grid cell with an image and optional step info."""
            # Create cell if it doesn't exist yet
            while index >= len(grid_cells):
                create_cell(len(grid_cells))
            frame, model_label, image_label, step_label = grid_cells[index]

            # Update model name if provided
            if model_name:
                model_label.configure(text=model_name)

            # Update step info if provided
            if step_info:
                step_label.configure(text=step_info)

            # Load and display image at cell size (skip if no path provided)
            if not image_path:
                return
            photo = icons.load_icon_image(image_path, size=cell_size[0])
            if photo:
                dialog._photos.append(photo)
                image_label.configure(image=photo, text="", width=cell_size[0], height=cell_size[0])
                image_label._photo = photo

                # Make clickable (only bind once when we have a real image)
                def on_click(path=image_path, idx=index):
                    select_image(path, idx)
                image_label.bind("<Button-1>", lambda e: on_click())
                frame.bind("<Button-1>", lambda e: on_click())
                image_label.configure(cursor="hand2")

        def update_cell_step(index, step_info):
            """Update just the step info for a cell (only if it exists)."""
            if index < len(grid_cells):
                _, _, _, step_label = grid_cells[index]
                step_label.configure(text=step_info)

        def select_image(image_path, index):
            """Select an image from the grid."""
            selected_image[0] = image_path
            # Highlight selected cell
            for i, (frame, model_label, image_label, step_label) in enumerate(grid_cells):
                if i == index:
                    frame.configure(bg=accent, relief=tk.RAISED)
                else:
                    frame.configure(bg=muted, relief=tk.FLAT)
            # Update preview
            photo = icons.load_icon_image(image_path, size=96)
            if photo:
                dialog._photos.append(photo)
                preview_label.configure(image=photo, text="")
                source_label.configure(text=f"Selected: {os.path.basename(image_path)}")
            # Show accept button
            accept_frame.pack(after=gen_grid_container, pady=10)
            status_var.set("Click Accept to use this icon")

        # Accept/Regenerate buttons (hidden initially)
        accept_frame = tk.Frame(grid_frame, bg=bg)

        def do_accept():
            if selected_image[0] and os.path.exists(selected_image[0]):
                save_current_settings()
                settings.set_custom_icon(tool_key, selected_image[0])
                self._refresh_tool_icon(tool_key)
                cleanup_scroll_bindings()
                dialog.destroy()

        def do_regenerate():
            accept_frame.pack_forget()
            do_generate()

        tk.Button(accept_frame, text="✓ Accept", command=do_accept,
                  bg="#27ae60", fg="white", font=("", 10, "bold"), relief=tk.FLAT,
                  cursor="hand2", padx=20).pack(side=tk.LEFT, padx=5)
        tk.Button(accept_frame, text="↻ Regenerate", command=do_regenerate,
                  bg=accent, fg=bg, font=("", 10, "bold"), relief=tk.FLAT,
                  cursor="hand2", padx=5).pack(side=tk.LEFT, padx=5)

        # Separator
        tk.Frame(content_frame, height=2, bg=accent).pack(fill=tk.X, padx=20, pady=10)

        # Prompt entry
        tk.Label(content_frame, text="Generate with AI - Enter prompt:", bg=bg, fg=fg,
                 font=("", 10, "bold")).pack(anchor="w", padx=20)
        prompt_text = tk.Text(content_frame, height=2, bg=input_bg, fg=fg, font=("", 10),
                              insertbackground=fg, relief=tk.SUNKEN, bd=1)
        prompt_text.pack(fill=tk.X, padx=20, pady=(5, 5))
        prompt_text.insert("1.0", settings.get_tool_prompt(tool_key, tool.name))

        # Enable Ctrl+A to select all
        def select_all(event):
            prompt_text.tag_add(tk.SEL, "1.0", tk.END)
            prompt_text.mark_set(tk.INSERT, "1.0")
            prompt_text.see(tk.INSERT)
            return "break"  # Prevent default behavior
        prompt_text.bind("<Control-a>", select_all)

        # Auto-save prompt on change (with debounce)
        prompt_save_pending = [None]
        def save_prompt_debounced(event=None):
            # Cancel any pending save
            if prompt_save_pending[0]:
                dialog.after_cancel(prompt_save_pending[0])
            # Schedule save after 500ms of no typing
            prompt_save_pending[0] = dialog.after(500, lambda: settings.save_tool_prompt(tool_key, prompt_text.get("1.0", tk.END).strip()))
        prompt_text.bind("<KeyRelease>", save_prompt_debounced)

        # Load saved settings
        saved_settings = settings.get_icon_gen_settings()

        # Advanced options variables (created now, UI packed after gen_btn)
        adv_expanded = tk.BooleanVar(value=saved_settings.get("expanded", False))
        steps_var = tk.IntVar(value=saved_settings.get("steps", 20))
        samples_var = tk.IntVar(value=saved_settings.get("samples", 1))
        guidance_var = tk.DoubleVar(value=saved_settings.get("guidance", 7.5))
        prompt_variations = []  # List to store generated prompt variations
        variations_frame = [None]  # Frame to display variations (created on demand)
        model_vars = {}
        saved_models = saved_settings.get("selected_models", [])
        for model_name in available_models:
            if saved_models:
                # Use saved selection
                is_selected = model_name in saved_models
            else:
                # No saved settings: select ALL models by default
                is_selected = True
            model_vars[model_name] = tk.BooleanVar(value=is_selected)

        def save_current_settings():
            """Save current settings to config."""
            selected = [m for m, v in model_vars.items() if v.get()]
            # Get sys_icons_expanded if it exists
            try:
                sys_expanded = sys_icons_expanded.get()
            except NameError:
                sys_expanded = True
            settings.save_icon_gen_settings(
                steps=steps_var.get(),
                samples=samples_var.get(),
                guidance=guidance_var.get(),
                selected_models=selected,
                expanded=adv_expanded.get(),
                sys_icons_expanded=sys_expanded
            )
            # Save prompt per-tool (only if prompt_text exists)
            try:
                current_prompt = prompt_text.get("1.0", tk.END).strip()
                settings.save_tool_prompt(tool_key, current_prompt)
            except NameError:
                pass  # prompt_text not yet created

        # Auto-save on settings change
        def on_setting_change(*args):
            save_current_settings()

        steps_var.trace_add("write", on_setting_change)
        samples_var.trace_add("write", on_setting_change)
        guidance_var.trace_add("write", on_setting_change)
        adv_expanded.trace_add("write", on_setting_change)
        for var in model_vars.values():
            var.trace_add("write", on_setting_change)

        status_var = tk.StringVar(value="")
        current_process = [None]  # Track current subprocess for interrupt
        interrupt_flag = [False]  # Signal to stop generation
        current_preview_file = [None]  # Track current preview for interrupt save

        def do_interrupt():
            """Interrupt the current generation."""
            if current_process[0] is not None:
                interrupt_flag[0] = True
                try:
                    current_process[0].terminate()
                except Exception:
                    pass

        def do_generate():
            prompt = prompt_text.get("1.0", tk.END).strip()
            if not prompt:
                return

            # Save settings before generating
            save_current_settings()

            diffusers = os.path.join(state.ROOT_DIR, "tools_personal", "diffusers_gui", "main.py")
            if not os.path.exists(diffusers):
                status_var.set("Error: Diffusers not found")
                return

            # Get selected models
            selected_models = [m for m, v in model_vars.items() if v.get()]
            if not selected_models:
                selected_models = available_models[:1] if available_models else []

            samples_per_model = samples_var.get()
            steps = steps_var.get()
            total_images = len(selected_models) * samples_per_model

            if total_images == 0:
                status_var.set("No models available")
                return

            os.makedirs(state.CUSTOM_ICONS_DIR, exist_ok=True)
            import time
            import tempfile

            # Setup grid parameters (cells created on-demand)
            setup_grid(total_images)

            interrupt_flag[0] = False
            gen_btn.config(text="Interrupt", command=do_interrupt, bg="#c0392b")
            accept_frame.pack_forget()
            generated_images.clear()
            selected_image[0] = None
            dialog.update()

            # Generate images sequentially
            current_index = [0]  # Track which image we're generating

            def generation_finished():
                """Reset button state when generation completes or is interrupted."""
                gen_btn.config(text="Generate Icon", command=do_generate, bg=accent)
                current_process[0] = None
                if generated_images:
                    status_var.set(f"Generated {len(generated_images)} images - click to select")
                elif interrupt_flag[0]:
                    status_var.set("Generation interrupted")

            def generate_next():
                idx = current_index[0]
                if idx >= total_images or interrupt_flag[0]:
                    # All done or interrupted
                    generation_finished()
                    return

                model_idx = idx // samples_per_model
                model_name = selected_models[model_idx]
                model_path = os.path.join(models_dir, model_name)

                timestamp = int(time.time() * 1000)
                out = os.path.join(state.CUSTOM_ICONS_DIR, f"{tool_key.replace(' ', '_').lower()}_{timestamp}.png")
                preview_file = os.path.join(tempfile.gettempdir(), f"icon_preview_{timestamp}.png")

                short_model = model_name[:20] + "..." if len(model_name) > 23 else model_name.replace('.safetensors', '')
                status_var.set(f"Image {idx+1}/{total_images}: {short_model}")
                # Create cell and set model name immediately
                update_grid_cell(idx, None, "Starting...", model_name=short_model)
                dialog.update()

                # Start subprocess
                guidance = guidance_var.get()
                process = subprocess.Popen(
                    [sys.executable, diffusers, "--icon", "--icon-size", "256",
                     "-p", prompt, "-o", out, "-s", str(steps), "-g", str(guidance),
                     "-m", model_path, "--preview-path", preview_file],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1
                )
                current_process[0] = process
                current_preview_file[0] = preview_file

                last_preview_mtime = [0]
                current_step_info = ["Step 0/?"]

                # Use a queue for non-blocking stdout reading
                output_queue = queue.Queue()

                def read_output():
                    """Thread function to read stdout without blocking."""
                    try:
                        for line in iter(process.stdout.readline, ''):
                            if line:
                                output_queue.put(line)
                            if process.poll() is not None:
                                break
                    except Exception:
                        pass

                reader_thread = threading.Thread(target=read_output, daemon=True)
                reader_thread.start()

                def poll_progress():
                    retcode = process.poll()

                    # Read from queue (non-blocking)
                    try:
                        while True:
                            line = output_queue.get_nowait()
                            if "PREVIEW:" in line:
                                parts = line.strip().split("PREVIEW:")[1].split("/")
                                if len(parts) == 2:
                                    step, total = int(parts[0]), int(parts[1])
                                    current_step_info[0] = f"Step {step}/{total}"
                                    status_var.set(f"Image {idx+1}/{total_images}: Step {step}/{total}")
                                    update_cell_step(idx, current_step_info[0])
                    except queue.Empty:
                        pass

                    # Check for updated preview file
                    if os.path.exists(preview_file):
                        try:
                            mtime = os.path.getmtime(preview_file)
                            if mtime > last_preview_mtime[0]:
                                last_preview_mtime[0] = mtime
                                update_grid_cell(idx, preview_file, current_step_info[0])
                        except (OSError, IOError):
                            pass

                    if retcode is None and not interrupt_flag[0]:
                        dialog.after(150, poll_progress)
                    else:
                        # Check if interrupted - save preview as final image
                        was_interrupted = interrupt_flag[0] or retcode != 0
                        if was_interrupted and os.path.exists(preview_file):
                            # Save the preview as a partial result
                            import shutil
                            partial_out = os.path.join(state.CUSTOM_ICONS_DIR, f"{tool_key.replace(' ', '_').lower()}_{timestamp}_partial.png")
                            try:
                                shutil.copy2(preview_file, partial_out)
                                generated_images.append(partial_out)
                                update_grid_cell(idx, partial_out, "Partial")
                            except Exception:
                                pass

                        # Cleanup preview
                        try:
                            if os.path.exists(preview_file):
                                os.remove(preview_file)
                        except OSError:
                            pass

                        if not was_interrupted and retcode == 0 and os.path.exists(out):
                            generated_images.append(out)
                            update_grid_cell(idx, out, "Done ✓")

                        current_process[0] = None

                        # Stop if interrupted, otherwise generate next
                        if interrupt_flag[0]:
                            generation_finished()
                        else:
                            current_index[0] += 1
                            dialog.after(100, generate_next)

                dialog.after(100, poll_progress)

            generate_next()

        gen_btn = tk.Button(content_frame, text="Generate Icon", command=do_generate,
                            bg=accent, fg=bg, font=("", 10, "bold"), relief=tk.FLAT, cursor="hand2")
        gen_btn.pack(fill=tk.X, padx=20)

        # Advanced options (expandable) - below Generate button
        adv_header = tk.Frame(content_frame, bg=bg)
        adv_header.pack(fill=tk.X, padx=20, pady=(5, 0))

        adv_frame = tk.Frame(content_frame, bg=bg)

        def toggle_advanced():
            if adv_expanded.get():
                adv_frame.pack(fill=tk.X, padx=20, pady=(0, 5), after=adv_header)
                adv_toggle_btn.configure(text="▼ Advanced Options")
            else:
                adv_frame.pack_forget()
                adv_toggle_btn.configure(text="▶ Advanced Options")

        adv_toggle_btn = tk.Button(adv_header,
                                   text="▼ Advanced Options" if adv_expanded.get() else "▶ Advanced Options",
                                   bg=bg, fg=muted, font=("", 9), relief=tk.FLAT, cursor="hand2",
                                   command=lambda: (adv_expanded.set(not adv_expanded.get()), toggle_advanced()))
        adv_toggle_btn.pack(anchor="w")

        # Steps setting
        steps_frame = tk.Frame(adv_frame, bg=bg)
        steps_frame.pack(fill=tk.X, pady=3)
        tk.Label(steps_frame, text="Steps:", bg=bg, fg=fg, font=("", 9), width=12, anchor="w").pack(side=tk.LEFT)
        tk.Spinbox(steps_frame, from_=5, to=50, textvariable=steps_var, width=5,
                   bg=input_bg, fg=fg, font=("", 9), buttonbackground=bg).pack(side=tk.LEFT)
        tk.Label(steps_frame, text="(5-50, higher = better quality)", bg=bg, fg=muted, font=("", 8)).pack(side=tk.LEFT, padx=5)

        # Samples per model setting
        samples_frame = tk.Frame(adv_frame, bg=bg)
        samples_frame.pack(fill=tk.X, pady=3)
        tk.Label(samples_frame, text="Samples:", bg=bg, fg=fg, font=("", 9), width=12, anchor="w").pack(side=tk.LEFT)
        tk.Spinbox(samples_frame, from_=1, to=20, textvariable=samples_var, width=5,
                   bg=input_bg, fg=fg, font=("", 9), buttonbackground=bg).pack(side=tk.LEFT)
        tk.Label(samples_frame, text="(per model)", bg=bg, fg=muted, font=("", 8)).pack(side=tk.LEFT, padx=5)

        # Guidance scale setting
        guidance_frame = tk.Frame(adv_frame, bg=bg)
        guidance_frame.pack(fill=tk.X, pady=3)
        tk.Label(guidance_frame, text="Guidance:", bg=bg, fg=fg, font=("", 9), width=12, anchor="w").pack(side=tk.LEFT)
        tk.Spinbox(guidance_frame, from_=1.0, to=20.0, increment=0.5, textvariable=guidance_var, width=5,
                   bg=input_bg, fg=fg, font=("", 9), buttonbackground=bg).pack(side=tk.LEFT)
        tk.Label(guidance_frame, text="(1-20, higher = follow prompt more)", bg=bg, fg=muted, font=("", 8)).pack(side=tk.LEFT, padx=5)

        # Model selection
        tk.Label(adv_frame, text="Models:", bg=bg, fg=fg, font=("", 9)).pack(anchor="w", pady=(5, 2))
        models_frame = tk.Frame(adv_frame, bg=bg)
        models_frame.pack(fill=tk.X, padx=10)
        for model_name, var in model_vars.items():
            short_name = model_name[:30] + "..." if len(model_name) > 33 else model_name.replace('.safetensors', '')
            tk.Checkbutton(models_frame, text=short_name, variable=var,
                           bg=bg, fg=fg, selectcolor=input_bg, activebackground=bg,
                           activeforeground=fg, font=("", 8)).pack(anchor="w")

        if not available_models:
            tk.Label(models_frame, text="No models found in diffusers/models/", bg=bg, fg=muted, font=("", 8)).pack(anchor="w")

        # Prompt Variations section
        tk.Frame(adv_frame, height=1, bg=muted).pack(fill=tk.X, pady=(10, 5))
        tk.Label(adv_frame, text="Prompt Variations:", bg=bg, fg=fg, font=("", 9)).pack(anchor="w", pady=(0, 3))

        variations_status_var = tk.StringVar(value="")
        gen_varied_btn = [None]  # Forward reference for generate varied icons button

        def suggest_variations():
            """Use Gemini to generate prompt variations."""
            GeminiClient, ModelTier = _gemini_client()
            if GeminiClient is None:
                variations_status_var.set("Gemini client not available")
                return

            base_prompt = prompt_text.get("1.0", tk.END).strip()
            if not base_prompt:
                variations_status_var.set("Enter a prompt first")
                return

            count = samples_var.get()
            variations_status_var.set(f"Generating {count} variations...")
            dialog.update()

            def generate_in_thread():
                try:
                    client = GeminiClient(tier=ModelTier.WEAK)
                    system_instruction = (
                        "You are a wildly creative icon designer who thinks outside the box. "
                        "Your task is to generate RADICALLY DIFFERENT icon concepts - not minor rewrites. "
                        "Each variation must be a completely fresh take with:\n"
                        "- Different visual metaphors (abstract shapes, objects, symbols, characters)\n"
                        "- Different art styles (flat, 3D, isometric, pixel art, watercolor, neon, glass, clay, origami, etc.)\n"
                        "- Different color schemes (vibrant, pastel, monochrome, dark, gradient, duotone)\n"
                        "- Different compositions (centered, dynamic, geometric, organic, layered)\n"
                        "- Different moods (playful, professional, futuristic, vintage, minimal, ornate)\n\n"
                        "Be bold and unexpected! If the original is flat, make one 3D. If it's literal, make one abstract. "
                        "Never repeat the same adjectives or style keywords across variations. "
                        "Return ONLY the prompts, one per line, no numbering or prefixes."
                    )
                    user_msg = f"Generate {count} COMPLETELY DIFFERENT icon concepts inspired by this idea:\n\n{base_prompt}\n\nMake each one unique in style, metaphor, and mood. Be creative and unexpected!"

                    response = client.generate(user_msg, system=system_instruction)
                    if response:
                        # Parse response into list of variations
                        lines = [line.strip() for line in response.strip().split('\n') if line.strip()]
                        # Take only the requested count
                        variations = lines[:count]
                        dialog.after(0, lambda: display_variations(variations))
                    else:
                        dialog.after(0, lambda: variations_status_var.set("Failed to generate variations"))
                except Exception as e:
                    error_msg = str(e)[:50]
                    dialog.after(0, lambda: variations_status_var.set(f"Error: {error_msg}"))

            threading.Thread(target=generate_in_thread, daemon=True).start()

        def display_variations(variations):
            """Display generated variations in the UI."""
            prompt_variations.clear()
            prompt_variations.extend(variations)

            # Remove old variations frame if exists
            if variations_frame[0]:
                variations_frame[0].destroy()

            # Count selected models
            selected_count = len([m for m, v in model_vars.items() if v.get()])
            if selected_count == 0:
                selected_count = 1  # Will use first available
            total_images = len(variations) * selected_count

            variations_status_var.set(f"{len(variations)} variations × {selected_count} models = {total_images} images")

            # Create new frame for variations
            vf = tk.Frame(adv_frame, bg=bg)
            vf.pack(fill=tk.X, pady=(5, 0))
            variations_frame[0] = vf

            for i, variation in enumerate(variations):
                row = tk.Frame(vf, bg=bg)
                row.pack(fill=tk.X, pady=2)

                # Truncate display text but store full prompt
                display_text = variation[:60] + "..." if len(variation) > 63 else variation
                tk.Label(row, text=f"{i+1}. {display_text}", bg=bg, fg=fg, font=("", 8),
                        anchor="w", wraplength=400).pack(side=tk.LEFT, fill=tk.X, expand=True)

                # Use button to copy variation to main prompt
                def use_variation(v=variation):
                    prompt_text.delete("1.0", tk.END)
                    prompt_text.insert("1.0", v)
                    settings.save_tool_prompt(tool_key, v)

                tk.Button(row, text="Use", command=use_variation, bg=input_bg, fg=fg,
                         font=("", 7), relief=tk.GROOVE, cursor="hand2", padx=4, pady=0).pack(side=tk.RIGHT)

            # Show "Generate Varied Icons" button with count
            if gen_varied_btn[0]:
                gen_varied_btn[0].config(text=f"Generate {total_images} Varied Icons")
                gen_varied_btn[0].pack(fill=tk.X, pady=(8, 0))

        def do_generate_varied():
            """Generate one icon per model × variation combination."""
            if not prompt_variations:
                variations_status_var.set("No variations to generate")
                return

            # Get ALL selected models (generate for each model × variation)
            selected_models = [m for m, v in model_vars.items() if v.get()]
            if not selected_models:
                selected_models = available_models[:1] if available_models else []

            if not selected_models:
                status_var.set("No models available")
                return

            diffusers = os.path.join(state.ROOT_DIR, "tools_personal", "diffusers_gui", "main.py")
            if not os.path.exists(diffusers):
                status_var.set("Error: Diffusers not found")
                return

            steps = steps_var.get()
            # Generate for each model × variation combination
            total_images = len(prompt_variations) * len(selected_models)

            os.makedirs(state.CUSTOM_ICONS_DIR, exist_ok=True)
            import time
            import tempfile

            # Build list of (model_name, model_path, variation_prompt) tuples
            generation_queue = []
            for model_name in selected_models:
                model_path = os.path.join(models_dir, model_name)
                for variation_prompt in prompt_variations:
                    generation_queue.append((model_name, model_path, variation_prompt))

            # Setup grid parameters
            setup_grid(total_images)

            interrupt_flag[0] = False
            gen_btn.config(text="Interrupt", command=do_interrupt, bg="#c0392b")
            accept_frame.pack_forget()
            generated_images.clear()
            selected_image[0] = None
            dialog.update()

            current_index = [0]

            def generation_finished():
                gen_btn.config(text="Generate Icon", command=do_generate, bg=accent)
                current_process[0] = None
                if generated_images:
                    status_var.set(f"Generated {len(generated_images)} varied images - click to select")
                elif interrupt_flag[0]:
                    status_var.set("Generation interrupted")

            def generate_next_varied():
                idx = current_index[0]
                if idx >= total_images or interrupt_flag[0]:
                    generation_finished()
                    return

                model_name, model_path, variation_prompt = generation_queue[idx]
                timestamp = int(time.time() * 1000)
                out = os.path.join(state.CUSTOM_ICONS_DIR, f"{tool_key.replace(' ', '_').lower()}_{timestamp}.png")
                preview_file = os.path.join(tempfile.gettempdir(), f"icon_preview_{timestamp}.png")

                short_model = model_name[:20] + "..." if len(model_name) > 23 else model_name.replace('.safetensors', '')
                status_var.set(f"Image {idx+1}/{total_images} ({short_model})")
                update_grid_cell(idx, None, "Starting...", model_name=short_model)
                dialog.update()

                current_preview_file[0] = preview_file

                guidance = guidance_var.get()
                cmd = [
                    sys.executable, diffusers,
                    "--icon", "--icon-size", "256",
                    "-p", variation_prompt,
                    "-o", preview_file,
                    "-s", str(steps),
                    "-g", str(guidance),
                    "-m", model_path,
                ]

                def run_generation():
                    try:
                        proc = subprocess.Popen(
                            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
                        )
                        current_process[0] = proc

                        while True:
                            line = proc.stdout.readline()
                            if not line and proc.poll() is not None:
                                break
                            line = line.strip()
                            if line.startswith("STEP:"):
                                step_info = line.replace("STEP:", "").strip()
                                dialog.after(0, lambda s=step_info: update_grid_cell(idx, None, s))
                            elif line.startswith("PREVIEW:"):
                                pass

                        proc.wait()

                        if interrupt_flag[0]:
                            dialog.after(0, generation_finished)
                            return

                        if os.path.exists(preview_file):
                            import shutil
                            shutil.copy2(preview_file, out)
                            generated_images.append(out)

                            def update_ui():
                                # Pass the file path - update_grid_cell handles image loading
                                update_grid_cell(idx, out, "Done")
                                current_index[0] += 1
                                dialog.after(100, generate_next_varied)

                            dialog.after(0, update_ui)
                        else:
                            def mark_failed():
                                update_grid_cell(idx, None, "Failed")
                                current_index[0] += 1
                                dialog.after(100, generate_next_varied)
                            dialog.after(0, mark_failed)

                    except Exception as e:
                        error_msg = str(e)[:20]

                        def mark_error():
                            update_grid_cell(idx, None, f"Error: {error_msg}")
                            current_index[0] += 1
                            dialog.after(100, generate_next_varied)
                        dialog.after(0, mark_error)

                threading.Thread(target=run_generation, daemon=True).start()

            generate_next_varied()

        # Suggest variations button
        suggest_btn_frame = tk.Frame(adv_frame, bg=bg)
        suggest_btn_frame.pack(fill=tk.X, pady=(0, 3))
        tk.Button(suggest_btn_frame, text="Suggest Variations", command=suggest_variations,
                 bg=input_bg, fg=fg, font=("", 9), relief=tk.GROOVE, cursor="hand2").pack(side=tk.LEFT)
        tk.Label(suggest_btn_frame, textvariable=variations_status_var, bg=bg, fg=muted, font=("", 8)).pack(side=tk.LEFT, padx=10)

        # Generate varied icons button (hidden until variations exist)
        gen_varied_btn[0] = tk.Button(adv_frame, text="Generate Varied Icons", command=do_generate_varied,
                                      bg="#2980b9", fg="white", font=("", 9, "bold"), relief=tk.FLAT, cursor="hand2")
        # Initially hidden - shown after variations are generated

        # Show advanced options if saved as expanded
        if adv_expanded.get():
            adv_frame.pack(fill=tk.X, padx=20, pady=(0, 5), after=adv_header)

        # Separator
        tk.Frame(content_frame, height=2, bg=muted).pack(fill=tk.X, padx=20, pady=15)

        # Browse
        def do_browse():
            path = filedialog.askopenfilename(filetypes=[("Images", "*.png *.jpg *.svg")])
            if path:
                import shutil
                save_current_settings()
                os.makedirs(state.CUSTOM_ICONS_DIR, exist_ok=True)
                dest = os.path.join(state.CUSTOM_ICONS_DIR,
                                    f"{tool_key.replace(' ', '_').lower()}{os.path.splitext(path)[1]}")
                shutil.copy2(path, dest)
                settings.set_custom_icon(tool_key, dest)
                self._refresh_tool_icon(tool_key)
                cleanup_scroll_bindings()
                dialog.destroy()

        tk.Button(content_frame, text="Browse for Image...", command=do_browse,
                  bg=bg, fg=fg, font=("", 10), relief=tk.GROOVE, cursor="hand2").pack(fill=tk.X, padx=20, pady=(0, 10))

        # === Icon Browser (tabbed: All / System Icons / Emojis) ===
        browser_frame = tk.Frame(content_frame, bg=bg)
        browser_frame.pack(fill=tk.BOTH, expand=True, padx=20, pady=(0, 10))

        # Keep sys_icons_expanded for backward compat with save_current_settings
        sys_icons_expanded = tk.BooleanVar(value=saved_settings.get("sys_icons_expanded", True))
        browser_container = tk.Frame(browser_frame, bg=bg)
        browser_loaded = [False]
        display_generation = [0]
        icon_thread_pool = [None]  # Will hold ThreadPoolExecutor once browser loads

        def select_browser_icon(icon_name, icon_path):
            """Select an icon from the browser (system icon or emoji)."""
            import shutil
            save_current_settings()
            # Cancel in-flight icon loading workers
            if browser_loaded[0] and icon_thread_pool[0]:
                display_generation[0] += 1
                icon_thread_pool[0].shutdown(wait=False)
            os.makedirs(state.CUSTOM_ICONS_DIR, exist_ok=True)
            ext = os.path.splitext(icon_path)[1]
            dest = os.path.join(state.CUSTOM_ICONS_DIR, f"{tool_key.replace(' ', '_').lower()}_icon{ext}")
            shutil.copy2(icon_path, dest)
            settings.set_custom_icon(tool_key, dest)
            self._refresh_tool_icon(tool_key)
            cleanup_scroll_bindings()
            dialog.destroy()

        def load_icon_browser():
            """Load and display the tabbed icon browser."""
            if browser_loaded[0]:
                return
            browser_loaded[0] = True

            # --- Tab Bar ---
            tab_bar = tk.Frame(browser_container, bg=bg)
            tab_bar.pack(fill=tk.X, pady=(0, 5))

            active_tab = ["All"]
            tab_buttons = {}

            def switch_tab(tab_name):
                active_tab[0] = tab_name
                for name, btn in tab_buttons.items():
                    if name == tab_name:
                        btn.configure(bg=accent, fg=bg, relief=tk.SUNKEN)
                    else:
                        btn.configure(bg=input_bg, fg=fg, relief=tk.FLAT)
                redisplay_icons()

            for tab_name in ["All", "System Icons", "Emojis"]:
                btn = tk.Button(tab_bar, text=tab_name, font=("", 9, "bold"),
                                bg=accent if tab_name == "All" else input_bg,
                                fg=bg if tab_name == "All" else fg,
                                relief=tk.SUNKEN if tab_name == "All" else tk.FLAT,
                                cursor="hand2", padx=12, pady=2, bd=1,
                                command=lambda t=tab_name: switch_tab(t))
                btn.pack(side=tk.LEFT, padx=(0, 2))
                tab_buttons[tab_name] = btn

            # --- Search Box ---
            search_frame = tk.Frame(browser_container, bg=bg)
            search_frame.pack(fill=tk.X, pady=(0, 5))
            tk.Label(search_frame, text="Search:", bg=bg, fg=fg, font=("", 9)).pack(side=tk.LEFT)
            search_var = tk.StringVar()
            search_entry = tk.Entry(search_frame, textvariable=search_var, bg=input_bg, fg=fg,
                                    insertbackground=fg, font=("", 9))
            search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(5, 0))

            def search_select_all(_event):
                search_entry.select_range(0, tk.END)
                return "break"
            search_entry.bind("<Control-a>", search_select_all)

            # --- Status Bar (packed before grid so it gets space at bottom) ---
            icons_status_frame = tk.Frame(browser_container, bg=bg)
            icons_status_frame.pack(fill=tk.X, pady=(2, 0), side=tk.BOTTOM)
            hover_path_var = tk.StringVar(value="")
            icon_count_var = tk.StringVar(value="Loading...")
            tk.Label(icons_status_frame, textvariable=icon_count_var, bg=bg, fg=accent,
                     font=("", 12), anchor="w").pack(side=tk.LEFT)
            tk.Label(icons_status_frame, textvariable=hover_path_var, bg=bg, fg=muted,
                     font=("", 8), anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))

            # --- Scrollable Grid ---
            icons_grid_frame = tk.Frame(browser_container, bg=bg)
            icons_grid_frame.pack(fill=tk.BOTH, expand=True)

            icons_canvas = tk.Canvas(icons_grid_frame, bg=bg, highlightthickness=0, width=540)
            icons_scrollbar = tk.Scrollbar(icons_grid_frame, orient=tk.VERTICAL, command=icons_canvas.yview)
            icons_inner = tk.Frame(icons_canvas, bg=bg)

            icons_canvas.configure(yscrollcommand=icons_scrollbar.set)
            icons_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
            icons_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            icons_window = icons_canvas.create_window((0, 0), window=icons_inner, anchor="nw")
            icons_inner.bind("<Configure>", lambda _e: icons_canvas.configure(scrollregion=icons_canvas.bbox("all")))
            icons_canvas.bind("<Configure>", lambda _e: icons_canvas.itemconfig(icons_window, width=_e.width))

            # Mouse wheel scrolling - return "break" to prevent outer canvas scroll
            def on_icons_scroll(event):
                icons_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
                return "break"
            def on_icons_scroll_linux(event):
                if event.num == 4:
                    icons_canvas.yview_scroll(-1, "units")
                elif event.num == 5:
                    icons_canvas.yview_scroll(1, "units")
                return "break"

            icons_canvas.bind("<MouseWheel>", on_icons_scroll)
            icons_canvas.bind("<Button-4>", on_icons_scroll_linux)
            icons_canvas.bind("<Button-5>", on_icons_scroll_linux)
            icons_inner.bind("<MouseWheel>", on_icons_scroll)
            icons_inner.bind("<Button-4>", on_icons_scroll_linux)
            icons_inner.bind("<Button-5>", on_icons_scroll_linux)

            icon_size = 40
            padding = 4
            scrollbar_width = 20

            # --- Data Storage ---
            system_icons = []     # [(name, path), ...] - deduplicated system icons
            emoji_items = []      # [(name, path), ...] - rendered emoji PNGs
            seen_system = {}      # name -> path, for dedup
            icon_widgets = []     # Currently displayed grid widgets
            system_done = [False]
            emoji_done = [False]
            load_queue = queue.Queue()

            # --- Async Icon Loading State ---
            photo_cache: Dict[tuple, Optional[ImageTk.PhotoImage]] = {}
            icon_thread_pool[0] = ThreadPoolExecutor(max_workers=4)
            image_result_queue = queue.Queue()

            def get_or_create_photo(pil_img, path, size):
                """Convert PIL Image to PhotoImage with caching."""
                key = (path, size)
                if key in photo_cache:
                    cached = photo_cache[key]
                    if cached is not None:
                        return cached
                    return None
                if pil_img is None:
                    photo_cache[key] = None
                    return None
                try:
                    photo = ImageTk.PhotoImage(pil_img)
                    dialog._photos.append(photo)
                    photo_cache[key] = photo
                    return photo
                except Exception:
                    photo_cache[key] = None
                    return None

            def _load_icon_worker(generation, index, icon_path, size):
                """Background worker: load a single icon as PIL Image."""
                if generation != display_generation[0]:
                    return
                pil_img = icons.load_pil_image(icon_path, size)
                if generation != display_generation[0]:
                    return
                image_result_queue.put((generation, index, icon_path, size, pil_img))

            def on_icon_hover(icon_path):
                hover_path_var.set(icon_path)

            def on_icon_leave():
                hover_path_var.set("")

            # --- Grid Display ---
            def get_items_for_tab():
                """Get the icon list for the active tab, filtered by search."""
                tab = active_tab[0]
                if tab == "All":
                    items = system_icons + emoji_items
                elif tab == "System Icons":
                    items = system_icons
                else:
                    items = emoji_items

                query = search_var.get().lower().strip()
                if query:
                    items = [(n, p) for n, p in items if query in n.lower()]
                return items

            def _setup_cell_bindings(cell, lbl, icon_path):
                """Bind click/scroll/hover events to a cell and its label."""
                lbl.bind("<Button-1>", lambda _e, p=icon_path: select_browser_icon("", p))
                cell.bind("<Button-1>", lambda _e, p=icon_path: select_browser_icon("", p))
                lbl.bind("<MouseWheel>", on_icons_scroll)
                lbl.bind("<Button-4>", on_icons_scroll_linux)
                lbl.bind("<Button-5>", on_icons_scroll_linux)
                lbl.bind("<Enter>", lambda _e, p=icon_path: on_icon_hover(p))
                lbl.bind("<Leave>", lambda _e: on_icon_leave())

            def redisplay_icons():
                """Redisplay icons with async image loading."""
                # Bump generation to cancel in-flight workers
                display_generation[0] += 1
                gen = display_generation[0]

                for widget, _, _ in icon_widgets:
                    widget.destroy()
                icon_widgets.clear()

                items = get_items_for_tab()

                canvas_width = icons_canvas.winfo_width() - scrollbar_width
                if canvas_width < 100:
                    canvas_width = 500 - scrollbar_width
                col_width = icon_size + padding * 2
                num_cols = max(1, canvas_width // col_width)
                cell_size = icon_size + padding * 2

                pending_count = [0]
                cell_refs = {}  # index -> (cell, lbl)

                for idx, (icon_name, icon_path) in enumerate(items):
                    row, col = idx // num_cols, idx % num_cols
                    cell = tk.Frame(icons_inner, bg=bg, cursor="hand2",
                                    width=cell_size, height=cell_size)
                    cell.grid(row=row, column=col, padx=padding, pady=padding)
                    cell.grid_propagate(False)

                    # Check caches: PhotoImage cache first, then PIL cache
                    pil_key = (icon_path, icon_size)
                    photo = None
                    if pil_key in photo_cache:
                        photo = photo_cache[pil_key]
                    elif pil_key in icons._pil_image_cache:
                        pil_img = icons._pil_image_cache[pil_key]
                        photo = get_or_create_photo(pil_img, icon_path, icon_size)

                    if photo:
                        lbl = tk.Label(cell, image=photo, bg=bg, cursor="hand2")
                        lbl.pack(expand=True)
                        _setup_cell_bindings(cell, lbl, icon_path)
                    else:
                        # Placeholder — will be replaced async
                        lbl = tk.Label(cell, text="...", bg=bg, fg=muted,
                                       cursor="hand2", width=3, height=1,
                                       font=("", 8))
                        lbl.pack(expand=True)
                        _setup_cell_bindings(cell, lbl, icon_path)
                        cell_refs[idx] = (cell, lbl, icon_path)
                        pending_count[0] += 1
                        icon_thread_pool[0].submit(_load_icon_worker, gen, idx, icon_path, icon_size)

                    icon_widgets.append((cell, icon_name, icon_path))

                icons_canvas.yview_moveto(0)
                icon_count_var.set(f"{len(items)} icons")

                # Start polling if there are pending loads
                if pending_count[0] > 0:
                    _start_result_polling(gen, cell_refs, pending_count)

            def _start_result_polling(generation, cell_refs, pending_count):
                """Poll image_result_queue and update placeholder cells."""
                def poll():
                    if generation != display_generation[0]:
                        return  # Stale generation, stop polling
                    processed = 0
                    while processed < 15:
                        try:
                            gen, idx, path, size, pil_img = image_result_queue.get_nowait()
                        except queue.Empty:
                            break
                        if gen != generation:
                            continue  # Skip stale results
                        processed += 1
                        pending_count[0] -= 1
                        if idx not in cell_refs:
                            continue
                        cell, lbl, icon_path = cell_refs[idx]
                        photo = get_or_create_photo(pil_img, path, size)
                        if photo:
                            try:
                                lbl.configure(image=photo, text="")
                            except tk.TclError:
                                pass  # Widget destroyed
                        del cell_refs[idx]

                    if pending_count[0] > 0 and generation == display_generation[0]:
                        dialog.after(30, poll)
                poll()

            # --- Queue Processing ---
            def process_load_queue():
                """Process items from background loading threads."""
                batch_size = 10
                processed = 0
                while processed < batch_size:
                    try:
                        item = load_queue.get_nowait()
                        item_type = item[0]

                        if item_type == "system_done":
                            system_done[0] = True
                            system_icons.sort(key=lambda x: x[0].lower())
                            if system_done[0] and emoji_done[0]:
                                redisplay_icons()
                            continue

                        if item_type == "emoji_done":
                            emoji_done[0] = True
                            if system_done[0] and emoji_done[0]:
                                redisplay_icons()
                            continue

                        if item_type == "system":
                            _, name, path = item
                            if name not in seen_system or 'scalable' in path or '128' in path:
                                if name in seen_system:
                                    system_icons[:] = [(n, p) for n, p in system_icons if n != name]
                                seen_system[name] = path
                                system_icons.append((name, path))

                        elif item_type == "emoji":
                            _, name, path = item
                            emoji_items.append((name, path))

                        processed += 1
                    except queue.Empty:
                        break

                all_done = system_done[0] and emoji_done[0]
                if not all_done:
                    total = len(system_icons) + len(emoji_items)
                    icon_count_var.set(f"Loading... {total}")
                    dialog.after(50, process_load_queue)
                else:
                    redisplay_icons()

            # --- Background Loaders ---
            def load_system_icons_thread():
                """Background thread: discover system icons."""
                for name, path in icons.iter_system_icons():
                    load_queue.put(("system", name, path))
                load_queue.put(("system_done",))

            def load_emojis_thread():
                """Background thread: render emojis to cached PNGs."""
                cache_dir = icons._get_emoji_cache_dir()
                for emoji_char, emoji_name in icons.EMOJI_LIST:
                    safe_name = emoji_name.replace(" ", "_").replace("/", "_")
                    cache_file = os.path.join(cache_dir, f"{safe_name}.png")
                    if not os.path.exists(cache_file):
                        icons.render_emoji_icon(emoji_char, cache_file, size=128)
                    if os.path.exists(cache_file):
                        load_queue.put(("emoji", f"{emoji_char} {emoji_name}", cache_file))
                load_queue.put(("emoji_done",))

            # --- Debounced Search ---
            search_pending = [None]
            def do_search():
                redisplay_icons()

            def on_search_change(*_args):
                if search_pending[0]:
                    dialog.after_cancel(search_pending[0])
                search_pending[0] = dialog.after(200, do_search)

            search_var.trace_add("write", on_search_change)

            # --- Reflow on Resize ---
            last_canvas_width = [0]
            def on_icons_canvas_resize(event):
                if abs(event.width - last_canvas_width[0]) > icon_size + padding * 2:
                    last_canvas_width[0] = event.width
                    if system_done[0] and emoji_done[0]:
                        redisplay_icons()
            icons_canvas.bind("<Configure>", on_icons_canvas_resize, add="+")

            # --- Start Loading ---
            threading.Thread(target=load_system_icons_thread, daemon=True).start()
            threading.Thread(target=load_emojis_thread, daemon=True).start()
            dialog.after(50, process_load_queue)

        # --- Toggle Button ---
        def toggle_browser():
            if sys_icons_expanded.get():
                browser_container.pack(fill=tk.BOTH, expand=True, pady=(5, 0))
                browser_toggle.configure(text="▼ Icon Browser")
                load_icon_browser()
            else:
                browser_container.pack_forget()
                browser_toggle.configure(text="▶ Icon Browser")
            save_current_settings()

        browser_toggle = tk.Button(browser_frame,
                                   text="▼ Icon Browser" if sys_icons_expanded.get() else "▶ Icon Browser",
                                   bg=bg, fg=muted, font=("", 9), relief=tk.FLAT, cursor="hand2",
                                   command=lambda: (sys_icons_expanded.set(not sys_icons_expanded.get()), toggle_browser()))
        browser_toggle.pack(anchor="w")

        # Auto-expand if saved as expanded
        if sys_icons_expanded.get():
            dialog.after(100, toggle_browser)

        # Reset (if custom)
        if custom_path:
            def do_reset():
                save_current_settings()
                settings.clear_custom_icon(tool_key)
                self.icon_cache.pop(custom_path, None)
                self._refresh_tool_icon(tool_key)
                cleanup_scroll_bindings()
                dialog.destroy()
            tk.Button(content_frame, text="Reset to Default", command=do_reset,
                      bg=bg, fg=muted, font=("", 10), relief=tk.GROOVE).pack(fill=tk.X, padx=20, pady=(0, 10))

        # Status
        tk.Label(content_frame, textvariable=status_var, bg=bg, fg=accent, wraplength=560).pack(pady=(5, 20))

        # Handle window close button (X) - save settings on close
        def do_close():
            save_current_settings()
            # Cancel in-flight icon loading workers
            if browser_loaded[0] and icon_thread_pool[0]:
                display_generation[0] += 1
                icon_thread_pool[0].shutdown(wait=False)
            # Interrupt any running generation
            if current_process[0] is not None:
                interrupt_flag[0] = True
                try:
                    current_process[0].terminate()
                except Exception:
                    pass
            cleanup_scroll_bindings()
            dialog.destroy()

        dialog.protocol("WM_DELETE_WINDOW", do_close)

        # Force render
        dialog.update()
        dialog.lift()

    def _refresh_tool_icon(self, tool_key: str):
        """Refresh a tool's icon display after customization."""
        tool = self.tools_by_key.get(tool_key)
        if not tool:
            return

        icon_label = self.icon_labels.get(tool_key)
        if not icon_label:
            return

        # Get the new effective icon
        icon_path, icon_photo = self._get_effective_icon(tool)

        # Clear old cache entry if it's a custom path
        # (force reload on next access)

        if icon_photo:
            icon_label.configure(image=icon_photo, text="")
            # Store reference to prevent GC
            icon_label._photo = icon_photo
        else:
            icon_label.configure(image="", text="[?]")

    def _get_tool_usage_key(self, tool: discovery.ToolEntry) -> str:
        """Get the usage tracking key for a tool: its directory name.

        The key must stay stable across regroupings, so it is the tool's own
        directory name alone (e.g. "commit_generator"). It used to be
        "<Category>_<dirname>", but category is now a regroupable semantic label
        rather than a fixed folder, so it can no longer be part of the identity.
        The tracker merges legacy "<Category>_<dirname>" rows on read.
        """
        # script_path: /path/to/commit_generator/main.py -> commit_generator
        tool_dir = os.path.dirname(tool.script_path)
        return os.path.basename(tool_dir)

    def _format_desc_with_alias(self, tool: discovery.ToolEntry) -> str:
        """Format tool description with alias hint for CLI tools."""
        desc_text = tool.description
        if tool.claude_plugin:
            desc_text = f"{tool.description}  ->  {tool.claude_plugin}"
        elif "Icon" not in tool.tags and tool.alias:
            desc_text = f"{tool.description}  ->  {tool.alias}"
        return desc_text

    def _table_row_surface(self, parent: tk.Widget, bg: str,
                           top_line: bool = False) -> tk.Frame:
        """Return a row surface for the tools table: a *bg*-colored frame in a
        border-colored wrapper that draws the row's 1px side and bottom grid
        lines (plus the top line when *top_line* — only the table's first,
        always-visible row draws one). Rows otherwise get their top line from
        the row above, so seams stay a single pixel and the table stays closed
        under per-row grid_remove() filtering."""
        wrap = tk.Frame(parent, bg=self.theme["border"], highlightthickness=0)
        wrap.pack(fill="x", padx=TABLE_PADX)
        inner = tk.Frame(wrap, bg=bg, highlightthickness=0)
        inner.pack(fill="both", expand=True, padx=1, pady=(1 if top_line else 0, 1))
        self.tk_frames.extend((wrap, inner))
        return inner

    def _set_row_emphasis(self, card: tk.Widget, on: bool) -> None:
        """Toggle the hovered-row look across *card*'s whole subtree: swap each
        Card ttk widget to its CardHover variant (accent-tinted surface, name
        brightened + a point larger) and repaint the plain tk panel frames to
        the matching hover color. Restores exactly on off. Tag pills (their own
        colored bg) and the 1px grid separators (border bg) are left untouched."""
        panel = self.theme["panel"]
        panel_hover = self.theme.get("panel_hover", panel)
        style_map = _ROW_HOVER_STYLES if on else _ROW_HOVER_STYLES_REV
        frame_from, frame_to = (panel, panel_hover) if on else (panel_hover, panel)

        def walk(w):
            try:
                cur = str(w.cget("style"))
            except tk.TclError:
                cur = ""
            if cur in style_map:
                try:
                    w.configure(style=style_map[cur])
                except tk.TclError:
                    pass
            else:
                # Plain tk widget: repaint only panel-colored surfaces so tag
                # pills and grid lines keep their own colors.
                try:
                    if str(w.cget("bg")) == frame_from:
                        w.configure(bg=frame_to)
                except tk.TclError:
                    pass
            for child in w.winfo_children():
                walk(child)

        walk(card)

    def _bind_row_hover(self, card: tk.Widget) -> None:
        """Light a tools-table row up while it's hovered: lift it onto an
        accent-tinted surface (_set_row_emphasis) on enter, restore on leave.
        No size or text-color change — only the row background tints.

        Enter/Leave crossing events fire on *card* for its whole descendant
        subtree, so binding on the card alone covers the row; a winfo_containing
        check on leave keeps moving between the row's own child widgets from
        being mistaken for leaving."""
        state = {"on": False}

        def set_on(on: bool) -> None:
            if on != state["on"]:
                state["on"] = on
                self._set_row_emphasis(card, on)

        def pointer_inside() -> bool:
            try:
                w = card.winfo_containing(
                    card.winfo_pointerx(), card.winfo_pointery())
            except tk.TclError:
                return False
            while w is not None:
                if w is card:
                    return True
                w = getattr(w, "master", None)
            return False

        card.bind("<Enter>", lambda _e: set_on(True), add="+")
        card.bind("<Leave>", lambda _e: set_on(pointer_inside()), add="+")

    def _build_right_cells(self, container: tk.Frame, bg: str) -> Dict[str, tk.Frame]:
        """Pack the fixed-width right-hand cells into *container*, each preceded
        by a 1px vertical grid line, and return them keyed by column.

        Header and row renderers all build their columns through this so the
        table grid stays aligned. Cells fill the container's height (the
        height=24 is only a floor for the header row, whose labels are short).
        The grid line is the container itself, in the border color, showing
        through a 1px gap left of each cell: one frame per line cost about 320
        widgets in a 50-row window. Row hover repaints only panel-colored
        frames, so it leaves the container alone.
        """
        container.configure(bg=self.theme["border"])
        cells: Dict[str, tk.Frame] = {}
        for col_key, _ in RIGHT_COLS:
            width = self._col_widths[col_key]
            cell_bg = _DEBUG_CELL_COLORS[col_key] if DEBUG_LAYOUT else bg
            cell = tk.Frame(container, width=width, height=24, bg=cell_bg,
                            highlightthickness=0)
            cell.pack(side="left", fill="y", padx=(1, 0))
            cell.pack_propagate(False)
            self.tk_frames.append(cell)
            cells[col_key] = cell
        return cells

    def _render_tag_pills(self, name_row, tags) -> None:
        """Render tag badges as filled pills on a card row."""
        t = self.theme
        colors = {"GUI": t["tag_gui"], "CLI": t["tag_cli"], "Icon": t["tag_icon"]}
        for tag in tags:
            lbl = tk.Label(name_row, text=f" {tag} ", font=("", 8, "bold"),
                           fg=t["panel"], bg=colors.get(tag, t["tag_cli"]),
                           padx=3, pady=0)
            lbl.pack(side="left", padx=(8, 0))
            self.tk_widgets.append(lbl)

    def _render_name_line(self, row: ttk.Frame, info_frame: ttk.Frame, name: str,
                          tags, domain: str = "") -> None:
        """A row's first line: the name, its tag pills and the dim domain.

        The line cannot wrap. _position_window widens the window for the
        longest one; in a narrower window the domain is cut first, then the
        pills, and the name last.
        """
        name_row = ttk.Frame(info_frame, style="Card.TFrame")
        name_row.pack(anchor="w", fill="x")
        ttk.Label(name_row, text=name, style="CardToolName.TLabel").pack(side="left")
        self._render_tag_pills(name_row, tags)
        if domain:
            ttk.Label(name_row, text=f"· {domain}", style="CardMuted.TLabel").pack(
                side="left", padx=(8, 0))
        self._name_rows.append((row, info_frame, name_row))

    def _render_tool_row(self, tool: discovery.ToolEntry, parent_frame: ttk.Frame, indent: int = 0) -> None:
        """Render a single tool row of the tools table. *indent* adds extra
        left padding inside the row (child rows of a group) — the row itself
        always spans the full table width so the table edges stay straight."""
        t = self.theme
        panel_bg = "#333333" if DEBUG_LAYOUT else t["panel"]
        card = self._table_row_surface(parent_frame, panel_bg)

        key = f"{tool.category}_{tool.name}"

        # Right side columns container — a child of the card (not the padded
        # tool_row) so the 1px column grid lines span the full row height.
        # Packed first (side right) so it claims space before the info area.
        right_cols = tk.Frame(card, bg="#ff0000" if DEBUG_LAYOUT else panel_bg,
                              highlightthickness=0)
        right_cols.pack(side="right", fill="y")
        self.tk_frames.append(right_cols)
        cells = self._build_right_cells(right_cols, panel_bg)

        tool_row = ttk.Frame(card, padding=(10 + indent, 6, 10, 6), style="Card.TFrame")
        tool_row.pack(side="left", fill="both", expand=True)
        self._bind_row_hover(card)

        # Left side: Checkbox
        var = tk.BooleanVar(value=install.is_installed(tool))
        self.check_vars[key] = var
        var.trace_add("write", self._on_checkbox_changed)
        # Per-key trace so we know which install checkbox toggled — drives the
        # Install → Skill auto-check behavior. Has to come after self.skill_vars[key]
        # is potentially set below, so we register it at the end of the row.
        cb = ttk.Checkbutton(tool_row, variable=var, style="Card.TCheckbutton")
        cb.pack(side="left", padx=(0, 10))

        # Middle: Name and Description (takes remaining space)
        info_frame = ttk.Frame(tool_row, style="Card.TFrame")
        info_frame.pack(side="left", fill="both", expand=True)

        # Uses column
        uses_frame = cells["uses"]
        usage_key = self._get_tool_usage_key(tool)
        usage_count = self.usage_counts.get(usage_key, 0)
        usage_text = str(usage_count) if usage_count > 0 else ""
        uses_label = ttk.Label(uses_frame, text=usage_text, style="CardMuted.TLabel", anchor="center")
        uses_label.pack(expand=True, fill="both")

        # Status column
        status_label = ttk.Label(cells["status"], text="", style="Card.TLabel", anchor="center")
        status_label.pack(expand=True, fill="both")
        self.status_labels[key] = status_label

        # Skill column. Only renders a checkbox for tools that advertise a
        # skill_name; otherwise the cell stays empty so column widths align
        # across all rows.
        skill_frame = cells["skill"]
        if tool.skill_name:
            skill_var = tk.BooleanVar(value=self._skill_present(tool))
            self.skill_vars[key] = skill_var
            self.skill_was[key] = skill_var.get()
            skill_var.trace_add("write", self._on_checkbox_changed)
            skill_var.trace_add("write", lambda *_a, k=key: self._on_skill_var_changed(k))
            skill_cb = ttk.Checkbutton(skill_frame, variable=skill_var, style="Card.TCheckbutton")
            skill_cb.pack(expand=True)
            # Wire Install → Skill auto-check (only once skill_var exists).
            var.trace_add("write", lambda *_a, k=key: self._on_install_var_changed(k))

        self._build_mcp_cell(cells["mcp"], tool, key, var)
        self._build_hook_cell(cells["hook"], tool, key, var)

        # Icon column
        icon_frame = cells["icon"]
        _, icon_photo = self._get_effective_icon(tool)
        if icon_photo:
            icon_label = ttk.Label(icon_frame, image=icon_photo, cursor="hand2", style="Card.TLabel")
        else:
            icon_label = ttk.Label(icon_frame, text="[?]", style="CardMuted.TLabel", cursor="hand2")
        icon_label.pack(expand=True)
        icon_label.bind("<Button-1>", lambda e, k=key: self._show_icon_dialog(k))
        self.icon_labels[key] = icon_label

        # Auto-Start checkbox
        autostart_frame = cells["autostart"]
        if "Icon" in tool.tags or tool.cron_schedule:
            autostart_default = (
                autostart.is_autostart_enabled(tool)
                if install.is_installed(tool)
                else tool.default_autostart
            )
            autostart_var = tk.BooleanVar(value=autostart_default)
            self.autostart_vars[key] = autostart_var
            autostart_var.trace_add("write", self._on_checkbox_changed)
            # A tool with conditions gets the checkbox and a ⚙ side by side;
            # without them the checkbox stays centred as before.
            if tool.autostart_conditions:
                holder = ttk.Frame(autostart_frame, style="Card.TFrame")
                holder.pack(expand=True)
                autostart_cb = ttk.Checkbutton(holder, variable=autostart_var, style="Card.TCheckbutton")
                autostart_cb.pack(side="left")
                gear = ttk.Label(holder, text="\u2699", cursor="hand2", style="CardMuted.TLabel")
                gear.pack(side="left", padx=(2, 0))
                gear.bind("<Button-1>",
                          lambda _e, k=key: self._show_autostart_conditions_dialog(k))
                self.autostart_gears[key] = gear
                self._refresh_autostart_gear(key)
            else:
                autostart_cb = ttk.Checkbutton(autostart_frame, variable=autostart_var, style="Card.TCheckbutton")
                autostart_cb.pack(expand=True)

        # Name row with tag badges and the optional domain (e.g. "youtube")
        self._render_name_line(tool_row, info_frame, tool.name, tool.tags, tool.domain)

        # Description with alias hint and usage count
        desc_text = self._format_desc_with_alias(tool)
        desc_label = ttk.Label(info_frame, text=desc_text, style="CardMuted.TLabel", font=("", 9))
        desc_label.pack(anchor="w", fill="x")
        self._desc_labels.append(desc_label)
        # Dynamic wraplength based on available width
        def update_wrap(event, lbl=desc_label):
            if not self._wrap_held:
                lbl.configure(wraplength=max(100, event.width - 10))
        info_frame.bind("<Configure>", update_wrap)

    def _render_tool_group(self, group: discovery.ToolGroup, current_row: int) -> int:
        """Render a tool group (parent + expandable children). Returns next row number."""
        parent = group.parent
        children = group.children

        if not children:
            # Single tool - render normally
            container = ttk.Frame(self.scrollable_frame)
            container.grid(row=current_row, column=0, sticky="ew")
            self._render_tool_row(parent, container)
            self.tool_group_data.append({
                # Band label — must match the key used for category_widgets so
                # search show/hide targets the right header.
                'category': discovery._group_label(parent),
                'always_frames': [container],
                'expand_frame': None,
                'expand_key': None,
                'tools': [parent],
            })
            return current_row + 1

        # Group with children - render expandable
        group_key = f"{parent.category}_{parent.script_path}"

        # Check if any child is installed (for auto-expand)
        any_child_installed = any(install.is_installed(c) for c in children)
        parent_installed = install.is_installed(parent)

        # Expand by default only if a subtool is installed
        expand_var = tk.BooleanVar(value=any_child_installed)
        self.expand_vars[group_key] = expand_var

        # Parent row container
        parent_container = ttk.Frame(self.scrollable_frame)
        parent_container.grid(row=current_row, column=0, sticky="ew")

        # Parent row rendered on the shared table surface (matches _render_tool_row)
        t = self.theme
        panel_bg = t["panel"]
        card = self._table_row_surface(parent_container, panel_bg)

        # Right side columns — child of the card so grid lines span full height
        right_cols = tk.Frame(card, bg=panel_bg, highlightthickness=0)
        right_cols.pack(side="right", fill="y")
        self.tk_frames.append(right_cols)
        cells = self._build_right_cells(right_cols, panel_bg)

        parent_row = ttk.Frame(card, padding=(10, 6, 10, 6), style="Card.TFrame")
        parent_row.pack(side="left", fill="both", expand=True)
        self._bind_row_hover(card)

        key = f"{parent.category}_{parent.name}"

        # Left side: Expand toggle + Checkbox
        expand_icon = ttk.Label(parent_row, text="▼" if expand_var.get() else "▶",
                                font=("", 10), cursor="hand2", width=2, style="Card.TLabel")
        expand_icon.pack(side="left")

        var = tk.BooleanVar(value=parent_installed)
        self.check_vars[key] = var
        var.trace_add("write", self._on_checkbox_changed)
        cb = ttk.Checkbutton(parent_row, variable=var, style="Card.TCheckbutton")
        cb.pack(side="left", padx=(0, 10))

        # Middle: Name and Description (takes remaining space)
        info_frame = ttk.Frame(parent_row, style="Card.TFrame")
        info_frame.pack(side="left", fill="both", expand=True)

        # Uses column
        usage_key = self._get_tool_usage_key(parent)
        usage_count = self.usage_counts.get(usage_key, 0)
        usage_text = str(usage_count) if usage_count > 0 else ""
        uses_label = ttk.Label(cells["uses"], text=usage_text, style="CardMuted.TLabel", anchor="center")
        uses_label.pack(expand=True, fill="both")

        # Status column
        status_label = ttk.Label(cells["status"], text="", style="Card.TLabel", anchor="center")
        status_label.pack(expand=True, fill="both")
        self.status_labels[key] = status_label

        # Skill column. Only renders a checkbox for parents that advertise a
        # skill_name; otherwise the cell stays empty.
        skill_frame = cells["skill"]
        if parent.skill_name:
            skill_var = tk.BooleanVar(value=self._skill_present(parent))
            self.skill_vars[key] = skill_var
            self.skill_was[key] = skill_var.get()
            skill_var.trace_add("write", self._on_checkbox_changed)
            skill_var.trace_add("write", lambda *_a, k=key: self._on_skill_var_changed(k))
            skill_cb = ttk.Checkbutton(skill_frame, variable=skill_var, style="Card.TCheckbutton")
            skill_cb.pack(expand=True)
            var.trace_add("write", lambda *_a, k=key: self._on_install_var_changed(k))

        self._build_mcp_cell(cells["mcp"], parent, key, var)
        self._build_hook_cell(cells["hook"], parent, key, var)

        # Icon column
        icon_frame = cells["icon"]
        _, icon_photo = self._get_effective_icon(parent)
        if icon_photo:
            icon_label = ttk.Label(icon_frame, image=icon_photo, cursor="hand2", style="Card.TLabel")
        else:
            icon_label = ttk.Label(icon_frame, text="[?]", style="CardMuted.TLabel", cursor="hand2")
        icon_label.pack(expand=True)
        icon_label.bind("<Button-1>", lambda e, k=key: self._show_icon_dialog(k))
        self.icon_labels[key] = icon_label

        # Auto-Start checkbox
        autostart_frame = cells["autostart"]
        if "Icon" in parent.tags or parent.cron_schedule:
            autostart_default = (
                autostart.is_autostart_enabled(parent)
                if install.is_installed(parent)
                else parent.default_autostart
            )
            autostart_var = tk.BooleanVar(value=autostart_default)
            self.autostart_vars[key] = autostart_var
            autostart_var.trace_add("write", self._on_checkbox_changed)
            # A tool with conditions gets the checkbox and a ⚙ side by side;
            # without them the checkbox stays centred as before.
            if parent.autostart_conditions:
                holder = ttk.Frame(autostart_frame, style="Card.TFrame")
                holder.pack(expand=True)
                autostart_cb = ttk.Checkbutton(holder, variable=autostart_var, style="Card.TCheckbutton")
                autostart_cb.pack(side="left")
                gear = ttk.Label(holder, text="\u2699", cursor="hand2", style="CardMuted.TLabel")
                gear.pack(side="left", padx=(2, 0))
                gear.bind("<Button-1>",
                          lambda _e, k=key: self._show_autostart_conditions_dialog(k))
                self.autostart_gears[key] = gear
                self._refresh_autostart_gear(key)
            else:
                autostart_cb = ttk.Checkbutton(autostart_frame, variable=autostart_var, style="Card.TCheckbutton")
                autostart_cb.pack(expand=True)

        self._render_name_line(parent_row, info_frame, parent.name, parent.tags)

        # Description with alias hint
        desc_text = self._format_desc_with_alias(parent)
        desc_label = ttk.Label(info_frame, text=desc_text, style="CardMuted.TLabel", font=("", 9))
        desc_label.pack(anchor="w", fill="x")
        self._desc_labels.append(desc_label)
        # Dynamic wraplength based on available width
        def update_wrap(event, lbl=desc_label):
            if not self._wrap_held:
                lbl.configure(wraplength=max(100, event.width - 10))
        info_frame.bind("<Configure>", update_wrap)

        current_row += 1

        # Children container (collapsible)
        children_frame = ttk.Frame(self.scrollable_frame)
        children_frame.grid(row=current_row, column=0, sticky="ew")
        self.children_frames[group_key] = children_frame

        for child in children:
            self._render_tool_row(child, children_frame, indent=25)

        # Show/hide based on initial state
        if not expand_var.get():
            children_frame.grid_remove()

        # Toggle function
        def toggle_expand():
            expand_var.set(not expand_var.get())
            if expand_var.get():
                expand_icon.config(text="▼")
                children_frame.grid()
            else:
                expand_icon.config(text="▶")
                children_frame.grid_remove()
            # Update scroll region
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))

        expand_icon.bind("<Button-1>", lambda e: toggle_expand())

        self.tool_group_data.append({
            # Band label (see single-tool branch above).
            'category': discovery._group_label(parent),
            'always_frames': [parent_container],
            'expand_frame': children_frame,
            'expand_key': group_key,
            'tools': [parent] + children,
        })

        return current_row + 1

    def _update_status_labels(self):
        for tool in self.tools:
            key = f"{tool.category}_{tool.name}"
            label = self.status_labels.get(key)
            if label:
                skill_stale = bool(tool.skill_name) and tool.skill_status == "stale"
                if install.is_installed(tool):
                    if install.needs_update(tool) and skill_stale:
                        label.config(text="⟳ Update + skill", foreground="orange")
                    elif skill_stale:
                        label.config(text="⟳ Skill update", foreground="orange")
                    elif install.needs_update(tool):
                        label.config(text="⟳ Needs Update", foreground="orange")
                    else:
                        label.config(text="✓ Installed", foreground=self.theme["success"])
                else:
                    label.config(text="✗ Not installed", foreground=self.theme["muted"])
        self._refresh_update_btn()

    def _stale_items(self) -> list:
        """Itemise the local shortcut updates that are pending, with a human-readable
        reason and a 'since' timestamp where one can be derived. Drives both the badge
        count and the hover tooltip. Purely local — never reflects pip/PyPI state.

        Each item: {"name", "detail", "since": datetime | None}.
        """
        import datetime

        def mtime(path):
            try:
                return datetime.datetime.fromtimestamp(os.path.getmtime(path))
            except OSError:
                return None

        items: list = []
        # Orphaned .desktop shortcuts — the tool directory is gone.
        for o in self.orphan_desktops:
            items.append({"name": o.name,
                          "detail": f"orphaned shortcut — tool dir missing ({o.tool_path})",
                          "since": mtime(o.path)})
        # Orphaned aliases — the script they point at is gone.
        for o in self.orphan_aliases:
            items.append({"name": o.name,
                          "detail": f"orphaned alias → missing {o.script_path}",
                          "since": mtime(state.ALIASES_FILE)})
        # Installed tools whose shortcut drifted from advertised metadata.
        for t in self.tools:
            if not (install.is_installed(t) and install.needs_update(t)):
                continue
            if "Icon" in t.tags:
                detail = "shortcut path changed (tool moved/renamed)"
                since = mtime(os.path.join(state.APPS_DIR, t.desktop_file))
            else:
                old = install._find_alias_for_script(t.script_path)
                detail = f"alias renamed: '{old}' → '{t.alias}'"
                since = mtime(state.ALIASES_FILE)
            items.append({"name": t.name, "detail": detail, "since": since})
        return items

    def _refresh_update_btn(self):
        """Recompute the pending-update set and push (pending?, count) into the badge.

        The count is the stale shortcuts plus the newer versions the last upgrade
        check found. The visual is owned by the closure _build_update_btn
        installed; the shortcut list is cached in self._stale_cache for the hover
        tooltip and the startup reconciliation.
        """
        fn = getattr(self, "_update_state_fn", None)
        if fn is None:
            return
        self._stale_cache = self._stale_items()
        n = len(self._stale_cache) + len(self._upgrade_items)
        fn(n > 0, n)

    def _build_update_btn(self, parent):
        """Update indicator: a colour pill carrying the pending count (stale
        shortcuts plus newer versions) beside neutral 'updates pending' text,
        falling back to a muted '✓ Up to date' when nothing is pending. Hovering
        reveals a tooltip listing what is pending, or what 'Up to date' covers;
        clicking anywhere runs the local shortcut refresh and checks for new
        versions online at once. Greys out and ignores
        clicks while a bulk op is running (see _set_update_enabled). Installs the
        self._update_state_fn(stale, n) closure that _refresh_update_btn drives."""
        t = self.theme
        self._update_tip = None
        self._update_tip_show_after = None
        self._update_tip_hide_after = None
        self._update_enabled = True

        frame = tk.Frame(parent, bg=t["bg"])
        frame.pack(side="left", padx=5)
        pill = tk.Label(frame, bg=t["category"], fg=t["bg"], font=("", 9, "bold"),
                        padx=7, pady=1)
        label = tk.Label(frame, bg=t["bg"], fg=t["fg"], font=("", 10))
        self._update_frame, self._update_pill, self._update_label = frame, pill, label
        rest_fg = {"v": t["fg"]}

        def apply(stale, n):
            pill.pack_forget()
            label.pack_forget()
            if stale:
                pill.configure(text=str(n))
                pill.pack(side="left")
                label.configure(text="  updates pending", fg=t["fg"])
                rest_fg["v"] = t["fg"]
            else:
                text = "checking versions…" if self._versions_checking else "✓ Up to date"
                label.configure(text=text, fg=t["muted"])
                rest_fg["v"] = t["muted"]
                self._hide_update_tip()
            label.pack(side="left")

        def on_click(_e):
            if self._update_enabled:
                self._update_all()
                self._start_upgrade_check(force=True)

        def on_enter(_e):
            if not self._update_enabled:
                return
            label.configure(fg=t["accent"])
            self._cancel_tip_hide()
            if self._update_tip is None:
                self._cancel_tip_show()
                self._update_tip_show_after = self.root.after(
                    350, lambda: self._show_update_tip(frame))

        def on_leave(_e):
            if not self._update_enabled:
                return
            label.configure(fg=rest_fg["v"])
            self._cancel_tip_show()
            self._update_tip_hide_after = self.root.after(140, self._destroy_update_tip)

        for w in (frame, pill, label):
            w.configure(cursor="hand2")
            w.bind("<Button-1>", on_click)
            w.bind("<Enter>", on_enter)
            w.bind("<Leave>", on_leave)
        self._update_state_fn = apply

    def _set_update_enabled(self, enabled: bool):
        """Grey out / restore the update badge alongside the ttk action buttons.

        While disabled the badge ignores clicks and drops its hover affordances; on
        re-enable the correct colours are restored via _refresh_update_btn (the finish
        handlers also refresh status just before re-enabling)."""
        self._update_enabled = enabled
        frame = getattr(self, "_update_frame", None)
        pill = getattr(self, "_update_pill", None)
        label = getattr(self, "_update_label", None)
        cursor = "hand2" if enabled else "arrow"
        for w in (frame, pill, label):
            if w is not None:
                try:
                    w.configure(cursor=cursor)
                except tk.TclError:
                    pass
        if enabled:
            self._refresh_update_btn()
        else:
            self._hide_update_tip()
            t = self.theme
            try:
                if pill is not None:
                    pill.configure(bg=t["muted"], fg=t["bg"])
                if label is not None:
                    label.configure(fg=t["muted"])
            except tk.TclError:
                pass

    # ---- Hover tooltip for the update badge ------------------------------------

    @staticmethod
    def _since_str(dt) -> str:
        """Format a datetime as a relative '3 days ago (Jun 04)' string."""
        import datetime
        secs = (datetime.datetime.now() - dt).total_seconds()
        date = dt.strftime("%b %d")
        if secs < 300:
            return f"just now ({date})"
        if secs < 3600:
            return f"{int(secs // 60)}m ago ({date})"
        if secs < 86400:
            return f"{int(secs // 3600)}h ago ({date})"
        days = int(secs // 86400)
        return f"{days} day{'s' if days != 1 else ''} ago ({date})"

    def _cancel_tip_show(self):
        aid = getattr(self, "_update_tip_show_after", None)
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
            self._update_tip_show_after = None

    def _cancel_tip_hide(self):
        aid = getattr(self, "_update_tip_hide_after", None)
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
            self._update_tip_hide_after = None

    def _destroy_update_tip(self):
        self._update_tip_hide_after = None
        tip = getattr(self, "_update_tip", None)
        if tip is not None:
            try:
                tip.destroy()
            except Exception:
                pass
            self._update_tip = None

    def _hide_update_tip(self):
        """Cancel any pending show and tear down the tooltip immediately."""
        self._cancel_tip_show()
        self._cancel_tip_hide()
        self._destroy_update_tip()

    def _show_update_tip(self, anchor):
        """Pop a borderless tooltip above the badge listing each pending update,
        or saying what 'Up to date' covers when nothing is pending."""
        self._update_tip_show_after = None
        if not anchor.winfo_exists():
            return
        items = getattr(self, "_stale_cache", None) or []
        versions = self._upgrade_items
        self._destroy_update_tip()
        t = self.theme
        tip = tk.Toplevel(self.root)
        tip.wm_overrideredirect(True)
        try:
            tip.attributes("-type", "tooltip")  # WM hint (X11); ignored elsewhere
        except tk.TclError:
            pass
        tip.configure(bg=t["muted"])  # 1px border via padded inner frame
        inner = tk.Frame(tip, bg=t["log_bg"])
        inner.pack(padx=1, pady=1)

        if not items and not versions:
            tk.Label(inner, text="✓ Up to date", bg=t["log_bg"],
                     fg=t["success"], font=("", 10, "bold"), anchor="w",
                     justify="left").pack(fill="x", padx=10, pady=(8, 5))
            tk.Label(inner, text="Shortcuts: every installed tool's shortcut or alias matches "
                                 "what the tool advertises, and no shortcut points at a "
                                 "removed tool.\n"
                                 f"Versions: {self._versions_status()}",
                     bg=t["log_bg"], fg=t["log_fg"], font=("", 9), anchor="w",
                     justify="left", wraplength=340).pack(fill="x", padx=12, pady=(0, 4))
            tk.Label(inner, text="click to check again (versions go online)", bg=t["log_bg"],
                     fg=t["accent"], font=("", 8, "italic"), anchor="w").pack(
                         fill="x", padx=10, pady=(2, 8))
        else:
            self._fill_stale_tip(inner, items, versions)

        tip.update_idletasks()
        x = anchor.winfo_rootx()
        y = anchor.winfo_rooty() - tip.winfo_height() - 6
        if y < 0:  # not enough room above — drop below instead
            y = anchor.winfo_rooty() + anchor.winfo_height() + 6
        sw = self.root.winfo_screenwidth()
        if x + tip.winfo_width() > sw:
            x = max(0, sw - tip.winfo_width() - 4)
        tip.wm_geometry(f"+{x}+{y}")
        self._update_tip = tip

    def _versions_status(self) -> str:
        """The tooltip's line on new versions when none is pending."""
        if self._versions_checking:
            return "checking online now…"
        import datetime
        last = upgrade.last_checked()
        when = (f"Last checked online {self._since_str(datetime.datetime.fromtimestamp(last))}."
                if last else "Not checked online yet.")
        blocker = upgrade.kit_blocker()
        text = ("nothing newer for the installer and the tool repos it cloned." if blocker
                else "nothing newer for the installer, the tool repos it cloned and "
                     "cli-tools-kit.") + f" {when}"
        if blocker:
            text += f" The kit is not checked: {blocker}."
        return text + " Checkouts pinned by path are not checked."

    def _fill_stale_tip(self, inner, items, versions=()):
        """The badge tooltip's body when updates are pending: one line per item,
        stale shortcuts first, then newer versions."""
        t = self.theme
        n = len(items) + len(versions)
        tk.Label(inner, text=f"⚠ {n} update{'s' if n != 1 else ''} pending",
                 bg=t["log_bg"], fg=t["category"], font=("", 10, "bold"),
                 anchor="w", justify="left").pack(fill="x", padx=10, pady=(8, 5))

        lines = []
        for it in items:
            since = it.get("since")
            ago = self._since_str(since) if since else "since unknown"
            lines.append((it["name"], f"{it['detail']}   ·   {ago}"))
        for item in versions:
            change = (f"new version {item.detail}" if item.kind == "kit"
                      else f"{item.detail} behind its remote")
            detail = "\n".join([f"{change}   ·   upgrade from the bar at the top",
                                *item.change_lines(5)])
            lines.append((item.name, detail))
        MAX = 12
        for name, detail in lines[:MAX]:
            tk.Label(inner, text=f"•  {name}", bg=t["log_bg"], fg=t["log_fg"],
                     font=("", 9, "bold"), anchor="w", justify="left").pack(fill="x", padx=12)
            tk.Label(inner, text=detail, bg=t["log_bg"],
                     fg=t["muted"], font=("", 8), anchor="w",
                     justify="left").pack(fill="x", padx=24, pady=(0, 4))
        if n > MAX:
            tk.Label(inner, text=f"…and {n - MAX} more", bg=t["log_bg"], fg=t["muted"],
                     font=("", 8, "italic"), anchor="w").pack(fill="x", padx=12, pady=(0, 4))
        tk.Label(inner, text="click to refresh shortcuts and check versions online",
                 bg=t["log_bg"], fg=t["accent"], font=("", 8, "italic"), anchor="w").pack(
                     fill="x", padx=10, pady=(2, 8))

    def _attach_tooltip(self, widget, text: str, delay: int = 500):
        """Attach a simple static-text hover tooltip to any widget.

        Self-contained per widget (own closure state), with the same show/hide debounce
        as the badge tooltip. Timers/Toplevel are guarded so a rebuild that destroys the
        widget mid-hover can't raise; the stray Toplevel (a root child) is swept by
        _rebuild_ui along with everything else."""
        state = {"tip": None, "show": None, "hide": None}

        def cancel(key):
            if state[key] is not None:
                try:
                    self.root.after_cancel(state[key])
                except Exception:
                    pass
                state[key] = None

        def destroy():
            state["hide"] = None
            if state["tip"] is not None:
                try:
                    state["tip"].destroy()
                except Exception:
                    pass
                state["tip"] = None

        def show():
            state["show"] = None
            if not widget.winfo_exists() or state["tip"] is not None:
                return
            t = self.theme
            tip = tk.Toplevel(self.root)
            tip.wm_overrideredirect(True)
            try:
                tip.attributes("-type", "tooltip")  # WM hint (X11); ignored elsewhere
            except tk.TclError:
                pass
            tip.configure(bg=t["muted"])  # 1px border via padded inner label
            tk.Label(tip, text=text, bg=t["log_bg"], fg=t["log_fg"], font=("", 9),
                     justify="left", anchor="w", wraplength=340,
                     padx=10, pady=7).pack(padx=1, pady=1)
            tip.update_idletasks()
            x = widget.winfo_rootx()
            y = widget.winfo_rooty() - tip.winfo_height() - 6
            if y < 0:  # not enough room above — drop below
                y = widget.winfo_rooty() + widget.winfo_height() + 6
            sw = self.root.winfo_screenwidth()
            if x + tip.winfo_width() > sw:
                x = max(0, sw - tip.winfo_width() - 4)
            tip.wm_geometry(f"+{x}+{y}")
            state["tip"] = tip

        def on_enter(_e):
            cancel("hide")
            if state["tip"] is None:
                cancel("show")
                state["show"] = self.root.after(delay, show)

        def on_leave(_e):
            cancel("show")
            state["hide"] = self.root.after(120, destroy)

        widget.bind("<Enter>", on_enter, add="+")
        widget.bind("<Leave>", on_leave, add="+")

    def _on_install_var_changed(self, key: str) -> None:
        """Auto-sync the Skill checkbox to the Install checkbox state.

        - Install false → true: set Skill true (only if tool advertises a skill)
        - Install true → false: set Skill false (can't keep a skill installed
          when its tool isn't)
        User can still uncheck Skill independently after that.
        """
        skill_var = self.skill_vars.get(key)
        if skill_var is None:
            return  # Tool doesn't advertise a skill
        install_var = self.check_vars.get(key)
        if install_var is None:
            return
        # Guard against recursion when this handler triggers another trace.
        if getattr(self, "_suppress_skill_sync", False):
            return
        self._suppress_skill_sync = True
        try:
            if install_var.get() and not skill_var.get():
                skill_var.set(True)
            elif not install_var.get() and skill_var.get():
                skill_var.set(False)
        finally:
            self._suppress_skill_sync = False

    def _on_skill_var_changed(self, key: str) -> None:
        """Enforce: Skill cannot be checked while Install is unchecked.

        If the user manually checks Skill on an uninstalled tool, revert it.
        Otherwise allow independent toggling.
        """
        if getattr(self, "_suppress_skill_sync", False):
            return
        skill_var = self.skill_vars.get(key)
        install_var = self.check_vars.get(key)
        if skill_var is None or install_var is None:
            return
        if skill_var.get() and not install_var.get():
            self._suppress_skill_sync = True
            try:
                skill_var.set(False)
            finally:
                self._suppress_skill_sync = False
            self.root.bell()  # audible cue that the toggle was refused

    def _targets(self):
        """(skill targets, MCP targets) whose harness this host has, read once per build.

        Skills use the built-in Claude Code and opencode targets: a wrapper's
        ``run(skill_targets=...)`` applies on the text screen only. MCP
        servers use the wrapper's
        ``run(mcp_targets=...)``, else the built-in ones.
        """
        if self._harnesses is None:
            from . import mcp_servers, tui_installer
            skill = tui_installer.default_targets()
            self._harnesses = (tui_installer.present(skill) or skill, mcp_servers.present())
        return self._harnesses

    def _skill_present(self, tool: discovery.ToolEntry) -> bool:
        """The Skill box starts ticked when any harness has the skill."""
        for target in self._targets()[0]:
            try:
                if target.installed(tool):
                    return True
            except Exception:
                continue
        return False

    def _build_mcp_cell(self, frame, tool: discovery.ToolEntry, key: str,
                        install_var: "tk.BooleanVar") -> None:
        """The MCP checkbox, for a tool that advertises an MCP server; else empty.

        The box starts ticked when any harness has the server. Unlike Skill,
        ticking Install does not tick MCP: a registered server starts with
        every session of its harness. Like Skill, MCP needs Install, and
        unticking Install unticks MCP. Without a harness on the host the box
        is greyed out.
        """
        if not (tool.mcp_name and tool.mcp_command):
            return
        from . import mcp_servers
        harnesses = self._targets()[1]
        mcp_var = tk.BooleanVar(value=bool(mcp_servers.registered_with(
            tool.mcp_name, harnesses, tool.mcp_command)))
        self.mcp_vars[key] = mcp_var
        self.mcp_was[key] = mcp_var.get()
        mcp_var.trace_add("write", self._on_checkbox_changed)
        mcp_var.trace_add("write", lambda *_a, k=key: self._on_mcp_var_changed(k))
        box = ttk.Checkbutton(frame, variable=mcp_var, style="Card.TCheckbutton")
        if not harnesses:
            box.state(["disabled"])
        box.pack(expand=True)
        install_var.trace_add("write", lambda *_a, k=key: self._on_install_var_changed_mcp(k))

    def _on_install_var_changed_mcp(self, key: str) -> None:
        """Install true → false: set MCP false; nothing happens on the way up."""
        mcp_var = self.mcp_vars.get(key)
        install_var = self.check_vars.get(key)
        if mcp_var is not None and install_var is not None and not install_var.get():
            mcp_var.set(False)

    def _on_mcp_var_changed(self, key: str) -> None:
        """Enforce: MCP cannot be checked while Install is unchecked."""
        mcp_var = self.mcp_vars.get(key)
        install_var = self.check_vars.get(key)
        if mcp_var is None or install_var is None:
            return
        if mcp_var.get() and not install_var.get():
            mcp_var.set(False)
            self.root.bell()  # audible cue that the toggle was refused

    def _hook_targets(self):
        """The hook targets this host has (the wrapper's ``run(hook_targets=...)``,
        else the built-in Claude Code one), read once per build."""
        if self._hook_harnesses is None:
            from . import claude_hooks
            self._hook_harnesses = claude_hooks.present()
        return self._hook_harnesses

    def _build_hook_cell(self, frame, tool: discovery.ToolEntry, key: str,
                         install_var: "tk.BooleanVar") -> None:
        """The Hook checkbox, for a tool that advertises Claude Code hooks; else empty.

        Works like the MCP box: it starts ticked when a harness has a hook the
        installer wrote for this tool, Install does not tick it, and unticking
        Install unticks it. The tooltip lists the commands the hooks run.
        """
        if not tool.claude_hooks:
            return
        from . import claude_hooks
        harnesses = self._hook_targets()
        hook_var = tk.BooleanVar(value=bool(claude_hooks.installed_with(tool.name, harnesses)))
        self.hook_vars[key] = hook_var
        self.hook_was[key] = hook_var.get()
        hook_var.trace_add("write", self._on_checkbox_changed)
        hook_var.trace_add("write", lambda *_a, k=key: self._on_hook_var_changed(k))
        box = ttk.Checkbutton(frame, variable=hook_var, style="Card.TCheckbutton")
        if not harnesses:
            box.state(["disabled"])
        box.pack(expand=True)
        self._attach_tooltip(box, "Claude Code runs:\n" + "\n".join(
            spec.label() for spec in tool.claude_hooks))
        install_var.trace_add("write", lambda *_a, k=key: self._on_install_var_changed_hook(k))

    def _on_install_var_changed_hook(self, key: str) -> None:
        """Install true → false: set Hook false; nothing happens on the way up."""
        hook_var = self.hook_vars.get(key)
        install_var = self.check_vars.get(key)
        if hook_var is not None and install_var is not None and not install_var.get():
            hook_var.set(False)

    def _on_hook_var_changed(self, key: str) -> None:
        """Enforce: Hook cannot be checked while Install is unchecked."""
        hook_var = self.hook_vars.get(key)
        install_var = self.check_vars.get(key)
        if hook_var is None or install_var is None:
            return
        if hook_var.get() and not install_var.get():
            hook_var.set(False)
            self.root.bell()

    def _on_checkbox_changed(self, *_args):
        """Highlight Apply Changes button when any checkbox is toggled."""
        if not self._apply_highlighted:
            self._apply_highlighted = True
            t = self.theme
            self.style.configure(
                "Accent.TButton",
                font=("", 10, "bold"),
                foreground=t["bg"],
                background=t["accent"],
            )
            self.style.map(
                "Accent.TButton",
                background=[("active", t["accent"])],
                foreground=[("active", t["bg"])],
            )
            self._apply_btn.configure(text="\u25b6 Apply Changes")

    def _unhighlight_apply_btn(self):
        """Reset Apply Changes button to default style."""
        self._apply_highlighted = False
        self.style.configure("Accent.TButton", font=("", 10, "bold"))
        self.style.map("Accent.TButton", background=[], foreground=[])
        self._apply_btn.configure(text="Apply Changes")

    def _select_all(self):
        # A listed repo that is not installed is cloned and run only when its own box is ticked.
        listed = {f"{t.category}_{t.name}" for t in self.tools if t.source_repo}
        for key, var in self.check_vars.items():
            if key not in listed:
                var.set(True)

    def _select_none(self):
        for var in self.check_vars.values(): var.set(False)

    def _clear_search(self):
        """Clear search entry and reset filter."""
        self.search_var.set("")
        self.search_entry.focus_set()

    @staticmethod
    def _fuzzy_match(query: str, text: str) -> bool:
        """Check if query fuzzy-matches text. All query words must match as substrings or subsequences."""
        query = query.lower()
        text = text.lower()
        if not query:
            return True
        for word in query.split():
            # Try substring first
            if word in text:
                continue
            # Fall back to subsequence matching
            qi = 0
            for ch in text:
                if qi < len(word) and ch == word[qi]:
                    qi += 1
            if qi < len(word):
                return False
        return True

    def _column_sort_value(self, tool: discovery.ToolEntry, col: str,
                           custom_icons: Dict[str, str]):
        """Return the sortable value of *tool* for column *col*."""
        key = f"{tool.category}_{tool.name}"
        if col == "tool":
            return tool.name.casefold()
        if col == "uses":
            return self.usage_counts.get(self._get_tool_usage_key(tool), 0)
        if col == "status":
            skill_stale = bool(tool.skill_name) and tool.skill_status == "stale"
            if install.is_installed(tool):
                if install.needs_update(tool) and skill_stale:
                    return 4
                if install.needs_update(tool):
                    return 3
                if skill_stale:
                    return 2
                return 1
            return 0
        if col == "skill":
            if not tool.skill_name:
                return 0
            if key in self.skill_vars:
                return 2 if self.skill_vars[key].get() else 1
            return 2 if self._skill_present(tool) else 1
        if col == "mcp":
            if not (tool.mcp_name and tool.mcp_command):
                return 0
            if key in self.mcp_vars:
                return 2 if self.mcp_vars[key].get() else 1
            from . import mcp_servers
            return 2 if mcp_servers.registered_with(
                tool.mcp_name, self._targets()[1], tool.mcp_command) else 1
        if col == "hook":
            if not tool.claude_hooks:
                return 0
            if key in self.hook_vars:
                return 2 if self.hook_vars[key].get() else 1
            from . import claude_hooks
            return 2 if claude_hooks.installed_with(tool.name, self._hook_targets()) else 1
        if col == "icon":
            custom_path = custom_icons.get(key)
            if custom_path and os.path.exists(custom_path):
                return 2
            lbl = self.icon_labels.get(key)
            if lbl is not None and bool(lbl.cget("image")):
                return 1
            return 0
        if col == "autostart":
            if not ("Icon" in tool.tags or tool.cron_schedule):
                return 0
            if key in self.autostart_vars:
                return 2 if self.autostart_vars[key].get() else 1
            enabled = (autostart.is_autostart_enabled(tool)
                       if install.is_installed(tool) else tool.default_autostart)
            return 2 if enabled else 1
        return tool.name.casefold()

    def _update_sort_headers(self):
        """Show the active sort arrow and accent style on the sorted column header."""
        arrow = " ▼" if self._sort_desc else " ▲"
        for col_key, label in self._header_labels.items():
            base = _SORT_LABELS.get(col_key, col_key)
            if col_key == self._sort_col:
                style = "HeaderSortActive.TLabel" if col_key == "tool" else "SortActive.TLabel"
                label.configure(text=f"{base}{arrow}", style=style)
            else:
                style = "Header.TLabel" if col_key == "tool" else "Muted.TLabel"
                label.configure(text=base, style=style)

    def _on_sort_column(self, col_key: str):
        """Cycle sort state for *col_key* and re-grid the table rows."""
        self._sort_col, self._sort_desc = _next_sort_state(
            self._sort_col, self._sort_desc, col_key
        )
        self._update_sort_headers()
        self._layout_table()

    def _layout_table(self):
        """Place visible rows according to the active search filter and column sort."""
        # During _rebuild_ui the placeholder insert fires this trace while
        # self.canvas still points at the just-destroyed old canvas — skip.
        if not hasattr(self, "canvas") or not self.canvas.winfo_exists():
            return
        query = self.search_var.get().strip()
        if query == self._search_placeholder:
            query = ""

        def _matches(group_data) -> bool:
            return any(
                self._fuzzy_match(query, f"{t.name} {t.description}")
                for t in group_data['tools']
            )

        def _place_group(group_data, row_idx: int) -> int:
            for frame in group_data['always_frames']:
                frame.grid(row=row_idx, column=0, sticky="ew")
                row_idx += 1
            expand_frame = group_data['expand_frame']
            if expand_frame is not None:
                expand_key = group_data['expand_key']
                expand_frame.grid(row=row_idx, column=0, sticky="ew")
                if not (expand_key and self.expand_vars.get(expand_key, tk.BooleanVar(value=True)).get()):
                    expand_frame.grid_remove()
                row_idx += 1
            return row_idx

        def _hide_group(group_data) -> None:
            for frame in group_data['always_frames']:
                frame.grid_remove()
            if group_data['expand_frame'] is not None:
                group_data['expand_frame'].grid_remove()

        visible_count = 0
        current_row = 1

        if self._sort_col is None:
            # Default grouped view: category bands in alphabetical order, groups
            # in their original order inside each band.
            by_cat: Dict[str, list] = {}
            for group_data in self.tool_group_data:
                by_cat.setdefault(group_data['category'], []).append(group_data)
            for cat_name in self._category_order:
                cat_groups = by_cat.get(cat_name, [])
                matched = [gd for gd in cat_groups if _matches(gd)]
                cat_frame = self.category_widgets.get(cat_name)
                if matched:
                    if cat_frame is not None:
                        cat_frame.grid(row=current_row, column=0, sticky="ew")
                        current_row += 1
                elif cat_frame is not None:
                    cat_frame.grid_remove()
                for gd in cat_groups:
                    if gd in matched:
                        visible_count += len(gd['tools'])
                        current_row = _place_group(gd, current_row)
                    else:
                        _hide_group(gd)
        else:
            # Sorted view: hide category bands and order all groups globally.
            for cat_frame in self.category_widgets.values():
                cat_frame.grid_remove()
            custom_icons = (settings.load_config().get("custom_icons", {})
                            if self._sort_col == "icon" else {})
            col = self._sort_col
            ordered = _sort_group_items(
                self.tool_group_data,
                col,
                self._sort_desc,
                value_fn=lambda gd: self._column_sort_value(gd['tools'][0], col, custom_icons),
                name_fn=lambda gd: gd['tools'][0].name.casefold(),
            )
            for gd in ordered:
                if _matches(gd):
                    visible_count += len(gd['tools'])
                    current_row = _place_group(gd, current_row)
                else:
                    _hide_group(gd)

        # Update count label
        if query:
            self.tools_count_label.config(text=f"({visible_count}/{len(self.tools)} matching)")
        else:
            self.tools_count_label.config(text=f"({len(self.tools)} tools found)")

        # Update scroll region
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _apply_search_filter(self):
        """Filter visible tools based on search query."""
        self._layout_table()

    def _toggle_log(self, force_expand: bool = False):
        """Toggle log visibility or force expand."""
        if force_expand:
            self.log_expanded.set(True)
        else:
            self.log_expanded.set(not self.log_expanded.get())

        if self.log_expanded.get():
            self.log_toggle_icon.config(text="▼")
            self.log_content_frame.grid(row=1, column=0, sticky="nsew")
            self.log_copy_btn.grid(row=0, column=2, padx=(10, 0))
            self.log_clear_btn.grid(row=0, column=3, padx=(5, 0))
        else:
            self.log_toggle_icon.config(text="▶")
            self.log_content_frame.grid_forget()
            self.log_copy_btn.grid_forget()
            self.log_clear_btn.grid_forget()

    def _log(self, message: str, tag: str = "info"):
        """Append a message to the log with the specified tag (info, success, warning, error, header)."""
        if not hasattr(self, "_log_history"):
            self._log_history = []
        self._log_history.append((message, tag))
        self.log_text.insert("end", message + "\n", tag)
        self.log_text.see("end")
        self.root.update_idletasks()

    def _clear_log(self):
        """Clear all log content."""
        self._log_history = []
        self.log_text.delete("1.0", "end")

    def _copy_log(self):
        """Copy log content to clipboard."""
        content = self.log_text.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(content)

    def _copy_hint_command(self):
        """Copy the hint command to clipboard."""
        if self.hint_command:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.hint_command)
            # Brief visual feedback
            original_text = self.hint_label.cget("text")
            self.hint_label.config(text="Copied!")
            self.root.after(1000, lambda: self.hint_label.config(text=original_text))

    def _set_hint(self, command: str):
        """Show a command hint with copy button."""
        self.hint_command = command
        self.hint_label.config(text=command)
        self.hint_frame.pack(side="right")

    def _clear_hint(self):
        """Hide the command hint."""
        self.hint_command = None
        self.hint_frame.pack_forget()

    def _extract_hint_from_output(self, output: str) -> str | None:
        """Extract a command hint from tool output.

        Matches patterns like:
        - "Run: source ~/.bashrc"
        - "Add this alias to your .bashrc:"  (followed by the alias line)
        """
        import re
        lines = output.split("\n")
        for i, line in enumerate(lines):
            stripped = line.strip()
            # Match "Run: command" or "run: command"
            match = re.match(r'^(?:Run|run):\s*(.+)$', stripped)
            if match:
                return match.group(1).strip()
            # Match "Add this alias to your .bashrc:" followed by alias line
            if "add this" in stripped.lower() and ".bashrc" in stripped.lower():
                # Look for the alias command in the next few lines
                for j in range(i + 1, min(i + 3, len(lines))):
                    next_line = lines[j].strip()
                    if next_line.startswith("alias "):
                        # Return the command to add to bashrc and source it
                        return host.shell_hint() if host.IS_WINDOWS else "source ~/.bashrc"
        return None

    def _apply_changes(self):
        """Apply checkbox/autostart changes. Thin driver: snapshots the Tk-var
        state on the main thread, then runs the blocking work on a background
        thread so the window stays responsive (see _bulk_reinstall)."""
        if self._op_in_progress:
            return  # an operation is already running; don't overlap
        self._op_in_progress = True
        self._unhighlight_apply_btn()
        self._set_action_buttons_state("disabled")

        # Main-thread UI prep
        self._clear_hint()
        self._toggle_log(force_expand=True)
        self._log("Applying changes...", "header")

        # Snapshot Tk-variable state on the main thread (the worker must not
        # touch Tk vars); the worker reads these plain dicts instead.
        check_state = {k: v.get() for k, v in self.check_vars.items()}
        autostart_state = {k: v.get() for k, v in self.autostart_vars.items()}
        skill_state = {k: v.get() for k, v in self.skill_vars.items()}
        mcp_state = {k: v.get() for k, v in self.mcp_vars.items()}
        hook_state = {k: v.get() for k, v in self.hook_vars.items()}
        self._targets()   # read the harnesses here, not in the worker
        self._hook_targets()

        events: queue.Queue = queue.Queue()
        threading.Thread(
            target=self._apply_worker,
            args=(check_state, autostart_state, skill_state, events),
            kwargs={"mcp_state": mcp_state, "skill_was": dict(self.skill_was),
                    "mcp_was": dict(self.mcp_was), "hook_state": hook_state,
                    "hook_was": dict(self.hook_was)},
            daemon=True,
        ).start()
        self.root.after(50, lambda: self._drain_op_events(events, self._finish_apply_changes))

    def _apply_worker(self, check_state, autostart_state, skill_state, events, mcp_state=None,
                      skill_was=None, mcp_was=None, hook_state=None, hook_was=None):
        """Background-thread body of _apply_changes.

        Runs the blocking install/remove/autostart work off the Tk main thread.
        MUST NOT touch any Tk widget or var -- it reads the snapshot dicts, logs
        via the queue, and emits ('uncheck_autostart', key) for the one var write
        the original did inline. Always emits a final ('done', result).
        """
        def log(msg, tag="info"):
            events.put(("log", msg, tag))

        installed = removed = updated = errors = 0
        autostart_enabled = autostart_disabled = 0
        counts = {"skills_installed": 0, "skills_removed": 0, "mcp_installed": 0,
                  "mcp_removed": 0, "hook_installed": 0, "hook_removed": 0, "errors": 0}
        hint_command = None
        # Installing one Claude Code plugin row disables its namesakes, so their
        # state is read once up front; read in the loop, a namesake still ticked
        # would be installed again and undo the choice.
        plugin_was = {f"{t.category}_{t.name}": install.is_installed(t)
                      for t in self.tools if t.claude_plugin}
        try:
            for tool in self.tools:
                key = f"{tool.category}_{tool.name}"
                should_be = check_state.get(key, False)
                currently = plugin_was[key] if key in plugin_was else install.is_installed(tool)
                stale = install.needs_update(tool)

                if should_be and not currently:
                    log(f"Installing: {tool.name}")
                    success, output = install.install_row(tool)
                    if success:
                        installed += 1
                        log(f"  ✓ {tool.name} installed", "success")
                        hint = self._extract_hint_from_output(output)
                        if hint:
                            hint_command = hint
                    else:
                        errors += 1
                        log(f"  ✗ {tool.name} failed", "error")
                    if output:
                        for line in output.split("\n"):
                            log(f"    {line}", "success" if success else "error")

                elif should_be and currently and stale:
                    # Tool is installed but metadata changed (e.g., alias renamed)
                    log(f"Updating: {tool.name}")
                    # For alias changes, remove the OLD alias directly
                    # (the tool's --remove would look for the new name)
                    old_alias = install._find_alias_for_script(tool.script_path)
                    if old_alias and old_alias != tool.alias:
                        log(f"  Renaming alias: {old_alias} → {tool.alias}")
                        aliases = install._load_aliases()
                        if old_alias in aliases:
                            del aliases[old_alias]
                            install._save_aliases(aliases)
                    # Then install with new metadata
                    success, output = install.install_row(tool)
                    if success:
                        updated += 1
                        log(f"  ✓ {tool.name} updated", "success")
                        hint = self._extract_hint_from_output(output)
                        if hint:
                            hint_command = hint
                    else:
                        errors += 1
                        log(f"  ✗ {tool.name} update failed", "error")
                    if output:
                        for line in output.split("\n"):
                            log(f"    {line}", "success" if success else "error")

                elif not should_be and currently:
                    log(f"Removing: {tool.name}")
                    # Also disable autostart if enabled
                    if autostart.is_autostart_enabled(tool):
                        autostart.disable_autostart(tool)
                        if key in autostart_state:
                            events.put(("uncheck_autostart", key))
                    success, output = install.remove_row(tool)
                    if success:
                        removed += 1
                        log(f"  ✓ {tool.name} removed", "success")
                    else:
                        errors += 1
                        log(f"  ✗ {tool.name} removal failed", "error")
                    if output:
                        for line in output.split("\n"):
                            log(f"    {line}", "success" if success else "error")

            # Handle autostart changes
            for tool in self.tools:
                key = f"{tool.category}_{tool.name}"
                if key not in autostart_state:
                    continue  # Not an Icon-tagged tool

                should_autostart = autostart_state.get(key, False)
                currently_autostart = autostart.is_autostart_enabled(tool)
                tool_installed = install.is_installed(tool)

                if should_autostart and not currently_autostart and tool_installed:
                    success, msg = autostart.enable_autostart(tool)
                    if success:
                        autostart_enabled += 1
                        log(f"  ✓ Autostart enabled: {tool.name}", "success")
                    else:
                        errors += 1
                        log(f"  ✗ Autostart failed: {tool.name} - {msg}", "error")
                elif not should_autostart and currently_autostart:
                    success, msg = autostart.disable_autostart(tool)
                    if success:
                        autostart_disabled += 1
                        log(f"  ✓ Autostart disabled: {tool.name}", "success")
                    else:
                        errors += 1
                        log(f"  ✗ Autostart disable failed: {tool.name} - {msg}", "error")
                elif should_autostart and not tool_installed:
                    # User checked autostart but tool isn't installed - uncheck it
                    events.put(("uncheck_autostart", key))

            # Skills, per harness. The tool's own --install may already have
            # written SKILL.md as a side effect (scrape, studon, …) — that's
            # harmless: --install-skill is idempotent and --uninstall-skill
            # cleanly reverses it if the user unchecked the Skill column.
            # _apply_changes read the harnesses on the main thread.
            skill_targets, mcp_targets = self._targets()
            for tool in self.tools:
                if not tool.skill_name:
                    continue
                key = f"{tool.category}_{tool.name}"
                if key not in skill_state:
                    continue
                want_skill = skill_state[key]
                was = (skill_was or {}).get(key, False)
                tool_installed_now = install.is_installed(tool)
                for target in skill_targets:
                    InstallerApp._apply_skill_target(target, tool, want_skill, was,
                                                     tool_installed_now, log, counts)

            # MCP servers, after the tools: a server is registered only for a
            # tool that is installed now, and removed when its box is unticked.
            from . import mcp_servers
            for tool in self.tools:
                key = f"{tool.category}_{tool.name}"
                if not (tool.mcp_name and tool.mcp_command) or key not in (mcp_state or {}):
                    continue
                want_mcp = mcp_state[key]
                was_mcp = (mcp_was or {}).get(key, False)
                if want_mcp and not install.is_installed(tool):
                    continue
                # A box that started unticked and still is changes nothing:
                # it may only mean that a harness config could not be read.
                if not want_mcp and not was_mcp:
                    continue
                # A box that was ticked already registers with no new harness.
                done = mcp_servers.apply(tool.mcp_name, tool.mcp_command, want_mcp, mcp_targets,
                                         add_missing=not was_mcp, log=log)
                counts["mcp_installed"] += done["installed"]
                counts["mcp_removed"] += done["removed"]
                counts["errors"] += done["errors"]

            # Claude Code hooks, by the same rules as MCP servers.
            from . import claude_hooks
            for tool in self.tools:
                key = f"{tool.category}_{tool.name}"
                if not tool.claude_hooks or key not in (hook_state or {}):
                    continue
                want_hook = hook_state[key]
                was_hook = (hook_was or {}).get(key, False)
                if want_hook and not install.is_installed(tool):
                    continue
                if not want_hook and not was_hook:
                    continue
                done = claude_hooks.apply(tool.name, tool.claude_hooks, want_hook,
                                          self._hook_targets(), add_missing=not was_hook,
                                          log=log)
                counts["hook_installed"] += done["installed"]
                counts["hook_removed"] += done["removed"]
                counts["errors"] += done["errors"]

            if removed or counts["skills_removed"] or counts["mcp_removed"]:
                install.prune_repos(self.tools)
            install.refresh_desktop_database()
        except Exception as e:
            counts["errors"] += 1
            log(f"  ✗ Unexpected error: {e}", "error")
        finally:
            events.put(("done", {
                "installed": installed,
                "updated": updated,
                "removed": removed,
                "errors": errors + counts["errors"],
                "autostart_enabled": autostart_enabled,
                "autostart_disabled": autostart_disabled,
                "skills_installed": counts["skills_installed"],
                "skills_removed": counts["skills_removed"],
                "mcp_installed": counts["mcp_installed"],
                "mcp_removed": counts["mcp_removed"],
                "hook_installed": counts["hook_installed"],
                "hook_removed": counts["hook_removed"],
                "hint_command": hint_command,
            }))

    @staticmethod
    def _apply_skill_target(target, tool, want_skill, was, tool_installed_now, log, counts):
        """Bring one harness in line with a row's Skill box (worker thread).

        Install when the harness lacks the skill and the user ticked the box
        in this session, or refresh in place when its copy is stale. A box that
        was already ticked adds no new harness, so an unrelated Apply never
        spreads a skill. Unticked, every harness that has the skill loses it.
        """
        try:
            have_skill = target.installed(tool)
            skill_stale = have_skill and target.stale(tool)
        except Exception as exc:
            counts["errors"] += 1
            log(f"  ✗ skill '{tool.skill_name}' ({target.key}): {exc}", "error")
            return
        where = "" if target.key == "claude" else f" ({target.label})"
        if want_skill and tool_installed_now and ((not have_skill and not was) or skill_stale):
            log(f"{'Updating' if have_skill else 'Installing'} skill: {tool.skill_name}{where}")
            act, kind, verb = target.install, "skills_installed", "installed"
        elif have_skill and not want_skill:
            log(f"Removing skill: {tool.skill_name}{where}")
            act, kind, verb = target.uninstall, "skills_removed", "removed"
        else:
            return
        try:
            success, output = act(tool)
        except Exception as exc:  # e.g. a copy into a config dir that is not writable
            success, output = False, str(exc)
        if success:
            counts[kind] += 1
            log(f"  ✓ skill '{tool.skill_name}' {verb}", "success")
        else:
            counts["errors"] += 1
            log(f"  ✗ skill '{tool.skill_name}' {'failed' if verb == 'installed' else 'removal failed'}",
                "error")
        if output:
            for line in output.split("\n"):
                log(f"    {line}", "success" if success else "error")

    def _finish_apply_changes(self, result):
        """Main-thread finalize after an _apply_changes worker completes."""
        from . import claude_hooks, mcp_servers
        icons.clear_cache()
        # Installing one Claude Code plugin row can disable another; untick it
        # so the next Apply does not switch it back on.
        for tool in self.tools:
            key = f"{tool.category}_{tool.name}"
            var = self.check_vars.get(key)
            if tool.claude_plugin and var is not None:
                var.set(install.is_installed(tool))
            # The next Apply compares against what the host has now, so a box
            # ticked in this Apply counts as one that started ticked.
            if key in self.skill_was:
                self.skill_was[key] = self._skill_present(tool)
            if key in self.mcp_was:
                var = self.mcp_vars.get(key)
                self.mcp_was[key] = mcp_servers.box_state(
                    tool.mcp_name, self._targets()[1], tool.mcp_command,
                    bool(var is not None and var.get() and install.is_installed(tool)))
            if key in self.hook_was:
                self.hook_was[key] = bool(claude_hooks.installed_with(tool.name,
                                                                      self._hook_targets()))
        self._update_status_labels()
        if self._sort_col is not None:
            self._update_sort_headers()
            self._layout_table()
        errors = result["errors"]

        summary = (f"Done: {result['installed']} installed, "
                   f"{result['updated']} updated, {result['removed']} removed")
        autostart_changes = result["autostart_enabled"] + result["autostart_disabled"]
        if autostart_changes:
            summary += f", {autostart_changes} autostart changes"
        skill_changes = result.get("skills_installed", 0) + result.get("skills_removed", 0)
        if skill_changes:
            summary += f", {skill_changes} skill changes"
        mcp_changes = result.get("mcp_installed", 0) + result.get("mcp_removed", 0)
        if mcp_changes:
            summary += f", {mcp_changes} MCP changes"
        hook_changes = result.get("hook_installed", 0) + result.get("hook_removed", 0)
        if hook_changes:
            summary += f", {hook_changes} hook changes"
        if errors:
            summary += f", {errors} errors"
        self._log(summary, "warning" if errors else "success")
        self.status_bar.config(text=summary,
                               foreground=self.theme["error"] if errors else self.theme["success"])

        if result["hint_command"]:
            self._set_hint(result["hint_command"])

        self._set_action_buttons_state("normal")
        self._op_in_progress = False

    def _show_orphan_warning(self):
        """Show warning about orphaned shortcuts in the status bar and log."""
        total = len(self.orphan_desktops) + len(self.orphan_aliases)
        if total == 0:
            return

        # Update status bar with warning
        warning = f"⚠ {total} orphaned shortcut(s) found — click the 'updates pending' badge to clean up"
        self.status_bar.config(text=warning, foreground=self.theme["error"])

        # Log details
        self._toggle_log(force_expand=True)
        self._log(f"Found {total} orphaned shortcut(s) from removed tools:", "header")

        for orphan in self.orphan_desktops:
            self._log(f"  • Desktop: {orphan.name}", "info")
            self._log(f"    Missing: {orphan.tool_path}", "error")

        for orphan in self.orphan_aliases:
            self._log(f"  • Alias: {orphan.name}", "info")
            self._log(f"    Missing: {orphan.script_path}", "error")

        self._log("Click the 'updates pending' badge in the footer to remove orphans and refresh all shortcuts.", "info")

    def _update_all(self):
        """Refresh shortcuts: remove orphans, then rewrite the manager's plus only the
        drifted tools' .desktop/alias to match advertised metadata — exactly the items
        the badge counts, not every installed tool.

        Local-only: no pip, no network. Use 'Reinstall deps' for dependency installs.
        """
        self._bulk_reinstall(skip_deps=True, only_stale=True)

    def _maybe_auto_update_on_startup(self):
        """Run once per GUI launch, after the initial status scan: apply the
        network-free reconciliation the Up-to-date badge offers. The log opens
        only when there is something to apply."""
        if not self._stale_cache:
            return
        self._toggle_log(force_expand=True)
        self._log(f"Applying {len(self._stale_cache)} pending local update(s) on startup...", "header")
        self._update_all()

    # --- upgrades -----------------------------------------------------------------

    def _start_upgrade_check(self, force: bool = False):
        """Run upgrade.check() on a thread and show what it finds in the strip
        and the badge. ``force`` goes online even when today's check is done.

        One check runs at a time. A call during a check (a click, or the end of
        an upgrade) runs once that check ends, and the older result is dropped,
        since it may predate the pull."""
        if self._versions_checking:
            self._check_again = bool(self._check_again) or force
            return
        self._versions_checking = True
        self._refresh_update_badge()
        results: queue.Queue = queue.Queue()

        def work():
            try:
                results.put(upgrade.check(force=force))
            except Exception as exc:  # a failed check must not take the window down
                results.put(exc)

        threading.Thread(target=work, daemon=True).start()
        self.root.after(200, lambda: self._poll_upgrade_check(results))

    def _refresh_update_badge(self):
        """_refresh_update_btn, unless a bulk op has the badge greyed out; the
        op's end refreshes it."""
        if getattr(self, "_update_enabled", False):
            self._refresh_update_btn()

    def _poll_upgrade_check(self, results):
        try:
            found = results.get_nowait()
        except queue.Empty:
            self.root.after(200, lambda: self._poll_upgrade_check(results))
            return
        self._versions_checking = False
        if self._check_again is not None:
            force, self._check_again = self._check_again, None
            self._start_upgrade_check(force=force)
            return
        if isinstance(found, Exception):
            self._log(f"Upgrade check failed: {found}", "error")
            self._refresh_update_badge()
            return
        was_shown = bool(self._upgrade_items)
        self._upgrade_items = list(found)
        self._render_upgrade_bar()
        self._refresh_update_badge()
        if self._upgrade_items and not was_shown:
            # The window was sized without the strip; make room for it rather
            # than take its height from the table.
            self.root.update_idletasks()
            _, _, _, mon_height = self._get_primary_monitor_geometry()
            height = min(self.root.winfo_height() + self.upgrade_bar.winfo_reqheight() + 10,
                         int(mon_height * 0.9))
            self.root.geometry(f"{self.root.winfo_width()}x{height}")

    def _render_upgrade_bar(self):
        """Show the upgrade strip for what the last check found, or hide it."""
        bar = self.upgrade_bar
        for child in bar.winfo_children():
            child.destroy()
        self._upgrade_btn = None
        if not self._upgrade_items:
            bar.grid_remove()
            return
        t = self.theme
        # The button is packed first so a narrow window squeezes the text, not it.
        self._upgrade_btn = ttk.Button(bar, text="Upgrade", style="Accent.TButton",
                                       command=self._upgrade_clicked)
        self._upgrade_btn.pack(side="right", padx=8, pady=6)
        if getattr(self, "_op_in_progress", False):
            self._upgrade_btn.configure(state="disabled")
        tk.Label(bar, text="Upgrade available:", bg=t["panel"], fg=t["accent"],
                 font=("", 10, "bold")).pack(side="left", padx=(10, 6), pady=6)
        detail = tk.Label(bar, text=" · ".join(item.label() for item in self._upgrade_items),
                          bg=t["panel"], fg=t["fg"], font=("", 10), anchor="w",
                          justify="left", wraplength=400)
        detail.pack(side="left", fill="x", expand=True, pady=6)
        detail.bind("<Configure>",
                    lambda e: detail.configure(wraplength=max(150, e.width - 10)))
        bar.grid(row=1, column=0, pady=(0, 10), sticky="ew")

    def _upgrade_clicked(self):
        if self._op_in_progress or not self._upgrade_items:
            return
        items = list(self._upgrade_items)
        # A few titles per item, so the dialog stays on screen with several.
        limit = max(3, 16 // len(items))
        lines = "\n".join("\n".join([f"  • {item.label()}",
                                     *(f"      {line}" for line in item.change_lines(limit))])
                          for item in items)
        if not messagebox.askyesno(
            "Upgrade?",
            f"This brings these up to date:\n\n{lines}\n\n"
            "Repos are pulled, cli-tools-kit is upgraded with pip, the installed "
            "tools of a pulled repo are reinstalled, and the installer restarts.\n\n"
            "This uses the network. Continue?",
        ):
            return
        self._op_in_progress = True
        self._set_action_buttons_state("disabled")
        self._clear_hint()
        self._toggle_log(force_expand=True)
        events: queue.Queue = queue.Queue()

        def work():
            def log(msg, tag="info"):
                events.put(("log", msg, tag))
            try:
                result = upgrade.upgrade(items, self.tools, log)
            except Exception as exc:  # the UI must come back whatever went wrong
                log(f"Upgrade failed: {exc}", "error")
                result = {"changed": False, "errors": 1}
            events.put(("done", result))

        threading.Thread(target=work, daemon=True).start()
        self.root.after(50, lambda: self._drain_op_events(events, self._finish_upgrade))

    def _finish_upgrade(self, result):
        self._op_in_progress = False
        self._set_action_buttons_state("normal")
        if result["changed"] and not result["errors"]:
            self._log("Restarting the installer to load the new version...", "header")
            self.root.after(1500, self._restart_installer)
            return
        if result["changed"]:
            self._log("Some steps failed (see above). Close and reopen the installer "
                      "to load what was upgraded.", "error")
        self._start_upgrade_check()   # the strip then shows only what is still behind

    def _restart_installer(self):
        argv = upgrade.restart_argv()
        self.root.destroy()
        host.restart(argv)

    def _reinstall_deps(self):
        """Full reinstall (pip dependencies + shortcuts) for every installed tool.

        This is the only action that reaches the network, so it confirms first.
        """
        installed_count = sum(1 for t in self.tools if install.is_installed(t))
        if not messagebox.askyesno(
            "Reinstall dependencies?",
            f"This runs 'pip install' from PyPI for {installed_count} installed "
            f"tool(s), plus a shortcut refresh.\n\n"
            f"Dependencies are fetched over the network. Continue?",
        ):
            return
        self._bulk_reinstall(skip_deps=False)

    def _bulk_reinstall(self, skip_deps: bool, only_stale: bool = False):
        """Shared driver for _update_all / _reinstall_deps.

        Cleans up orphaned shortcuts, then reinstalls the manager plus a set of tools.
        When only_stale is True (the badge 'update' action) that set is restricted to
        tools whose shortcut has actually drifted (needs_update) — so a click spawns a
        subprocess only for the drifted tools, not all installed ones. 'Reinstall deps'
        leaves it False to refresh every installed tool. When skip_deps is True the
        tools' --install runs with TOOLS_INSTALLER_SKIP_DEPS=1 so pip is never invoked.

        The blocking work runs on a background thread so the Tk event loop keeps
        running -- the window stays responsive and the log's Copy button keeps
        working while output streams in.
        """
        if self._op_in_progress:
            return  # an operation is already running
        self._op_in_progress = True
        self._set_action_buttons_state("disabled")

        # Main-thread UI prep
        self._clear_hint()
        self._toggle_log(force_expand=True)

        installed_tools = [t for t in self.tools if install.is_installed(t)]
        if only_stale:
            installed_tools = [t for t in installed_tools if install.needs_update(t)]
        events: queue.Queue = queue.Queue()

        threading.Thread(
            target=self._bulk_worker,
            args=(skip_deps, installed_tools, events),
            daemon=True,
        ).start()
        self.root.after(50, lambda: self._drain_op_events(events, self._finish_bulk_reinstall))

    def _bulk_worker(self, skip_deps, installed_tools, events):
        """Background-thread body of a bulk reinstall.

        Runs the blocking subprocess work off the Tk main thread. MUST NOT touch
        any Tk widget -- it only pushes ("log", msg, tag) tuples onto the queue.
        Always emits a final ("done", result) event, even on failure, so the
        poller can finish and re-enable the UI.
        """
        def log(msg, tag="info"):
            events.put(("log", msg, tag))

        updated = removed = errors = 0
        hint_command = None
        try:
            # Clean up orphans
            orphan_desktops = sweep.find_orphan_desktop_files()
            orphan_aliases = sweep.find_orphan_aliases()
            if orphan_desktops or orphan_aliases:
                log(f"Cleaning up {len(orphan_desktops)} orphaned shortcuts, "
                    f"{len(orphan_aliases)} orphaned aliases...", "header")
                for orphan in orphan_desktops:
                    log(f"Removing orphan: {orphan.name}")
                    success, msg = sweep.remove_orphan_desktop_file(orphan)
                    if success:
                        removed += 1
                        log(f"  ✓ {msg}", "success")
                    else:
                        errors += 1
                        log(f"  ✗ {msg}", "error")
                for orphan in orphan_aliases:
                    log(f"Removing orphan alias: {orphan.name}")
                    success, msg = sweep.remove_orphan_alias(orphan)
                    if success:
                        removed += 1
                        log(f"  ✓ {msg}", "success")
                    else:
                        errors += 1
                        log(f"  ✗ {msg}", "error")

            if installed_tools:
                scope = "shortcuts" if skip_deps else "tools (with dependencies)"
                log(f"Updating {len(installed_tools)} {scope}...", "header")

            # Installer's own desktop file (always shortcut-only). The badge does
            # not track it, so it counts as updated only when the file changed.
            self_path = cli._self_shortcut_path()
            before = _file_snapshot(self_path)
            success, output = cli.cli_install_self(quiet=True)
            if success:
                if _file_snapshot(self_path) != before:
                    updated += 1
                    log("  ✓ Tools Installer shortcut updated", "success")
            else:
                errors += 1
                log(f"  ✗ Tools Installer failed: {output}", "error")

            # Every installed tool
            for tool in installed_tools:
                log(f"Updating: {tool.name}")
                success, output = install.install_row(tool, skip_deps=skip_deps)
                if success:
                    updated += 1
                    log(f"  ✓ {tool.name} updated", "success")
                    hint = self._extract_hint_from_output(output)
                    if hint:
                        hint_command = hint
                else:
                    errors += 1
                    log(f"  ✗ {tool.name} failed", "error")
                if output:
                    for line in output.split("\n"):
                        if line.strip():
                            log(f"    {line}", "success" if success else "error")

            install.refresh_desktop_database()
        except Exception as e:
            errors += 1
            log(f"  ✗ Unexpected error: {e}", "error")
        finally:
            events.put(("done", {
                "updated": updated,
                "removed": removed,
                "errors": errors,
                "hint_command": hint_command,
            }))

    def _drain_op_events(self, events, on_done):
        """Main-thread poller for a background operation worker.

        Drains queued events until 'done': 'log' appends a log line,
        'uncheck_autostart' resets a Tk autostart var, 'done' invokes the
        on_done finalize callback and stops polling.
        """
        try:
            while True:
                evt = events.get_nowait()
                kind = evt[0]
                if kind == "log":
                    self._log(evt[1], evt[2])
                elif kind == "uncheck_autostart":
                    var = self.autostart_vars.get(evt[1])
                    if var is not None:
                        var.set(False)
                elif kind == "done":
                    on_done(evt[1])
                    return  # stop polling
        except queue.Empty:
            pass
        self.root.after(50, lambda: self._drain_op_events(events, on_done))

    def _finish_bulk_reinstall(self, result):
        """Main-thread finalize after a bulk reinstall worker completes."""
        errors = result["errors"]

        # Cached orphans were cleaned up; clear before refreshing the status
        # labels so the 'updates pending' badge re-evaluates clean.
        self.orphan_desktops = []
        self.orphan_aliases = []
        self._update_status_labels()
        if self._sort_col is not None:
            self._update_sort_headers()
            self._layout_table()

        summary_parts = []
        if result["updated"]:
            summary_parts.append(f"{result['updated']} updated")
        if result["removed"]:
            summary_parts.append(f"{result['removed']} orphans removed")
        if errors:
            summary_parts.append(f"{errors} errors")
        t = self.theme
        if summary_parts:
            summary = "Done: " + ", ".join(summary_parts)
            self._log(summary, "warning" if errors else "success")
            self.status_bar.config(text=summary, foreground=t["error"] if errors else t["success"])
        else:
            summary = "Already up to date, nothing changed"
            self._log(summary, "info")
            self.status_bar.config(text=summary, foreground=t["fg"])

        if result["hint_command"]:
            self._set_hint(result["hint_command"])

        self._set_action_buttons_state("normal")
        self._op_in_progress = False

    def _set_action_buttons_state(self, state: str):
        """Enable/disable the operation controls so a second run can't start mid-op.

        Greys the ttk action buttons and the custom update badge together; the badge
        also ignores clicks while disabled (see _set_update_enabled)."""
        for attr in ("_reinstall_btn", "_apply_btn", "_upgrade_btn"):
            btn = getattr(self, attr, None)
            if btn is not None:
                btn.configure(state=state)
        self._set_update_enabled(state == "normal")


# The engine used to be this one module, and wrappers read and assign its
# globals (gi.IDENTITY, gi.install_tool = ...). Those names now live in the
# modules below. Reading, assigning or deleting one through gui_installer goes
# to the module that holds it, where every screen looks it up at call time.
_ENGINE_MODULES = (state, settings, discovery, install, sweep, autostart, icons, cli,
                   upgrade)


def _home_of(name: str):
    if not name.startswith("__"):
        for module in _ENGINE_MODULES:
            if name in module.__dict__:
                return module
    return None


class _Forwarded:
    """One moved name on the module's class.

    A data descriptor, so ``getattr`` and ``setattr`` on the module take the
    same path. pytest's monkeypatch (9.2+) saves the old value from the
    module's own ``__dict__`` unless the name is a data descriptor; without
    this it found nothing there, and its undo deleted the name from the module
    that holds it.
    """

    def __init__(self, name: str):
        self.name = name

    def __get__(self, module, owner=None):
        if module is None:
            return self
        if self.name in module.__dict__:
            return module.__dict__[self.name]
        return module.__getattr__(self.name)

    def __set__(self, module, value):
        module.__setattr__(self.name, value)

    def __delete__(self, module):
        module.__delattr__(self.name)


class _EngineModule(type(sys)):
    def __getattr__(self, name):
        home = _home_of(name)
        if home is None:
            raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")
        return getattr(home, name)

    # A name held here, or one no module holds any more, is this module's own.
    # The descriptor of a moved name would send super() straight back here,
    # so such a name goes into __dict__ directly.

    def __setattr__(self, name, value):
        home = None if name in self.__dict__ else _home_of(name)
        if home is not None:
            setattr(home, name, value)
        elif isinstance(vars(_EngineModule).get(name), _Forwarded):
            self.__dict__[name] = value
        else:
            super().__setattr__(name, value)

    def __delattr__(self, name):
        home = None if name in self.__dict__ else _home_of(name)
        if home is not None:
            delattr(home, name)
        elif isinstance(vars(_EngineModule).get(name), _Forwarded):
            if name not in self.__dict__:
                raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")
            del self.__dict__[name]
        else:
            super().__delattr__(name)


for _module in _ENGINE_MODULES:
    for _name in list(vars(_module)):
        if (not _name.startswith("__") and _name not in globals()
                and not hasattr(_EngineModule, _name)):
            setattr(_EngineModule, _name, _Forwarded(_name))
del _module, _name

sys.modules[__name__].__class__ = _EngineModule


if __name__ == "__main__":
    cli.run()