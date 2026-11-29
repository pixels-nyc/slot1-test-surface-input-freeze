#!/usr/bin/env python3
"""
zaxis_menu.py — PiX OS Z-Axis Mobility & Persistent Session Switcher
GTK3 Layer Shell visual overlay for switching between host session, persistent nori slots,
and remote fleet nodes over Tailscale.

Features:
- Standardized Start-at-0 Architecture (Head 0: Host Session, Head 1..N: Slots 1..N)
- Node View filtering and grouping ([All Nodes], [@tp], [@inspiron], etc.)
- Asynchronous live real-time preview thumbnail capture via grim (local & remote)
- Dynamic attach/detach/fullscreen controls with keyboard ergonomics
"""

import sys
import os
import argparse
import json
import socket
import subprocess
import threading
import time
import shutil
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gtk, Gdk, GdkPixbuf, GLib

try:
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import GtkLayerShell
except ValueError:
    GtkLayerShell = None

_REPO_ROOT = str(Path(__file__).resolve().parent.parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
_CLI_SRC = str(Path(__file__).resolve().parent.parent.parent / "cli" / "src")
if _CLI_SRC not in sys.path:
    sys.path.insert(0, _CLI_SRC)
try:
    from desktop.components.agent import AgentEventClient
except Exception:
    AgentEventClient = None

try:
    from display.lease import HeadLeaseManager
except Exception:
    HeadLeaseManager = None

try:
    import zaxis_manager
except Exception:
    zaxis_manager = None  # type: ignore[assignment]

# Base directories
STATE_DIR = Path(os.path.expanduser("~/.local/state/atop/zaxis"))
ACTIVE_FILE = STATE_DIR / "active_view.json"
THUMBS_DIR = Path(os.path.expanduser("~/.cache/nori-thumbs"))
THUMBS_DIR.mkdir(parents=True, exist_ok=True)

SCRIPT_DIR = Path(__file__).resolve().parent
VIEWER_PY = SCRIPT_DIR / "nori_viewer.py"
ATOP_BIN = SCRIPT_DIR / "atop"

# Menu preference file: persists the global Fulls default across launches.
# Fullscreen is the default for ALL attaches (local + remote heads); the
# header toggle flips it off for windowed ribbon launches.
MENU_PREFS_FILE = STATE_DIR / "menu_prefs.json"
FULLS_DEFAULT = True

# Remote overhead refresh: the 2s tick re-samples local CPU/RSS every
# time, but remote probes cost two SSH round-trips per node (~2s), so
# the tick only re-probes remotes every Nth tick (guards overlap with
# an in-flight flag — never stack probes behind a slow node).
REMOTE_OVERHEAD_EVERY_N_TICKS = 5


def load_menu_prefs() -> Dict[str, Any]:
    """Read persisted menu prefs. Missing/corrupt file -> defaults."""
    try:
        if MENU_PREFS_FILE.exists():
            with open(MENU_PREFS_FILE, "r") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def save_menu_prefs(prefs: Dict[str, Any]) -> None:
    """Persist menu prefs. Best effort; never raises."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(MENU_PREFS_FILE, "w") as f:
            json.dump(prefs, f)
    except Exception:
        pass


def fulls_enabled(prefs: Optional[Dict[str, Any]] = None) -> bool:
    """Global Fulls default. Absent key -> True (fullscreen default)."""
    if prefs is None:
        prefs = load_menu_prefs()
    return bool(prefs.get("fulls_default", FULLS_DEFAULT))


def attach_mode_for_prefs(prefs: Optional[Dict[str, Any]] = None) -> str:
    """Resolve attach mode from prefs (pure helper for tests)."""
    return "nested-full" if fulls_enabled(prefs) else "windowed"

CSS_STYLE = b"""
window {
    background-color: rgba(15, 17, 26, 0.88);
}

.main-container {
    background-color: #12141d;
    border: 1px solid rgba(80, 110, 180, 0.35);
    border-radius: 16px;
    padding: 24px;
    box-shadow: 0 16px 40px rgba(0, 0, 0, 0.6);
}

.header-title {
    font-size: 20px;
    font-weight: 800;
    color: #e2e8f0;
}

.header-subtitle {
    font-size: 13px;
    color: #94a3b8;
    margin-top: 2px;
}

.filter-tab {
    background-color: rgba(255, 255, 255, 0.06);
    color: #94a3b8;
    font-size: 12px;
    font-weight: 600;
    border-radius: 8px;
    border: 1px solid rgba(255, 255, 255, 0.1);
    padding: 4px 12px;
    transition: all 150ms ease;
}

.filter-tab:hover {
    background-color: rgba(255, 255, 255, 0.12);
    color: #f1f5f9;
}

.filter-tab-active {
    background-color: rgba(56, 189, 248, 0.2);
    color: #38bdf8;
    border: 1px solid #38bdf8;
    font-weight: 700;
}

.slot-card {
    background-color: #1a1e2b;
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 12px;
    padding: 14px;
    transition: all 180ms ease;
}

.slot-card:hover {
    border-color: rgba(99, 102, 241, 0.6);
    background-color: #212638;
}

.slot-card-active {
    border: 2px solid #38bdf8;
    background-color: #1e2638;
    box-shadow: 0 0 18px rgba(56, 189, 248, 0.25);
}

.slot-card-selected {
    border: 2px solid #818cf8;
}

.card-title {
    font-size: 15px;
    font-weight: 700;
    color: #f8fafc;
}

.card-subtitle {
    font-size: 11px;
    color: #94a3b8;
}

.card-node {
    font-size: 11px;
    font-weight: 600;
    color: #38bdf8;
    background-color: rgba(56, 189, 248, 0.15);
    border-radius: 6px;
    padding: 2px 7px;
}

.badge-live {
    font-size: 10px;
    font-weight: 700;
    color: #879a39;
    background-color: rgba(135, 154, 57, 0.2);
    border: 1px solid rgba(135, 154, 57, 0.5);
    border-radius: 6px;
    padding: 1px 6px;
}

.badge-warm {
    font-size: 10px;
    font-weight: 700;
    color: #d0a215;
    background-color: rgba(208, 162, 21, 0.2);
    border: 1px solid rgba(208, 162, 21, 0.5);
    border-radius: 6px;
    padding: 1px 6px;
}

.badge-cold {
    font-size: 10px;
    font-weight: 700;
    color: #4385be;
    background-color: rgba(67, 133, 190, 0.2);
    border: 1px solid rgba(67, 133, 190, 0.5);
    border-radius: 6px;
    padding: 1px 6px;
}

.badge-steer {
    font-size: 10px;
    font-weight: 700;
    color: #38bdf8;
    background-color: rgba(56, 189, 248, 0.2);
    border: 1px solid rgba(56, 189, 248, 0.6);
    border-radius: 6px;
    padding: 1px 6px;
}

.badge-busy {
    font-size: 10px;
    font-weight: 700;
    color: #f43f5e;
    background-color: rgba(244, 63, 94, 0.2);
    border: 1px solid rgba(244, 63, 94, 0.5);
    border-radius: 6px;
    padding: 1px 6px;
}

.card-theme-badge {
    font-size: 10px;
    font-weight: 600;
    color: #c4a7e7;
    background-color: rgba(196, 167, 231, 0.15);
    border: 1px solid rgba(196, 167, 231, 0.35);
    border-radius: 6px;
    padding: 1px 6px;
}

.app-pill {
    font-size: 11px;
    color: #cbd5e1;
    background-color: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 6px;
    padding: 3px 8px;
    margin: 2px 0;
}

.agent-pill {
    font-size: 11px;
    font-weight: 600;
    border-radius: 6px;
    padding: 3px 8px;
    margin: 3px 0;
}

.agent-pill-running {
    color: #879a39;
    background-color: rgba(135, 154, 57, 0.15);
    border: 1px solid rgba(135, 154, 57, 0.4);
}

.agent-pill-paused {
    color: #d0a215;
    background-color: rgba(208, 162, 21, 0.15);
    border: 1px solid rgba(208, 162, 21, 0.4);
}

.agent-pill-empty {
    color: #64748b;
    background-color: rgba(255, 255, 255, 0.03);
    border: 1px solid rgba(255, 255, 255, 0.05);
}

.mode-badge {
    font-size: 11px;
    font-weight: 600;
    color: #a78bfa;
    margin-top: 4px;
}

.overhead-label {
    font-size: 11px;
    color: #7dd3fc;
    font-family: monospace;
}

.btn-primary {
    background: linear-gradient(135deg, #4f46e5, #6366f1);
    color: #ffffff;
    font-weight: 700;
    font-size: 12px;
    border-radius: 8px;
    border: none;
    padding: 6px 14px;
}

.btn-primary:hover {
    background: linear-gradient(135deg, #4338ca, #4f46e5);
}

.btn-secondary {
    background-color: rgba(255, 255, 255, 0.08);
    color: #e2e8f0;
    font-weight: 600;
    font-size: 12px;
    border-radius: 8px;
    border: 1px solid rgba(255, 255, 255, 0.12);
    padding: 6px 12px;
}

.btn-secondary:hover {
    background-color: rgba(255, 255, 255, 0.15);
}

.btn-detach {
    background-color: rgba(239, 68, 68, 0.15);
    color: #f87171;
    font-weight: 600;
    font-size: 12px;
    border-radius: 8px;
    border: 1px solid rgba(239, 68, 68, 0.3);
    padding: 6px 12px;
}

.btn-detach:hover {
    background-color: rgba(239, 68, 68, 0.25);
}

.btn-close {
    background: transparent;
    color: #94a3b8;
    font-size: 16px;
    border: none;
    padding: 4px 8px;
}

.btn-close:hover {
    color: #ffffff;
}

.thumb-frame {
    border-radius: 8px;
    border: 1px solid rgba(255, 255, 255, 0.08);
    background-color: #0b0d14;
}

.dev-panel {
    background-color: #141824;
    border: 1px solid rgba(99, 102, 241, 0.35);
    border-radius: 10px;
    padding: 10px 14px;
}

.dev-telemetry-label {
    font-family: monospace;
    font-size: 11px;
    color: #cbd5e1;
}

.dev-status-label {
    font-size: 11px;
    color: #38bdf8;
}

.dev-btn {
    background-color: rgba(99, 102, 241, 0.16);
    color: #e2e8f0;
    font-size: 11px;
    font-weight: 600;
    border: 1px solid rgba(99, 102, 241, 0.35);
    border-radius: 7px;
    padding: 4px 10px;
}

.dev-btn:hover {
    background-color: rgba(99, 102, 241, 0.32);
}

.dev-btn-warn {
    background-color: rgba(245, 158, 11, 0.16);
    color: #fbbf24;
    font-size: 11px;
    font-weight: 700;
    border: 1px solid rgba(245, 158, 11, 0.4);
    border-radius: 7px;
    padding: 4px 10px;
}

.dev-btn-warn:hover {
    background-color: rgba(245, 158, 11, 0.3);
}
"""


def load_active_state() -> Dict[str, Any]:
    try:
        from nori_viewer import load_state
        return load_state()
    except Exception:
        if ACTIVE_FILE.exists():
            try:
                with open(ACTIVE_FILE, "r") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"active_slot": None, "remote_host": None, "mode": "windowed", "pids": []}


class ZAxisMenuWindow(Gtk.Window):
    def __init__(self, open_dev: bool = False):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.set_title("PiX OS Z-Axis Mobility")
        self.set_default_size(1080, 520)
        # Cap the overlay to the output: dev panel grows downward, so
        # clamp instead of overflowing past the bottom screen edge.
        try:
            _scr = self.get_screen()
            _mon = _scr.get_monitor_at_window(_scr.get_active_window()) if _scr else None
            _geom = _scr.get_monitor_geometry(_mon) if _scr else None
            if _geom:
                self.set_size_request(1080, min(520, int(_geom.height * 0.86)))
        except Exception:
            pass
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_decorated(False)
        self.set_keep_above(True)

        # Transparency
        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)

        # LayerShell setup
        if GtkLayerShell:
            GtkLayerShell.init_for_window(self)
            GtkLayerShell.set_layer(self, GtkLayerShell.Layer.OVERLAY)
            GtkLayerShell.set_keyboard_interactivity(self, True)
            GtkLayerShell.set_namespace(self, "atop-zaxis-menu")

        # Style provider
        self._css_provider = Gtk.CssProvider()
        self._css_provider.load_from_data(CSS_STYLE)
        Gtk.StyleContext.add_provider_for_screen(
            screen,
            self._css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self._theme_watcher = None
        try:
            _gtk_dir = str(Path(__file__).resolve().parents[3] / "gtk")
            if _gtk_dir not in sys.path:
                sys.path.insert(0, _gtk_dir)
            import menu_theme
            self._theme_watcher = menu_theme.watch_surface_theme(self._on_theme_changed)
        except Exception:
            pass

        self.connect("key-press-event", self.on_key_press)

        # State
        self.all_slots: List[Dict[str, Any]] = []
        self.filtered_slots: List[Dict[str, Any]] = []
        self.selected_idx = 0
        self.card_widgets: List[Gtk.Widget] = []
        self.thumb_widgets: Dict[str, Gtk.Image] = {}
        self.overhead_widgets: Dict[str, Gtk.Label] = {}
        self.agent_pill_widgets: Dict[str, Gtk.Label] = {}
        self.steer_badge_widgets: Dict[str, Gtk.Label] = {}
        self._overhead_cache: Optional[Dict[str, Any]] = None
        self._tick_count = 0
        self._remote_overhead_inflight = False
        self.node_filters: List[str] = ["all"]
        self.current_filter: str = "all"
        self.filter_buttons: Dict[str, Gtk.Button] = {}
        self.menu_prefs: Dict[str, Any] = load_menu_prefs()
        self.fulls_btn: Optional[Gtk.Button] = None

        # Agent Event Stream Client for real-time fleet telemetry
        self.agent_client: Optional[Any] = None
        if AgentEventClient:
            try:
                self.agent_client = AgentEventClient()
                self.agent_client.on_event = lambda evt: GLib.idle_add(self._refresh_agent_pills)
                self.agent_client.start()
            except Exception:
                self.agent_client = None

        self.connect("destroy", self._on_destroy)

        # Main Layout
        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        root_box.set_name("root")
        self.add(root_box)

        main_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        main_card.get_style_context().add_class("main-container")
        main_card.set_size_request(1060, 500)
        root_box.pack_start(main_card, True, True, 16)

        # Header
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        
        titles_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title_label = Gtk.Label(label="󰌢 PiX OS Z-Axis Session Switcher", xalign=0)
        title_label.get_style_context().add_class("header-title")
        subtitle_label = Gtk.Label(label="Standard Start-at-0 Architecture • Persistent nori Slots • Fleet Desktops", xalign=0)
        subtitle_label.get_style_context().add_class("header-subtitle")
        titles_box.pack_start(title_label, False, False, 0)
        titles_box.pack_start(subtitle_label, False, False, 0)
        header.pack_start(titles_box, True, True, 0)

        # Node View Filter Tabs
        self.filter_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.pack_start(self.filter_box, False, False, 10)

        # Global Fulls toggle: fullscreen-by-default for all attaches.
        self.fulls_btn = Gtk.Button()
        self.fulls_btn.get_style_context().add_class("filter-tab")
        self.fulls_btn.connect("clicked", lambda _: self.toggle_fulls_default())
        self._refresh_fulls_btn()
        header.pack_start(self.fulls_btn, False, False, 0)

        # Toggleable Developer & Monitoring Panel
        self.dev_open: bool = False
        self.dev_btn = Gtk.Button(label="Dev [v]")
        self.dev_btn.get_style_context().add_class("filter-tab")
        self.dev_btn.connect("clicked", lambda _: self.toggle_dev_panel())
        header.pack_start(self.dev_btn, False, False, 0)

        close_btn = Gtk.Button(label="✕")
        close_btn.get_style_context().add_class("btn-close")
        close_btn.connect("clicked", lambda _: Gtk.main_quit())
        header.pack_end(close_btn, False, False, 0)

        main_card.pack_start(header, False, False, 0)

        # Separator
        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        main_card.pack_start(sep, False, False, 2)

        # Slots Deck (Horizontal scroll for arbitrary N slots across nodes)
        self.scroller = Gtk.ScrolledWindow()
        self.scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.scroller.set_shadow_type(Gtk.ShadowType.NONE)
        self.slots_deck = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        self.scroller.add(self.slots_deck)
        main_card.pack_start(self.scroller, True, True, 6)

        # Collapsible Developer & Monitoring Panel (toggled via [v] or Dev button)
        # Wrapped in a scroller so long action/surface rows scroll instead of
        # pushing the overlay past the bottom screen edge.
        self.dev_scroll = Gtk.ScrolledWindow()
        self.dev_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.dev_scroll.set_shadow_type(Gtk.ShadowType.NONE)
        self.dev_scroll.set_no_show_all(True)
        self.dev_scroll.hide()
        self.dev_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.dev_panel.get_style_context().add_class("dev-panel")
        self.dev_scroll.add(self.dev_panel)
        # Compact mode: when the dev panel opens, cards shrink to make room.
        self.compact_cards = False

        dev_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.dev_tel_label = Gtk.Label(label="Select a slot to inspect telemetry.", xalign=0)
        self.dev_tel_label.get_style_context().add_class("dev-telemetry-label")
        self.dev_tel_label.set_selectable(True)
        dev_top.pack_start(self.dev_tel_label, True, True, 0)
        self.dev_status_label = Gtk.Label(label="", xalign=1)
        self.dev_status_label.get_style_context().add_class("dev-status-label")
        dev_top.pack_end(self.dev_status_label, False, False, 0)
        self.dev_panel.pack_start(dev_top, False, False, 0)

        dev_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        for lbl, act_key, cls in (
            ("Start", "start", "dev-btn"),
            ("Restart", "restart", "dev-btn"),
            ("Stop", "stop", "dev-btn"),
            ("Freeze Surfaces", "freeze", "dev-btn"),
            ("Thaw Surfaces", "thaw", "dev-btn"),
            ("Throttle", "throttle", "dev-btn"),
            ("Unthrottle", "unthrottle", "dev-btn"),
            ("Release Claim", "release_claim", "dev-btn"),
            ("Force Input", "force_input", "dev-btn"),
            ("Prune Unneeded", "prune_unneeded", "dev-btn"),
            ("Deploy nori", "deploy_nori", "dev-btn"),
            ("Logs", "toggle_logs", "dev-btn"),
            ("Reset Standby (0-5Hz)", "reset", "dev-btn-warn"),
        ):
            b = Gtk.Button(label=lbl)
            b.get_style_context().add_class(cls)
            b.connect("clicked", lambda _, k=act_key: self._run_dev_action(k))
            dev_actions.pack_start(b, False, False, 0)
        self.dev_panel.pack_start(dev_actions, False, False, 0)

        # Surfaces row: diagnostic surface control with scope + mode.
        # Scope: this slot | all local slots | all nodes (fleet).
        # Mode: test_surfaces (diagnostic cards) | deck (real stack)
        #       | no_surface (clean baseline, kills deck + cards).
        surf_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        surf_lbl = Gtk.Label(label="Surfaces:", xalign=0)
        surf_lbl.get_style_context().add_class("dev-status-label")
        surf_row.pack_start(surf_lbl, False, False, 0)
        self.surf_scope_combo = Gtk.ComboBoxText()
        for opt in ("this slot", "all local slots", "all nodes"):
            self.surf_scope_combo.append_text(opt)
        self.surf_scope_combo.set_active(0)
        surf_row.pack_start(self.surf_scope_combo, False, False, 0)
        self.surf_mode_combo = Gtk.ComboBoxText()
        for opt in ("test_surfaces", "deck", "no_surface"):
            self.surf_mode_combo.append_text(opt)
        self.surf_mode_combo.set_active(0)
        surf_row.pack_start(self.surf_mode_combo, False, False, 0)
        surf_apply = Gtk.Button(label="Apply Surfaces")
        surf_apply.get_style_context().add_class("dev-btn")
        surf_apply.connect("clicked", lambda _: self._run_surfaces_action())
        surf_row.pack_start(surf_apply, False, False, 0)
        self.dev_panel.pack_start(surf_row, False, False, 0)

        # Quick-Exec / Run Bar (focus with ':' hotkey)
        dev_run_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.dev_cmd_entry = Gtk.Entry()
        self.dev_cmd_entry.set_placeholder_text("Run in selected slot (e.g. alacritty -e btop)  [: to focus]")
        self.dev_cmd_entry.connect("activate", lambda _: self._on_dev_cmd_activate())
        dev_run_row.pack_start(self.dev_cmd_entry, True, True, 0)
        dev_run_btn = Gtk.Button(label="Run")
        dev_run_btn.get_style_context().add_class("dev-btn")
        dev_run_btn.connect("clicked", lambda _: self._on_dev_cmd_activate())
        dev_run_row.pack_end(dev_run_btn, False, False, 0)
        self.dev_panel.pack_start(dev_run_row, False, False, 0)

        self.dev_logs_open = False
        self.dev_log_scroll = Gtk.ScrolledWindow()
        self.dev_log_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.dev_log_scroll.set_size_request(-1, 130)
        self.dev_log_scroll.set_no_show_all(True)
        self.dev_log_scroll.hide()
        self.dev_log_buf = Gtk.TextBuffer()
        self.dev_log_view = Gtk.TextView(buffer=self.dev_log_buf)
        self.dev_log_view.set_editable(False)
        self.dev_log_view.set_cursor_visible(False)
        self.dev_log_view.set_monospace(True)
        self.dev_log_scroll.add(self.dev_log_view)
        self.dev_panel.pack_start(self.dev_log_scroll, False, False, 0)

        main_card.pack_start(self.dev_scroll, False, False, 2)

        # Footer Hints (hidden in compact/dev mode to free vertical room)
        self.footer_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer = self.footer_bar
        hints = Gtk.Label(
            label="[0] Host  •  [1..9] Attach  •  [v] Dev Panel  •  [s] Shot  •  [w] Worktree  •  [n] Node  •  [f] Fulls  •  [d] Detach  •  [Esc] Close",
            xalign=0
        )
        hints.get_style_context().add_class("header-subtitle")
        footer.pack_start(hints, True, True, 0)
        main_card.pack_end(footer, False, False, 0)

        self.init_data()
        # NOTE: open_dev is honored by main() after show_all; toggling here
        # would fight the scroller wrapper visibility, so __init__ never opens.
        GLib.timeout_add_seconds(2, self._refresh_overhead_tick)

    def toggle_fulls_default(self):
        """Flip the global Fulls default and persist it."""
        self.menu_prefs["fulls_default"] = not fulls_enabled(self.menu_prefs)
        save_menu_prefs(self.menu_prefs)
        self._refresh_fulls_btn()

    def _refresh_fulls_btn(self):
        if self.fulls_btn is None:
            return
        on = fulls_enabled(self.menu_prefs)
        self.fulls_btn.set_label("⛶ Fulls: ON" if on else "⛶ Fulls: OFF")
        ctx = self.fulls_btn.get_style_context()
        if on:
            ctx.add_class("filter-tab-active")
        else:
            ctx.remove_class("filter-tab-active")

    def default_attach_mode(self) -> str:
        """Attach mode honoring the global Fulls toggle."""
        return attach_mode_for_prefs(self.menu_prefs)

    def init_data(self):
        from zaxis_manager import discover_local_slots, discover_remote_slots, get_local_node_name
        local_name = get_local_node_name()
        active_state = load_active_state()
        active_slot = active_state.get("active_slot")
        active_node = active_state.get("remote_host")
        active_mode = active_state.get("mode", "windowed")

        self.all_slots = []
        lease_mgr = HeadLeaseManager() if HeadLeaseManager else None

        for s in discover_local_slots():
            sid = s.get("slot")
            is_active = (active_slot is None or active_slot == 0) if sid == 0 else (active_slot == sid and not active_node)
            title = f"Head 0: Host Session" if sid == 0 else f"Head {sid}: Slot {sid}"

            lease = lease_mgr.get_lease(sid) if (lease_mgr and sid > 0) else None
            worktree_slug = lease.get("worktree_slug") if lease else ""
            worktree_path = lease.get("worktree_path") if lease else ""
            harness = lease.get("harness") if lease else ""
            task = lease.get("task") if lease else ""
            steer_state = (lease.get("steer_state") or "busy") if lease else ""
            input_locked = lease.get("input_locked", True) if lease else False
            lock_holder = lease.get("lock_holder") if lease else None
            steer_badge_text = ""
            steer_badge_class = ""
            if sid > 0:
                if steer_state == "steer":
                    steer_badge_text = "⚡ HUMAN STEER"
                    steer_badge_class = "badge-steer"
                elif steer_state == "busy" or lease:
                    steer_badge_text = "🔒 AUTONOMOUS"
                    steer_badge_class = "badge-busy"

            if sid == 0:
                if is_active:
                    badge_text = "🟢 ACTIVE HOST"
                    badge_class = "badge-live"
                    subtitle = "Physical Direct-DRM Display (120Hz)"
                else:
                    badge_text = "💻 HOST (Background)"
                    badge_class = "badge-cold"
                    subtitle = "Direct-DRM Display (120Hz)"
            else:
                if worktree_slug:
                    title = f"Head {sid}: Slot {sid} (wt/{worktree_slug})"

                if is_active:
                    badge_text = "🟢 VIEWPORT ATTACHED"
                    badge_class = "badge-live"
                    if worktree_slug:
                        task_str = f" · #{task}" if task else ""
                        subtitle = f"wt/{worktree_slug} ({harness}{task_str}) • 60Hz Interactive"
                    else:
                        subtitle = "Live 60Hz Interactive Session"
                else:
                    res_freeze = subprocess.run(["systemctl", "--user", "show", "-p", "FreezerState", f"nori-surfaces@{sid}.service"], capture_output=True, text=True)
                    is_frozen = "FreezerState=frozen" in res_freeze.stdout
                    burst_file = Path(f"/run/user/{os.getuid()}/nori-burst-{sid}")
                    has_burst = burst_file.exists()
                    if lease:
                        badge_text = f"⚡ AGENT ({harness.upper() if harness else 'ACTIVE'})"
                        badge_class = "badge-warm"
                        task_str = f" #{task}" if task else ""
                        subtitle = f"wt/{worktree_slug or 'session'} ({harness}{task_str}) • 0Hz Standby"
                    elif not is_frozen or has_burst:
                        badge_text = "🟡 WARM (NO VIEWPORT)"
                        badge_class = "badge-warm"
                        subtitle = "Surfaces Lazy • Agent Active"
                    else:
                        badge_text = "❄️ COLD STANDBY"
                        badge_class = "badge-cold"
                        subtitle = "0.0% CPU • Surfaces Frozen"

            apps = [f"{w.get('app_id', 'app')}: {w.get('title', '')[:20]}" for w in s.get("windows", [])]
            if not apps:
                apps = ["Host Ribbon", "Systemd Services"] if sid == 0 else ["Empty Session"]

            slot_theme = ""
            try:
                from system.configuration.scripts import menu_theme
                tdata = menu_theme.load_theme(head=sid)
                slot_theme = tdata.get("theme", "")
            except Exception:
                pass

            self.all_slots.append({
                "slot": sid,
                "node": local_name,
                "title": title,
                "subtitle": subtitle,
                "badge_text": badge_text,
                "badge_class": badge_class,
                "theme": slot_theme,
                "heads": 1 if sid == 0 else 2,
                "apps": apps[:3],
                "is_active": is_active,
                "mode": "native" if sid == 0 else (active_mode if is_active else "windowed"),
                "remote_host": None,
                "thumb_key": f"slot_{local_name}_{sid}",
                "socket": s.get("socket"),
                "overhead": "",
                "worktree_slug": worktree_slug,
                "worktree_path": worktree_path,
                "harness": harness,
                "task": task,
                "steer_state": steer_state,
                "input_locked": input_locked,
                "lock_holder": lock_holder,
                "steer_badge_text": steer_badge_text,
                "steer_badge_class": steer_badge_class,
                "telemetry": s.get("telemetry") or {},
                "build": s.get("build", ""),
            })

        self._sample_local_overhead()

        # Set up node filters (dynamic Tailscale/fleet discovery)
        self.node_filters = ["all", local_name]
        try:
            fleet_peers = zaxis_manager.discover_fleet_nodes()
        except Exception:
            fleet_peers = []
        for fn in fleet_peers:
            if fn != local_name and fn not in self.node_filters:
                self.node_filters.append(fn)

        self.rebuild_filter_tabs()
        self.repopulate_deck()
        self.show_all()

        # Asynchronously capture real-time thumbnails and discover remote fleet slots
        threading.Thread(target=self._async_fetch_remote_and_capture, daemon=True).start()

    def rebuild_filter_tabs(self):
        for child in self.filter_box.get_children():
            self.filter_box.remove(child)
        self.filter_buttons = {}

        for n in self.node_filters:
            label = "All Nodes" if n == "all" else f"@{n}"
            btn = Gtk.Button(label=label)
            btn.get_style_context().add_class("filter-tab")
            if n == self.current_filter:
                btn.get_style_context().add_class("filter-tab-active")
            btn.connect("clicked", lambda _, node=n: self.set_filter(node))
            self.filter_box.pack_start(btn, False, False, 0)
            self.filter_buttons[n] = btn

        self.filter_box.show_all()

    def set_filter(self, node: str):
        self.current_filter = node
        for n, btn in self.filter_buttons.items():
            ctx = btn.get_style_context()
            if n == node:
                ctx.add_class("filter-tab-active")
            else:
                ctx.remove_class("filter-tab-active")
        self.repopulate_deck()

    def cycle_filter(self):
        if not self.node_filters:
            return
        try:
            curr_idx = self.node_filters.index(self.current_filter)
            next_idx = (curr_idx + 1) % len(self.node_filters)
        except ValueError:
            next_idx = 0
        self.set_filter(self.node_filters[next_idx])

    def repopulate_deck(self):
        for child in self.slots_deck.get_children():
            self.slots_deck.remove(child)

        if self.current_filter == "all":
            self.filtered_slots = list(self.all_slots)
        else:
            self.filtered_slots = [s for s in self.all_slots if s.get("node") == self.current_filter]

        self.card_widgets = []
        self.thumb_widgets = {}
        self.agent_pill_widgets = {}
        for idx, s in enumerate(self.filtered_slots):
            card = self.create_slot_card(s, idx)
            self.card_widgets.append(card)
            self.slots_deck.pack_start(card, True, True, 0)

        self.selected_idx = min(self.selected_idx, max(0, len(self.filtered_slots) - 1))
        self.update_card_selection()
        self.slots_deck.show_all()
        self._refresh_agent_pills()

    def create_slot_card(self, slot_data: Dict[str, Any], idx: int) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.get_style_context().add_class("slot-card")
        card.set_size_request(240, -1)
        if slot_data.get("is_active"):
            card.get_style_context().add_class("slot-card-active")
        # Whole-card click selects (drives dev stats); inner buttons still
        # fire first, so Attach/Fulls/rocket clicks are unaffected.
        click_box = Gtk.EventBox()
        click_box.set_visible_window(False)
        click_box.connect(
            "button-press-event",
            lambda _w, _e, i=idx: self.select_slot(i) or True,
        )

        # Top Bar: Title & Node pill & Status Badge
        top_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title = Gtk.Label(label=slot_data.get("title", f"Slot {slot_data.get('slot')}"), xalign=0)
        title.get_style_context().add_class("card-title")
        subtitle = Gtk.Label(label=slot_data.get("subtitle", ""), xalign=0)
        subtitle.get_style_context().add_class("card-subtitle")
        title_box.pack_start(title, False, False, 0)
        title_box.pack_start(subtitle, False, False, 0)
        top_bar.pack_start(title_box, True, True, 0)

        badge_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        node_name = slot_data.get("node", "local")
        node_badge = Gtk.Label(label=f"@{node_name}")
        node_badge.get_style_context().add_class("card-node")
        badge_box.pack_start(node_badge, False, False, 0)

        status_badge = Gtk.Label(label=slot_data.get("badge_text", "STANDBY"))
        status_badge.get_style_context().add_class(slot_data.get("badge_class", "badge-cold"))
        badge_box.pack_start(status_badge, False, False, 0)

        theme_name = slot_data.get("theme")
        if theme_name:
            theme_badge = Gtk.Label(label=f"󰔎 {theme_name}")
            theme_badge.get_style_context().add_class("card-theme-badge")
            badge_box.pack_start(theme_badge, False, False, 0)

        thumb_key = slot_data.get("thumb_key", "")
        if slot_data.get("steer_badge_text"):
            steer_badge = Gtk.Label(label=slot_data.get("steer_badge_text"))
            steer_badge.get_style_context().add_class(slot_data.get("steer_badge_class", "badge-busy"))
            self.steer_badge_widgets[thumb_key] = steer_badge
            badge_box.pack_start(steer_badge, False, False, 0)

        tel = slot_data.get("telemetry") or {}
        b_hash = (slot_data.get("build") or "").strip()
        clk_lbl = "BURST" if tel.get("burst_active") else "0-5Hz"
        frz_lbl = tel.get("surfaces_freezer")
        pill_parts = [p for p in (b_hash, clk_lbl, frz_lbl if frz_lbl and frz_lbl != "n/a" else "") if p]
        if pill_parts:
            dev_pill = Gtk.Label(label=" · ".join(pill_parts))
            dev_pill.get_style_context().add_class("card-subtitle")
            badge_box.pack_start(dev_pill, False, False, 0)

        top_bar.pack_end(badge_box, False, False, 0)
        card.pack_start(top_bar, False, False, 0)

        # Thumbnail Image Frame
        thumb_frame = Gtk.Frame()
        thumb_frame.get_style_context().add_class("thumb-frame")
        thumb_frame.set_shadow_type(Gtk.ShadowType.NONE)

        thumb_image = Gtk.Image()
        thumb_image.set_size_request(240, 135)
        thumb_key = slot_data.get("thumb_key", "")
        self.thumb_widgets[thumb_key] = thumb_image

        thumb_path = self.get_thumbnail_path(slot_data)
        if thumb_path and os.path.exists(thumb_path):
            try:
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(thumb_path, 240, 135, True)
                thumb_image.set_from_pixbuf(pixbuf)
            except Exception:
                thumb_image.set_from_icon_name("video-display-symbolic", Gtk.IconSize.DIALOG)
        else:
            thumb_image.set_from_icon_name("video-display-symbolic", Gtk.IconSize.DIALOG)
        thumb_frame.add(thumb_image)
        card.pack_start(thumb_frame, False, False, 0)

        # Running Applications Chips
        apps_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        for app_text in slot_data.get("apps", []):
            pill = Gtk.Label(label=f"󰘔 {app_text}", xalign=0)
            pill.get_style_context().add_class("app-pill")
            apps_box.pack_start(pill, False, False, 0)
        card.pack_start(apps_box, True, True, 0)

        # Agent Fleet Telemetry Pill
        thumb_key = slot_data.get("thumb_key", "")
        agent_pill = Gtk.Label(xalign=0)
        agent_pill.get_style_context().add_class("agent-pill")
        agent_pill.get_style_context().add_class("agent-pill-empty")
        agent_pill.set_markup("<span alpha='60%'>⚡ No active agents</span>")
        agent_pill.set_tooltip_text("No active autonomous agents running in this session space.")
        card.pack_start(agent_pill, False, False, 0)
        self.agent_pill_widgets[thumb_key] = agent_pill

        # Layout Mode & Last Attach Latency Badge
        lat_ms = self._latest_attach_ms(slot_data.get("slot"), slot_data.get("remote_host"))
        lat_suffix = f" · {lat_ms:.0f}ms" if lat_ms is not None else ""
        mode_text = f"󰹑 {slot_data.get('heads', 1)} Head(s) [{slot_data.get('mode', 'windowed').title()}]{lat_suffix}"
        mode_label = Gtk.Label(label=mode_text, xalign=0)
        mode_label.get_style_context().add_class("mode-badge")
        card.pack_start(mode_label, False, False, 0)

        # Compute Overhead Badge (local sampled in-process; remote
        # filled by _fetch_remote_overhead after the batched SSH probe).
        ov_label = Gtk.Label(label=self._overhead_display(slot_data), xalign=0)
        ov_label.get_style_context().add_class("overhead-label")
        card.pack_start(ov_label, False, False, 0)
        self.overhead_widgets[slot_data.get("thumb_key", "")] = ov_label

        # Action Buttons
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        
        sid = slot_data.get("slot")
        # Local host card returns to the native view (detach). A REMOTE
        # host card is a viewable target like any slot: Attach/Fulls
        # (action_attach routes slot 0 + node to host-output VNC).
        if sid == 0 and slot_data.get("remote_host") is None:
            host_btn = Gtk.Button(label="Focus Host [0]")
            host_btn.get_style_context().add_class("btn-primary")
            host_btn.connect("clicked", lambda _, s=slot_data: self.action_detach())
            btn_box.pack_start(host_btn, True, True, 0)
        else:
            if slot_data.get("is_active"):
                detach_btn = Gtk.Button(label="Detach")
                detach_btn.get_style_context().add_class("btn-detach")
                detach_btn.connect("clicked", lambda _, s=slot_data: self.action_detach())
                btn_box.pack_start(detach_btn, False, False, 0)
            else:
                attach_btn = Gtk.Button(label=f"Attach [{sid}]" if sid < 10 else "Attach")
                attach_btn.get_style_context().add_class("btn-primary")
                attach_btn.connect("clicked", lambda _, s=slot_data: self.action_attach(s))
                btn_box.pack_start(attach_btn, True, True, 0)

            # Per-card mode indicator: shows what THIS card's Attach would
            # launch under the global Fulls toggle (local + remote alike).
            card_mode = self.default_attach_mode()
            mode_btn = Gtk.Button(label="⛶ Fulls" if card_mode == "nested-full" else "▭ Ribbon")
            mode_btn.get_style_context().add_class("btn-secondary")
            mode_btn.connect("clicked", lambda _, s=slot_data: self.action_attach(s, mode="nested-full"))
            btn_box.pack_start(mode_btn, False, False, 0)

        rocket_btn = Gtk.Button(label="🚀")
        rocket_btn.set_tooltip_text(f"Spawn headless agent or blueprint into Slot {sid}")
        rocket_btn.get_style_context().add_class("btn-secondary")
        rocket_btn.connect("clicked", lambda btn, s=slot_data: self._open_spawn_menu(btn, s))
        btn_box.pack_start(rocket_btn, False, False, 0)

        card.pack_end(btn_box, False, False, 0)
        click_box.add(card)
        return click_box

    def _latest_attach_ms(self, slot: Optional[int], remote_host: Optional[str]) -> Optional[float]:
        tfile = Path.home() / ".local/state/atop/zaxis/attach_timings.jsonl"
        if slot is None or not tfile.is_file():
            return None
        try:
            lines = [ln.strip() for ln in tfile.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
            for ln in reversed(lines[-30:]):
                rec = json.loads(ln)
                if rec.get("slot") == slot and rec.get("remote_host") == remote_host:
                    val = (rec.get("phases_ms") or {}).get("total_ms")
                    return float(val) if val is not None else None
        except Exception:
            pass
        return None

    def _open_spawn_menu(self, anchor_btn: Gtk.Widget, slot_data: Dict[str, Any]):
        sid = int(slot_data.get("slot") or 0)
        rhost = slot_data.get("remote_host")
        menu = Gtk.Menu()

        def _spawn_cmd(extra_args):
            spawn_bin = str(Path.home() / "pixos/cli/bin/spawn")
            cmd = [spawn_bin, "--head", str(sid)]
            if rhost:
                cmd.extend(["-n", rhost])
            cmd.extend(extra_args)
            env = os.environ.copy()
            env["ATOP_SLOT"] = str(sid)
            if sid > 0:
                env["WAYLAND_DISPLAY"] = f"wayland-nori-{sid}"
                env["NORI_HEADLESS_SLOT"] = str(sid)
            subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

        items = [
            (f"🚀 Spawn TUI (Slot {sid})", lambda: subprocess.Popen(
                ["kitty", "--title", f"Spawn Slot {sid}", str(Path.home() / "pixos/cli/bin/spawn"), "--head", str(sid)]
                + (["-n", rhost] if rhost else []),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )),
            ("🚀 Spawn Claude (developer)", lambda: _spawn_cmd(["-H", "claude", "-p", "developer", "--auto", f"Session slot {sid} task"])),
            ("🚀 Spawn Codex (developer)", lambda: _spawn_cmd(["-H", "codex", "-p", "developer", "--auto", f"Session slot {sid} task"])),
        ]

        bp_dir = Path.home() / ".config/spawn/blueprints"
        if bp_dir.is_dir():
            for bp in sorted(bp_dir.iterdir())[:8]:
                if bp.is_file():
                    bp_name = bp.stem
                    items.append((f"📦 Blueprint: {bp_name}", lambda b=bp_name: _spawn_cmd(["-m", f"!{b}"])))

        dm_script = str(Path.home() / "pixos/system/configuration/scripts/display-menu.py")
        items.append((f"󰍹 Display Menu (Slot {sid})", lambda: subprocess.Popen(
            [sys.executable, dm_script, "--slot", str(sid)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )))

        for label, cb in items:
            mi = Gtk.MenuItem(label=label)
            mi.connect("activate", lambda _w, fn=cb: fn())
            menu.append(mi)
        menu.show_all()
        menu.popup_at_widget(anchor_btn, Gdk.Gravity.NORTH, Gdk.Gravity.SOUTH, None)

    def get_thumbnail_path(self, slot_data: Dict[str, Any]) -> Optional[str]:
        thumb_key = slot_data.get("thumb_key")
        candidates = []
        wt_path = slot_data.get("worktree_path")
        if not wt_path:
            wt_slug = slot_data.get("worktree_slug")
            if wt_slug:
                cand = Path.home() / "pixos" / "wt" / wt_slug
                if cand.is_dir():
                    wt_path = str(cand)
        if wt_path and os.path.isdir(wt_path):
            latest_shot = Path(wt_path) / "shots" / "yield-latest.png"
            if latest_shot.exists():
                candidates.append(latest_shot)
            import glob
            yield_shots = sorted(glob.glob(str(Path(wt_path) / "shots" / "yield-*.png")), reverse=True)
            for ys in yield_shots:
                candidates.append(Path(ys))
        candidates.extend([
            THUMBS_DIR / f"{thumb_key}.png",
            Path(f"/tmp/host-head1.png"),
            Path(f"/tmp/slot1-head1.png"),
        ])
        for c in candidates:
            if c.exists() and c.stat().st_size > 1000:
                return str(c)
        return None

    def select_slot(self, idx: int) -> None:
        """Select a slot card (click or key): highlight + refresh dev stats."""
        if 0 <= idx < len(self.filtered_slots):
            self.selected_idx = idx
            self.update_card_selection()

    def update_card_selection(self):
        for idx, wrapper in enumerate(self.card_widgets):
            inner = wrapper.get_child() or wrapper
            ctx = inner.get_style_context()
            if idx == self.selected_idx:
                ctx.add_class("slot-card-selected")
            else:
                ctx.remove_class("slot-card-selected")
        self._refresh_dev_panel()

    def set_compact_cards(self, compact: bool) -> None:
        """Shrink/expand card thumbnails so the dev panel has room on screen."""
        self.compact_cards = compact
        w, h = (160, 90) if compact else (240, 135)
        for img in getattr(self, "thumb_widgets", {}).values():
            try:
                img.set_size_request(w, h)
            except Exception:
                pass
        footer = getattr(self, "footer_bar", None)
        if footer is not None:
            try:
                if compact:
                    footer.hide()
                else:
                    footer.show_all()
            except Exception:
                pass

    def toggle_dev_panel(self):
        self.dev_open = not self.dev_open
        if self.dev_open:
            self.dev_btn.get_style_context().add_class("filter-tab-active")
            self.dev_scroll.set_no_show_all(False)
            self.dev_scroll.show_all()
            self.dev_panel.show_all()
            self.set_compact_cards(True)
            self._refresh_dev_panel()
        else:
            self.dev_btn.get_style_context().remove_class("filter-tab-active")
            self.dev_scroll.hide()
            self.dev_scroll.set_no_show_all(True)
            self.set_compact_cards(False)

    def _refresh_dev_panel(self):
        if not getattr(self, "dev_open", False):
            return
        if not (0 <= self.selected_idx < len(self.filtered_slots)):
            self.dev_tel_label.set_text("No slot selected.")
            return
        s = self.filtered_slots[self.selected_idx]
        node = s.get("remote_host") or s.get("node") or "local"
        sid = s.get("slot", 0)
        disp = s.get("display", "?")
        tel = s.get("telemetry") or {}
        if not tel and s.get("remote_host") is None:
            try:
                tel = zaxis_manager._local_slot_telemetry(sid)
                s["telemetry"] = tel
            except Exception:
                tel = {}
        burst_str = f"BURST ({tel.get('burst_ttl_ms', 0) // 1000}s)" if tel.get("burst_active") else "STANDBY (0-5Hz)"
        freezer = tel.get("surfaces_freezer", "n/a")
        throt = "throttled" if tel.get("throttled") else "live"
        lat = f"{s['latency_ms']}ms" if s.get("latency_ms") is not None else "local"
        ovh = self._overhead_display(s) or "sampling..."
        claim_str = "Unclaimed"
        lease = None
        if sid > 0 and s.get("remote_host") is None:
            try:
                cli_src = str(Path(__file__).resolve().parents[2] / "cli" / "src")
                if cli_src not in sys.path:
                    sys.path.insert(0, cli_src)
                from display.lease import HeadLeaseManager
                lease = HeadLeaseManager().get_lease(sid)
                if lease:
                    claim_str = f"Claimed:{lease.get('harness', '?')}({lease.get('worktree_slug') or '-'})"
            except Exception:
                pass
        elif sid > 0 and s.get("harness"):
            claim_str = f"Claimed:{s.get('harness', '?')}({s.get('worktree_slug') or '-'})"
        prov_str = "user-active" if sid == 0 else "?"
        if s.get("remote_host") is None:
            try:
                import surface_provenance as _sp
                ev = _sp.evaluate_slot_need(sid, node="local", lease=lease if sid > 0 else None)
                prov_str = ev.get("classification", prov_str)
            except Exception:
                pass
        self.dev_tel_label.set_text(
            f"@{node} slot:{sid} ({disp})  |  Prov: {prov_str}  |  {ovh}  |  Clock: {burst_str}  |  Surfaces: {freezer}/{throt}  |  {claim_str}  |  RTT: {lat}"
        )
        if getattr(self, "dev_logs_open", False):
            self._fetch_dev_logs_async(sid, s.get("remote_host"))

    def _fetch_dev_logs_async(self, sid: int, node: Optional[str]):
        def _worker():
            txt = zaxis_manager.fetch_slot_logs(sid, node=node, lines=25)
            def _apply():
                self.dev_log_buf.set_text(txt)
                return False
            GLib.idle_add(_apply)
        threading.Thread(target=_worker, daemon=True).start()

    def _on_dev_cmd_activate(self):
        import shlex
        cmd_str = (self.dev_cmd_entry.get_text() or "").strip()
        if not cmd_str or not (0 <= self.selected_idx < len(self.filtered_slots)):
            return
        try:
            cmd_args = shlex.split(cmd_str)
        except ValueError as e:
            self.dev_status_label.set_text(f"Parse err: {e}")
            return
        s = self.filtered_slots[self.selected_idx]
        sid = int(s.get("slot", 0))
        node = s.get("remote_host")
        self.dev_status_label.set_text(f"Spawning '{cmd_args[0]}' in slot {sid}...")
        self.dev_cmd_entry.set_text("")

        def _worker():
            ok = False
            try:
                ok = zaxis_manager.spawn_in_slot(sid, cmd_args, node=node)
            except Exception:
                ok = False
            GLib.idle_add(lambda: (
                self.dev_status_label.set_text(f"{'Spawned' if ok else 'ERR'}: {cmd_args[0]} -> slot {sid}"),
                False,
            )[1])

        threading.Thread(target=_worker, daemon=True).start()

    def _run_dev_action(self, action_key: str):
        if not (0 <= self.selected_idx < len(self.filtered_slots)):
            return
        s = self.filtered_slots[self.selected_idx]
        sid = int(s.get("slot", 0))
        node = s.get("remote_host")
        if action_key == "toggle_logs":
            self.dev_logs_open = not self.dev_logs_open
            if self.dev_logs_open:
                self.dev_log_scroll.show_all()
                self.dev_log_buf.set_text(f"Loading journalctl logs for slot {sid}...")
                self._fetch_dev_logs_async(sid, node)
            else:
                self.dev_log_scroll.hide()
            return
        if sid == 0 and action_key in ("start", "stop", "restart", "freeze", "thaw", "reset"):
            self.dev_status_label.set_text("Slot 0 is host compositor (protected)")
            return
        self.dev_status_label.set_text(f"Running {action_key} on slot {sid}...")

        def _worker():
            ok = False
            detail_msg = ""
            try:
                if action_key == "start":
                    ok = zaxis_manager.ensure_slot_running(sid, node=node)
                elif action_key == "restart":
                    ok = zaxis_manager.restart_slot(sid, node=node)
                elif action_key == "stop":
                    ok = zaxis_manager.stop_slot(sid, node=node)
                elif action_key == "freeze":
                    ok = zaxis_manager.freeze_slot_surfaces(sid, freeze=True, node=node)
                elif action_key == "thaw":
                    ok = zaxis_manager.freeze_slot_surfaces(sid, freeze=False, node=node)
                elif action_key == "throttle":
                    ok = zaxis_manager.throttle_slot_surfaces(sid, throttled=True, node=node)
                elif action_key == "unthrottle":
                    ok = zaxis_manager.throttle_slot_surfaces(sid, throttled=False, node=node)
                elif action_key == "release_claim":
                    cli_src = str(Path(__file__).resolve().parents[2] / "cli" / "src")
                    if cli_src not in sys.path:
                        sys.path.insert(0, cli_src)
                    from display.lease import HeadLeaseManager
                    ok = HeadLeaseManager().release(sid, force=True, node=node or "local")
                elif action_key == "force_input":
                    is_local = (not node) or zaxis_manager._is_self_node(node)
                    if is_local and sid > 0:
                        cli_src = str(Path(__file__).resolve().parents[2] / "cli" / "src")
                        if cli_src not in sys.path:
                            sys.path.insert(0, cli_src)
                        from display.lease import HeadLeaseManager
                        hlm = HeadLeaseManager()
                        if hlm.get_lease(sid):
                            res = hlm.set_steer_state(sid, "steer", lock_holder="human", input_locked=False)
                            ok = bool(res.get("ok"))
                        else:
                            ok = True
                    else:
                        ok = True
                    try:
                        import surface_provenance as _sp
                        _sp.record_user_action(sid, "input-reenable", node=node or "local")
                    except Exception:
                        pass
                elif action_key == "prune_unneeded":
                    is_local = (not node) or zaxis_manager._is_self_node(node)
                    if is_local:
                        atop_bin = str(Path(__file__).resolve().parent / "atop")
                        p_res = subprocess.run([sys.executable, atop_bin, "provenance", "prune"], capture_output=True, text=True)
                    else:
                        p_res = subprocess.run(
                            zaxis_manager._ssh_args(node, 5) + ["python3 ~/pixos/runtime/atop/atop provenance prune"],
                            capture_output=True, text=True, timeout=15,
                        )
                    ok = (p_res.returncode == 0)
                    if ok:
                        try:
                            pdata = json.loads(p_res.stdout)
                            detail_msg = f"Pruned slots: {pdata.get('pruned_slots', [])}"
                        except Exception:
                            pass
                elif action_key == "deploy_nori":
                    target_nodes = [node] if node else None
                    d_res = zaxis_manager.deploy_nori(nodes=target_nodes, restart_slots=True)
                    ok = bool(d_res.get("ok"))
                    ver = d_res.get("version", "?")
                    r_slots = (d_res.get("results") or [{}])[0].get("restarted_slots", [])
                    detail_msg = f"Deployed {ver} (restarted {r_slots})" if ok else f"Deploy failed: {d_res.get('error', 'err')}"
                elif action_key == "reset":
                    ok = zaxis_manager.reset_slot(sid, node=node)
            except Exception:
                ok = False

            def _done():
                if action_key == "deploy_nori":
                    self.dev_status_label.set_text(detail_msg)
                else:
                    self.dev_status_label.set_text(
                        f"{'OK' if ok else 'ERR'}: {action_key} slot {sid}"
                    )
                if node is None:
                    s["telemetry"] = zaxis_manager._local_slot_telemetry(sid)
                self._refresh_dev_panel()
                return False

            GLib.idle_add(_done)

        threading.Thread(target=_worker, daemon=True).start()

    @staticmethod
    def apply_surface_mode(slot: int, mode: str, node: Optional[str] = None) -> bool:
        """Apply one surface mode to one slot (pure backend, unit-testable).

        Modes: test_surfaces (diagnostic cards), deck (real stack),
        no_surface (kill deck + cards, clean baseline). Slot 0 is
        protected (host compositor). Refuses to tear down surfaces
        under a live local agent lease unless mode is test_surfaces.
        """
        if slot <= 0:
            return False
        if mode == "no_surface" and node is None:
            try:
                from display.lease import HeadLeaseManager
                if HeadLeaseManager().get_lease(slot) is not None:
                    return False
            except Exception:
                pass
        try:
            import surface_manager as _sm
            if mode == "test_surfaces":
                is_local = (not node) or (zaxis_manager is not None and zaxis_manager._is_self_node(node))
                if not is_local and zaxis_manager is not None:
                    r = subprocess.run(
                        zaxis_manager._ssh_args(node, 5)
                        + [f"python3 ~/pixos/runtime/atop/surface_manager.py test-surface --slot {int(slot)} --ttl 300"],
                        capture_output=True, text=True, timeout=15,
                    )
                    return r.returncode == 0
                return bool(_sm.test_surface_start(slot, ttl=300.0,
                                                   keep_deck=False,
                                                   auto_restore=False))
            if mode == "deck":
                _sm.test_surface_stop(slot, restore=False, quiet=True)
                return bool(_sm.ensure_deck(slot=slot, node=node))
            if mode == "no_surface":
                _sm.test_surface_stop(slot, restore=False, quiet=True)
                return bool(_sm.kill_deck(slot, node=node) is not False)
        except Exception:
            return False
        return False

    @staticmethod
    def resolve_surface_targets(scope: str, sid: int,
                                node: Optional[str]) -> List[Tuple[int, Optional[str]]]:
        """Resolve (slot, node) targets for a surface scope (pure, testable)."""
        if zaxis_manager is None:
            return [(sid, node)] if sid > 0 else []
        if scope == "all nodes":
            targets: List[Tuple[int, Optional[str]]] = []
            try:
                nodes = zaxis_manager.discover_fleet_nodes()
            except Exception:
                nodes = []
            for n in nodes:
                try:
                    for entry in zaxis_manager.list_fleet_slots(node=n):
                        s = int(entry.get("slot", 0))
                        if s > 0:
                            targets.append((s, n))
                except Exception:
                    continue
            if not targets and sid > 0:
                targets.append((sid, node))
            return targets
        if scope == "all local slots":
            try:
                slots = [int(d.get("slot", 0))
                         for d in zaxis_manager.discover_local_slots()]
                return [(s, None) for s in slots if s > 0]
            except Exception:
                return [(sid, None)] if sid > 0 else []
        return [(sid, node)] if sid > 0 else []

    def _run_surfaces_action(self):
        if not (0 <= self.selected_idx < len(self.filtered_slots)):
            return
        s = self.filtered_slots[self.selected_idx]
        sid = int(s.get("slot", 0))
        node = s.get("remote_host")
        scope = self.surf_scope_combo.get_active_text() or "this slot"
        mode = self.surf_mode_combo.get_active_text() or "test_surfaces"
        targets = self.resolve_surface_targets(scope, sid, node)
        if not targets:
            self.dev_status_label.set_text("No surface targets in scope")
            return
        self.dev_status_label.set_text(
            f"Surfaces {mode} x{len(targets)} ({scope})...")

        def _worker():
            results = []
            for t_slot, t_node in targets:
                ok = self.apply_surface_mode(t_slot, mode, t_node)
                results.append((t_slot, t_node, ok))
            n_ok = sum(1 for _, _, ok in results if ok)
            failed = [f"{sl}@{nd or 'local'}"
                      for sl, nd, ok in results if not ok]

            def _done():
                if failed:
                    self.dev_status_label.set_text(
                        f"Surfaces {mode}: {n_ok}/{len(results)} OK; "
                        f"failed: {', '.join(failed[:4])}")
                else:
                    self.dev_status_label.set_text(
                        f"Surfaces {mode}: {n_ok}/{len(results)} OK ({scope})")
                self._refresh_dev_panel()
                return False

            GLib.idle_add(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def action_attach(self, slot_data: Dict[str, Any], mode: Optional[str] = None):
        if mode is None:
            mode = self.default_attach_mode()
        slot = slot_data.get("slot", 1)
        node = slot_data.get("remote_host")
        cmd = [sys.executable, str(VIEWER_PY), "attach", "--slot", str(slot), "--mode", mode]
        if node:
            cmd.extend(["--node", node])
        
        # Run detached
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        Gtk.main_quit()

    def action_detach(self):
        subprocess.Popen([sys.executable, str(VIEWER_PY), "detach"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        Gtk.main_quit()

    def action_screenshot(self, slot_data: Dict[str, Any]):
        """Capture screenshot of the target slot and emit notification."""
        slot = slot_data.get("slot", 0)
        node = slot_data.get("remote_host")
        out_dir = Path.home() / "Pictures" / "Screenshots"
        out_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        target_file = out_dir / f"zaxis_slot_{slot}_{ts}.png"

        def _shot():
            try:
                cmd = ["atop", "slot", "shot", str(slot), "-o", str(target_file)]
                if node:
                    cmd.extend(["--node", node])
                subprocess.run(cmd, capture_output=True, timeout=10)
                if target_file.exists():
                    thumb_key = slot_data.get("thumb_key", "")
                    def _update_thumb():
                        w = self.thumb_widgets.get(thumb_key)
                        if w:
                            try:
                                pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(target_file), 240, 135, True)
                                w.set_from_pixbuf(pb)
                            except Exception:
                                pass
                    GLib.idle_add(_update_thumb)
                    subprocess.Popen(
                        [
                            "notify-send",
                            "-a", "PiX OS Z-Axis",
                            "-t", "2000",
                            "-u", "low",
                            "-i", "camera-photo",
                            "📸 Screenshot Captured",
                            f"Slot {slot} saved to {target_file.name}",
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
            except Exception:
                pass

        threading.Thread(target=_shot, daemon=True).start()

    def action_toggle_steer(self, slot_data: Dict[str, Any]):
        """Toggle operator human steer state via atop steer toggle."""
        slot = slot_data.get("slot")
        if not slot or slot == 0:
            return
        node = slot_data.get("remote_host")
        cmd = ["atop", "steer", "toggle", str(slot)]
        if node:
            cmd.extend(["--node", node])
        
        def _toggle():
            try:
                subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                new_state = None
                if HeadLeaseManager and not node:
                    try:
                        lm = HeadLeaseManager()
                        l = lm.get_lease(slot)
                        if l:
                            new_state = l.get("steer_state")
                    except Exception:
                        pass
                if not new_state:
                    cur = slot_data.get("steer_state", "busy")
                    new_state = "steer" if cur == "busy" else "busy"

                thumb_key = slot_data.get("thumb_key", "")
                slot_data["steer_state"] = new_state
                if new_state == "steer":
                    text = "⚡ HUMAN STEER"
                    cls_name = "badge-steer"
                    remove_cls = "badge-busy"
                else:
                    text = "🔒 AUTONOMOUS"
                    cls_name = "badge-busy"
                    remove_cls = "badge-steer"
                
                slot_data["steer_badge_text"] = text
                slot_data["steer_badge_class"] = cls_name

                def _update_ui():
                    w = self.steer_badge_widgets.get(thumb_key)
                    if w:
                        w.set_text(text)
                        ctx = w.get_style_context()
                        ctx.remove_class(remove_cls)
                        ctx.add_class(cls_name)
                    icon = "input-gaming" if new_state == "steer" else "system-lock-screen"
                    title = f"Slot {slot}: Human Steer Active" if new_state == "steer" else f"Slot {slot}: Autonomous (Locked)"
                    body = "Wayland seat input unlocked for operator" if new_state == "steer" else "Wayland seat input locked for agent"
                    subprocess.Popen(
                        [
                            "notify-send",
                            "-a", "PiX OS Z-Axis",
                            "-t", "1500",
                            "-u", "low",
                            "-i", icon,
                            title,
                            body,
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                GLib.idle_add(_update_ui)
            except Exception:
                pass

        threading.Thread(target=_toggle, daemon=True).start()

    def action_open_worktree(self, slot_data: Dict[str, Any]):
        """Open terminal in paired worktree directory if available."""
        wt_path = slot_data.get("worktree_path")
        if not wt_path or not os.path.isdir(wt_path):
            wt_slug = slot_data.get("worktree_slug")
            if wt_slug:
                candidate = Path.home() / "pixos" / "wt" / wt_slug
                if candidate.is_dir():
                    wt_path = str(candidate)
        if wt_path and os.path.isdir(wt_path):
            terminal_bins = ["wezterm", "foot", "alacritty", "kitty", "ghostty", "xterm"]
            term = None
            for b in terminal_bins:
                if shutil.which(b):
                    term = b
                    break
            if term:
                term_cmd = [term, "start", "--cwd", wt_path] if term == "wezterm" else [term]
                subprocess.Popen(term_cmd, cwd=wt_path, start_new_session=True)
                Gtk.main_quit()

    def _async_fetch_remote_and_capture(self):
        from zaxis_manager import discover_remote_slots, get_local_node_name
        local_name = get_local_node_name()
        active_state = load_active_state()
        active_slot = active_state.get("active_slot")
        active_node = active_state.get("remote_host")
        active_mode = active_state.get("mode", "windowed")

        # 1. Capture live local thumbnails first
        for s in self.all_slots:
            if s.get("node") == local_name:
                self._capture_slot_thumbnail(s)

        # 2. Discover remote fleet slots & claims
        remote_slots = []
        try:
            fleet_peers = zaxis_manager.discover_fleet_nodes()
        except Exception:
            fleet_peers = []
        remote_claims: Dict[tuple, Dict[str, Any]] = {}
        if HeadLeaseManager:
            try:
                for fh in HeadLeaseManager().list_fleet_heads(nodes=fleet_peers, max_head=6, include_host=False):
                    if fh.get("remote") and fh.get("status") == "claimed" and fh.get("lease"):
                        remote_claims[(fh.get("node"), int(fh.get("head", 0)))] = fh["lease"]
            except Exception:
                pass
        for fn in fleet_peers:
            if fn != local_name:
                try:
                    for s in discover_remote_slots(fn):
                        sid = s.get("slot")
                        is_active = (active_slot == sid and active_node == fn)
                        title = f"Head 0: Host Session (@{fn})" if sid == 0 else f"Head {sid}: Slot {sid} (@{fn})"
                        subtitle = "Physical Direct-DRM Session" if sid == 0 else "Persistent nori Workspace"
                        apps = [f"{w.get('app_id', 'app')}: {w.get('title', '')[:20]}" for w in s.get("windows", [])]
                        if not apps:
                            apps = ["Host Ribbon"] if sid == 0 else ["Empty Session"]
                        r_lease = remote_claims.get((fn, int(sid or 0)))
                        steer_text = f"Claimed:{r_lease.get('harness', '?')}" if r_lease else ""
                        remote_slots.append({
                            "slot": sid,
                            "node": fn,
                            "title": title,
                            "subtitle": subtitle,
                            "display": s.get("display", f"wayland-nori-{sid}" if sid else "wayland-1"),
                            "heads": 1 if sid == 0 else 2,
                            "apps": apps[:3],
                            "is_active": is_active,
                            "mode": active_mode if is_active else "nested-full",
                            "remote_host": fn,
                            "thumb_key": f"slot_{fn}_{sid}",
                            "overhead": "",
                            "telemetry": s.get("telemetry") or {},
                            "latency_ms": s.get("latency_ms"),
                            "build": s.get("build", ""),
                            "steer_badge_text": steer_text,
                            "steer_badge_class": "badge-busy" if r_lease else "",
                            "harness": (r_lease or {}).get("harness", ""),
                            "worktree_slug": (r_lease or {}).get("worktree_slug", ""),
                        })
                except Exception:
                    pass

        if remote_slots:
            GLib.idle_add(self._append_remote_slots, remote_slots)
            for rs in remote_slots:
                self._capture_slot_thumbnail(rs)
            # Remote head usage: one batched probe per node (two SSH
            # round-trips each), then push overhead lines to the cards.
            self._fetch_remote_overhead(remote_slots)

    def _append_remote_slots(self, remote_slots: List[Dict[str, Any]]):
        for s in remote_slots:
            self.all_slots.append(s)
            fn = s.get("node")
            if fn and fn not in self.node_filters:
                self.node_filters.append(fn)

        self.rebuild_filter_tabs()
        self.repopulate_deck()

    def _fetch_remote_overhead(self, remote_slots: List[Dict[str, Any]]):
        """Sample remote head CPU/RSS (background thread, then idle_add).

        Batches by node: one remote_head_usage() call per node covers
        all its cards. Failures leave the overhead line blank.
        """
        from zaxis_manager import remote_head_usage
        import overhead

        by_node: Dict[str, List[Dict[str, Any]]] = {}
        for s in remote_slots:
            fn = s.get("remote_host")
            if fn:
                by_node.setdefault(fn, []).append(s)
        updates: Dict[str, str] = {}
        for fn, cards in by_node.items():
            try:
                data = remote_head_usage(fn)
            except Exception:
                continue
            if "error" in data:
                continue
            by_slot = {h.get("slot"): h for h in data.get("heads", [])}
            for card in cards:
                h = by_slot.get(card.get("slot"))
                if not h or (h.get("cpu") is None and h.get("rss") is None):
                    continue
                role = "host" if card.get("slot", 0) == 0 else "nori"
                line = overhead.fmt_overhead_line(
                    [(role, {"cpu": h.get("cpu"), "rss": h.get("rss")})])
                if line:
                    updates[card.get("thumb_key", "")] = line
        if updates:
            GLib.idle_add(self._apply_remote_overhead, updates)

    def _apply_remote_overhead(self, updates: Dict[str, str]):
        for s in self.all_slots:
            line = updates.get(s.get("thumb_key", ""))
            if line:
                s["overhead"] = line
                if s.get("thumb_key", "") in self.overhead_widgets:
                    self.overhead_widgets[s["thumb_key"]].set_text(
                        self._overhead_display(s))

    def _capture_slot_thumbnail(self, slot_data: Dict[str, Any]):
        node = slot_data.get("node")
        sid = slot_data.get("slot", 0)
        thumb_key = slot_data.get("thumb_key")
        out_file = THUMBS_DIR / f"{thumb_key}.png"

        try:
            from zaxis_manager import get_local_node_name
            is_local = (node == get_local_node_name())

            if is_local:
                env = dict(os.environ)
                if sid == 0:
                    env["WAYLAND_DISPLAY"] = "wayland-head0"
                    cmd = ["grim", str(out_file)]
                else:
                    env["WAYLAND_DISPLAY"] = f"wayland-head{sid}"
                    cmd = ["grim", "-o", "headless-1", str(out_file)]
                res = subprocess.run(cmd, env=env, capture_output=True, timeout=2.0)
            else:
                # Remote capture over SSH directly piping to file
                if sid == 0:
                    remote_cmd = "WAYLAND_DISPLAY=wayland-head0 grim - 2>/dev/null"
                else:
                    remote_cmd = f"WAYLAND_DISPLAY=wayland-head{sid} grim -o headless-1 - 2>/dev/null"
                with open(out_file, "wb") as f_out:
                    subprocess.run(
                        ["ssh", "-o", "ConnectTimeout=2", node, remote_cmd],
                        stdout=f_out,
                        stderr=subprocess.DEVNULL,
                        timeout=3.0
                    )

            if out_file.exists() and out_file.stat().st_size > 1000:
                GLib.idle_add(self._update_slot_thumbnail, thumb_key, str(out_file))
        except Exception:
            pass

    def _overhead_display(self, slot_data: Dict[str, Any]) -> str:
        text = slot_data.get("overhead", "")
        return f"󰾆 {text}" if text else ""

    def _sample_local_overhead(self):
        """(Re)sample CPU/RSS for local compositor + viewer processes."""
        import overhead

        active_state = load_active_state()
        active_slot = active_state.get("active_slot")
        active_node = active_state.get("remote_host")
        entries: Dict[str, Optional[int]] = {}
        for s in self.all_slots:
            if s.get("remote_host") is not None:
                continue
            key = s.get("thumb_key", "")
            entries[f"n:{key}"] = overhead.pid_from_ipc_socket(s.get("socket"))
            sid = s.get("slot", 0)
            if sid != 0 and active_slot == sid and not active_node:
                entries[f"v:{key}"] = overhead.collect_pids_for_role_pids(
                    active_state.get("pids", [])
                )
            else:
                entries[f"v:{key}"] = None
        results, self._overhead_cache = overhead.sample_overhead(
            entries, cache=self._overhead_cache
        )
        for s in self.all_slots:
            if s.get("remote_host") is not None:
                continue
            key = s.get("thumb_key", "")
            role = "host" if s.get("slot", 0) == 0 else "nori"
            s["overhead"] = overhead.fmt_overhead_line(
                [(role, results.get(f"n:{key}")), ("view", results.get(f"v:{key}"))]
            )

    def _refresh_overhead_tick(self):
        try:
            self._sample_local_overhead()
            for s in self.all_slots:
                key = s.get("thumb_key", "")
                if key in self.overhead_widgets:
                    self.overhead_widgets[key].set_text(self._overhead_display(s))
            self._refresh_agent_pills()
            self._refresh_dev_panel()
            self._tick_count += 1
            # Remote lines would otherwise freeze at their init_data
            # sample: re-probe every Nth tick in the background so the
            # cards track throttle/focus transitions (~10s cadence).
            if (self._tick_count % REMOTE_OVERHEAD_EVERY_N_TICKS == 0
                    and not self._remote_overhead_inflight):
                remote = [s for s in self.all_slots
                          if s.get("remote_host") is not None]
                if remote:
                    self._remote_overhead_inflight = True
                    threading.Thread(
                        target=self._tick_remote_overhead,
                        args=(remote,), daemon=True).start()
        except Exception:
            pass
        return True

    def _tick_remote_overhead(self, remote_slots: List[Dict[str, Any]]):
        """Background re-probe for the tick; always clears in-flight."""
        try:
            self._fetch_remote_overhead(remote_slots)
        finally:
            self._remote_overhead_inflight = False

    def _update_slot_thumbnail(self, thumb_key: str, file_path: str):
        if thumb_key in self.thumb_widgets:
            widget = self.thumb_widgets[thumb_key]
            try:
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(file_path, 240, 135, True)
                widget.set_from_pixbuf(pixbuf)
            except Exception:
                pass

    def _on_theme_changed(self, _theme_dict=None):
        try:
            self._css_provider.load_from_data(CSS_STYLE)
        except Exception:
            pass
        self.queue_draw()

    def _on_destroy(self, *args):
        if getattr(self, "_theme_watcher", None) is not None:
            try:
                self._theme_watcher.stop()
            except Exception:
                pass
        if self.agent_client:
            try:
                self.agent_client.stop()
            except Exception:
                pass

    def _map_agents_to_slots(self) -> Dict[str, List[Dict[str, Any]]]:
        """Maps active fleet agents to slots using hybrid window and socket inspection."""
        if not self.agent_client:
            return {}
        try:
            agents = [
                a for a in self.agent_client.get_agents()
                if (a.get("state") or "").lower() not in ("dead", "stopped", "exited", "killed", "terminated")
            ]
        except Exception:
            return {}

        from zaxis_manager import get_local_node_name
        local_name = get_local_node_name()
        slot_agents: Dict[str, List[Dict[str, Any]]] = {}

        for a in agents:
            aid = str(a.get("agent_id") or a.get("id") or "")
            name = str(a.get("name") or "")
            sess = str(a.get("session_name") or "")
            sock = str(a.get("socket_name") or "")

            target_slot = None
            # Check explicit socket or session name (e.g. nori-1, nori-2)
            for prefix in ("nori-", "wayland-nori-", "slot-"):
                if prefix in sock:
                    try:
                        target_slot = int(sock.split(prefix)[-1].split(".")[0])
                        break
                    except ValueError:
                        pass
                if prefix in sess:
                    try:
                        target_slot = int(sess.split(prefix)[-1].split(".")[0])
                        break
                    except ValueError:
                        pass

            # If not resolved via socket/session, check slot windows
            if target_slot is None:
                for s in self.all_slots:
                    if s.get("node") != local_name:
                        continue
                    sid = s.get("slot", 0)
                    for w in s.get("windows", []):
                        title = str(w.get("title") or "")
                        app_id = str(w.get("app_id") or "")
                        if aid and (aid in title or aid in app_id):
                            target_slot = sid
                            break
                        if name and name in title and "working" in title:
                            target_slot = sid
                            break
                        if sess and f"worker | {sess}" in title:
                            target_slot = sid
                            break
                    if target_slot is not None:
                        break

            # Default unmapped local agents to Head 0 (Host Session)
            if target_slot is None:
                target_slot = 0

            slot_key = f"slot_{local_name}_{target_slot}"
            slot_agents.setdefault(slot_key, []).append(a)

        return slot_agents

    def _format_agent_pill(self, agents: List[Dict[str, Any]]) -> Tuple[str, str, str]:
        """Returns (markup_text, css_class, tooltip_text)."""
        if not agents:
            return ("<span alpha='60%'>⚡ No active agents</span>", "agent-pill-empty", "No active autonomous agents running in this session space.")

        running_cnt = sum(1 for a in agents if (a.get("state") or "").lower() == "running")
        paused_cnt = sum(1 for a in agents if (a.get("state") or "").lower() in ("paused", "waiting_approval", "waiting_input"))
        total = len(agents)

        parts = []
        if running_cnt:
            parts.append(f"{running_cnt} running")
        if paused_cnt:
            parts.append(f"{paused_cnt} paused")
        other_cnt = total - running_cnt - paused_cnt
        if other_cnt > 0:
            parts.append(f"{other_cnt} idle")

        summary_str = " · ".join(parts) if parts else f"{total} active"
        css_class = "agent-pill-running" if running_cnt > 0 else "agent-pill-paused"
        markup = f"<b>⚡ {total} Agent{'s' if total > 1 else ''}</b> <span size='small' alpha='85%'>({summary_str})</span>"

        tooltip_lines = [f"Active Fleet in Slot ({total}):"]
        for a in agents:
            aname = a.get("name") or "Agent"
            arole = a.get("role") or "WORKER"
            astate = (a.get("state") or "running").upper()
            art = a.get("runtime_seconds", 0)
            tooltip_lines.append(f" • {aname} ({arole}) [{astate}] — ⏱ {int(art)}s")
        tooltip = "\n".join(tooltip_lines)

        return (markup, css_class, tooltip)

    def _refresh_agent_pills(self):
        """Updates agent pills for all visible slot cards."""
        try:
            slot_agents = self._map_agents_to_slots()
            for s in self.filtered_slots:
                k = s.get("thumb_key")
                lbl = self.agent_pill_widgets.get(k)
                if not lbl:
                    continue
                agents = slot_agents.get(k, [])
                if not agents and s.get("worktree_slug"):
                    slug = s.get("worktree_slug")
                    harness = s.get("harness") or "agent"
                    task = s.get("task")
                    task_str = f" #{task}" if task else ""
                    markup = f"<b>⚡ wt/{slug}</b> <span size='small' alpha='85%'>({harness}{task_str})</span>"
                    css_cls = "agent-pill-running"
                    tooltip = f"Paired Worktree: wt/{slug}\nHarness: {harness}\nTask: #{task}\nPath: {s.get('worktree_path')}"
                else:
                    markup, css_cls, tooltip = self._format_agent_pill(agents)
                lbl.set_markup(markup)
                lbl.set_tooltip_text(tooltip)
                ctx = lbl.get_style_context()
                for cls_name in ("agent-pill-running", "agent-pill-paused", "agent-pill-empty"):
                    ctx.remove_class(cls_name)
                ctx.add_class(css_cls)
        except Exception:
            pass

    def on_key_press(self, widget, event):
        keyval = event.keyval
        name = Gdk.keyval_name(keyval)

        if getattr(self, "dev_cmd_entry", None) and self.dev_cmd_entry.has_focus():
            if name == "Escape":
                self.set_focus(None)
                return True
            return False

        if name in ("Escape", "q"):
            Gtk.main_quit()
            return True
        elif name in ("0", "grave"):
            self.action_detach()
            return True
        elif name in ("1", "2", "3", "4", "5", "6", "7", "8", "9"):
            slot_num = int(name)
            for s in self.filtered_slots:
                if s.get("slot") == slot_num:
                    self.action_attach(s)
                    return True
        elif name in ("s", "S"):
            if 0 <= self.selected_idx < len(self.filtered_slots):
                s = self.filtered_slots[self.selected_idx]
                self.action_screenshot(s)
            return True
        elif name in ("i", "I"):
            if 0 <= self.selected_idx < len(self.filtered_slots):
                s = self.filtered_slots[self.selected_idx]
                self.action_toggle_steer(s)
            return True
        elif name in ("w", "W"):
            if 0 <= self.selected_idx < len(self.filtered_slots):
                s = self.filtered_slots[self.selected_idx]
                self.action_open_worktree(s)
            return True
        elif name in ("n", "N"):
            self.cycle_filter()
            return True
        elif name in ("v", "V"):
            self.toggle_dev_panel()
            return True
        elif name == "colon":
            if not getattr(self, "dev_open", False):
                self.toggle_dev_panel()
            self.dev_cmd_entry.grab_focus()
            return True
        elif name in ("Left", "h"):
            self.select_slot(self.selected_idx - 1)
            return True
        elif name in ("Right", "l", "Tab"):
            self.select_slot(self.selected_idx + 1)
            return True
        elif name in ("Return", "space"):
            if 0 <= self.selected_idx < len(self.filtered_slots):
                s = self.filtered_slots[self.selected_idx]
                if s.get("slot") == 0:
                    self.action_detach()
                else:
                    self.action_attach(s)
            return True
        elif name == "f":
            if 0 <= self.selected_idx < len(self.filtered_slots):
                s = self.filtered_slots[self.selected_idx]
                self.action_attach(s, mode="nested-full")
            return True
        elif name == "d":
            self.action_detach()
            return True

        return False


def parse_args(
    argv: Optional[List[str]] = None,
    prog_name: Optional[str] = None,
) -> argparse.Namespace:
    """Parse CLI flags; invoking as `zaxis` defaults to opening the Dev panel."""
    invoked = Path(prog_name or sys.argv[0]).name
    parser = argparse.ArgumentParser(
        prog=invoked or "zaxis-menu",
        description="PiX OS Z-Axis Mobility & Dev Diagnostics Menu",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dev",
        dest="dev",
        action="store_true",
        default=None,
        help="Open with the Developer & Monitoring diagnostics panel expanded",
    )
    group.add_argument(
        "--no-dev",
        dest="dev",
        action="store_false",
        help="Open with the Developer & Monitoring diagnostics panel collapsed",
    )
    args = parser.parse_args(argv)
    if args.dev is None:
        args.dev = (invoked == "zaxis")
    return args


def main():
    args = parse_args()
    win = ZAxisMenuWindow(open_dev=False)
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    win.dev_scroll.hide()
    if args.dev:
        win.toggle_dev_panel()
    Gtk.main()


if __name__ == "__main__":
    main()
