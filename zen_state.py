#!/usr/bin/env python3
"""zen_state.py — Centralized PiX OS Zen & Focus State Controller.

Single source of truth for:
- Canonical zen modes: normal -> full -> zen -> super-zen -> normal
- Surface visibility matrix (topbar, zen-overlay, dock/bottom-bar/pocket)
- Unified focus state persistence (~/.cache/niri-zen-mode, ~/.cache/pixos-focus-state.json)
- Waybar / CLI status payloads and live transition orchestration
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

ZEN_MODES = ("normal", "full", "zen", "super-zen")
ZEN_HIDDEN_DOCK_MODES = ("zen", "super-zen")

ZEN_ICONS = {
    "normal": "󰛐",
    "full": "󰓹",
    "zen": "󰚀",
    "super-zen": "󱐋",
}

ZEN_LABELS = {
    "normal": "Normal",
    "full": "Full (Maximized)",
    "zen": "Zen (Focus, DND)",
    "super-zen": "Super Zen (Deep Focus, No Bar)",
}

FOCUS_TO_ZEN = {
    "idle": "normal",
    "break": "normal",
    "focus": "zen",
    "deep_focus": "super-zen",
}

ZEN_TO_FOCUS = {
    "normal": "idle",
    "full": "idle",
    "zen": "focus",
    "super-zen": "deep_focus",
}


def cache_file() -> str:
    """Return path to the zen-mode cache file (honors test env overrides)."""
    override = os.environ.get("PIXOS_ZEN_CACHE") or os.environ.get("ZEN_OVERLAY_CACHE")
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser("~/.cache/niri-zen-mode")


def focus_state_file() -> str:
    """Return path to the unified focus-state JSON file."""
    override = os.environ.get("PIXOS_FOCUS_STATE_FILE")
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser("~/.cache/pixos-focus-state.json")


def get_zen_mode(cache_path: Optional[str] = None) -> str:
    """Read the current zen mode, defaulting safely to 'normal'."""
    path = os.path.expanduser(cache_path) if cache_path else cache_file()
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                mode = f.read().strip()
            if mode in ZEN_MODES:
                return mode
        except Exception:
            pass
    return "normal"


def save_zen_mode(mode: str, cache_path: Optional[str] = None) -> str:
    """Persist a validated zen mode to cache."""
    if mode not in ZEN_MODES:
        raise ValueError(f"Invalid zen mode: {mode!r}; expected one of {ZEN_MODES}")
    path = os.path.expanduser(cache_path) if cache_path else cache_file()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        f.write(mode + "\n")
    return mode


def next_zen_mode(current: Optional[str] = None) -> str:
    """Return the next mode in normal -> full -> zen -> super-zen -> normal."""
    cur = current if current in ZEN_MODES else get_zen_mode()
    idx = ZEN_MODES.index(cur)
    return ZEN_MODES[(idx + 1) % len(ZEN_MODES)]


def is_zen_hidden_mode(mode: Optional[str] = None, cache_path: Optional[str] = None) -> bool:
    """True when dock, bottom-bar, and pocket surfaces should be hidden."""
    resolved = mode if mode is not None else get_zen_mode(cache_path=cache_path)
    return resolved in ZEN_HIDDEN_DOCK_MODES


def get_focus_state(
    cache_path: Optional[str] = None,
    focus_path: Optional[str] = None,
) -> dict:
    """Return the unified focus state dictionary."""
    fpath = os.path.expanduser(focus_path) if focus_path else focus_state_file()
    if os.path.exists(fpath):
        try:
            with open(fpath, "r") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("state") in FOCUS_TO_ZEN:
                return data
        except Exception:
            pass
    current_zen = get_zen_mode(cache_path=cache_path)
    state = ZEN_TO_FOCUS.get(current_zen, "idle")
    return {
        "state": state,
        "zen_mode": current_zen,
        "mute_sounds": (state == "deep_focus"),
    }


def save_focus_state(
    state: str,
    zen_mode: Optional[str] = None,
    focus_path: Optional[str] = None,
) -> dict:
    """Persist the unified focus state (`idle|focus|deep_focus|break`) to cache."""
    resolved_state = state if state in FOCUS_TO_ZEN else "idle"
    resolved_zen = zen_mode if zen_mode in ZEN_MODES else FOCUS_TO_ZEN[resolved_state]
    payload = {
        "state": resolved_state,
        "zen_mode": resolved_zen,
        "mute_sounds": (resolved_state == "deep_focus"),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    fpath = os.path.expanduser(focus_path) if focus_path else focus_state_file()
    os.makedirs(os.path.dirname(fpath) or ".", exist_ok=True)
    try:
        with open(fpath, "w") as f:
            json.dump(payload, f)
    except Exception as e:
        print(f"Error saving focus state: {e}", file=sys.stderr)
    return payload


def status_payload(
    cache_path: Optional[str] = None,
    focus_path: Optional[str] = None,
) -> dict:
    """Build the canonical Waybar / CLI status JSON payload."""
    current = get_zen_mode(cache_path=cache_path)
    focus_info = get_focus_state(cache_path=cache_path, focus_path=focus_path)
    return {
        "text": ZEN_ICONS.get(current, ZEN_ICONS["normal"]),
        "class": current,
        "mode": current,
        "focus_state": focus_info.get("state", "idle"),
        "mute_sounds": bool(focus_info.get("mute_sounds")),
        "tooltip": (
            f"Zen Mode Status: {ZEN_LABELS.get(current, 'Normal')} "
            f"({focus_info.get('state', 'idle')})\n"
            "Hotkey: Super+Ctrl+Z\n"
            "Click: Cycle modes"
        ),
    }


def resolve_slot(slot: Optional[int] = None) -> Optional[int]:
    """Resolve target nori slot from explicit arg or environment."""
    if slot is not None:
        return slot
    raw_slot = os.environ.get("NORI_HEADLESS_SLOT") or os.environ.get("PIXOS_HEAD")
    if raw_slot and str(raw_slot).isdigit():
        return int(raw_slot)
    return None


def _get_surface_manager():
    atop_dir = str(Path(__file__).resolve().parent)
    if atop_dir not in sys.path:
        sys.path.insert(0, atop_dir)
    try:
        import surface_manager
        return surface_manager
    except Exception:
        return None


def _default_notify(summary: str, body: str, replace_id: str = "9902") -> None:
    if shutil.which("notify-send"):
        try:
            subprocess.run(
                ["notify-send", "-r", replace_id, "-t", "2000", summary, body],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass


def _cleanup_zen_overlay(slot: Optional[int], mgr) -> None:
    if mgr is not None:
        try:
            mgr.kill_surface("zen-overlay", slot=slot)
        except Exception:
            pass
    pid_file = "/tmp/zen-overlay.pid"
    if os.path.exists(pid_file):
        try:
            with open(pid_file, "r") as f:
                pid = int(f.read().strip())
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.05)
        except Exception:
            pass
        try:
            if os.path.exists(pid_file):
                os.remove(pid_file)
        except Exception:
            pass


def _ensure_topbar(slot: Optional[int], mgr) -> None:
    _cleanup_zen_overlay(slot, mgr)
    if mgr is not None:
        mgr.spawn_surface("topbar", slot=slot)
    else:
        subprocess.run(
            ["systemctl", "--user", "start", "--no-block", "waybar"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _wake_bottom_bar() -> None:
    sock_path = os.path.expanduser("~/.config/pixos/bottom-bar.sock")
    if not os.path.exists(sock_path):
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            s.connect(sock_path)
            s.sendall(b'{"op":"restack"}\n')
    except Exception:
        pass


def _default_layout_updater(gaps: int, borders_off: bool = False, mode: str = "normal") -> None:
    scripts_dir = str(Path(__file__).resolve().parents[2] / "system" / "configuration" / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        mod = __import__("toggle-zen-mode")
        mod.update_niri_layout(gaps, borders_off=borders_off, mode=mode)
    except Exception as e:
        print(f"Error updating layout config: {e}", file=sys.stderr)


def apply_zen_mode(
    mode: str,
    slot: Optional[int] = None,
    focus_state: Optional[str] = None,
    layout_updater: Optional[Callable[..., None]] = None,
    notify_fn: Optional[Callable[[str, str], None]] = None,
    surface_mgr=None,
) -> str:
    """Apply a zen mode across cache, surfaces, Niri layout, DND, and widgets."""
    if mode not in ZEN_MODES:
        raise ValueError(f"Invalid zen mode: {mode!r}")

    resolved_slot = resolve_slot(slot)
    mgr = surface_mgr if surface_mgr is not None else _get_surface_manager()
    notify = notify_fn if notify_fn is not None else _default_notify
    update_layout = layout_updater if layout_updater is not None else _default_layout_updater

    previous = get_zen_mode()
    save_zen_mode(mode)
    try:
        zen_overlay_dir = str(Path(__file__).resolve().parents[2] / "desktop" / "surfaces" / "huds" / "zen_overlay")
        if zen_overlay_dir not in sys.path:
            sys.path.insert(0, zen_overlay_dir)
        import zen_overlay
        zen_overlay.sync_zen_atmosphere(previous, mode)
    except Exception:
        pass

    resolved_focus = focus_state if focus_state in FOCUS_TO_ZEN else ZEN_TO_FOCUS.get(mode, "idle")
    save_focus_state(resolved_focus, zen_mode=mode)

    if mode == "normal":
        _ensure_topbar(resolved_slot, mgr)
        update_layout(8, borders_off=False, mode="normal")
        subprocess.run(["swaync-client", "-d", "off"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if resolved_focus == "break":
            notify("󰒲 Break Mode", "Break active (Waybar visible, notifications enabled).")
        else:
            notify("󰛐 Zen Mode", "Normal layout activated.")
    elif mode == "full":
        _ensure_topbar(resolved_slot, mgr)
        update_layout(8, borders_off=False, mode="full")
        subprocess.run(["swaync-client", "-d", "off"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        notify("󰓹 Zen Mode", "Full mode activated (Waybar visible, maximized layout).")
    elif mode == "zen":
        _ensure_topbar(resolved_slot, mgr)
        update_layout(8, borders_off=False, mode="zen")
        subprocess.run(["swaync-client", "-d", "on"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        notify("󰚀 Focus Mode", "Focus mode activated (Waybar visible, dock hidden, DND active).")
    elif mode == "super-zen":
        _cleanup_zen_overlay(resolved_slot, mgr)
        if mgr is not None:
            mgr.spawn_surface("zen-overlay", slot=resolved_slot)
            mgr.kill_surface("topbar", slot=resolved_slot)
        else:
            subprocess.Popen(
                [sys.executable, os.path.expanduser("~/.local/bin/zen-overlay.py"), "daemon"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            subprocess.run(["systemctl", "--user", "stop", "--no-block", "waybar"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["pkill", "-x", "waybar"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        update_layout(0, borders_off=True, mode="super-zen")
        subprocess.run(["swaync-client", "-d", "on"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        notify("󱐋 Deep Focus", "Deep Focus (Super Zen) activated (Waybar hidden, alerts muted).")

    if resolved_slot in (None, 0):
        _wake_bottom_bar()

    if mode in ("normal", "full", "zen") and previous in ("normal", "full", "zen"):
        for sig in ("-RTMIN+13", "-RTMIN+12"):
            try:
                subprocess.run(["pkill", sig, "waybar"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass

    try:
        pid_file = "/tmp/niri-stylus-window-sync.pid"
        if os.path.exists(pid_file):
            with open(pid_file, "r") as f:
                pid = int(f.read().strip())
            os.kill(pid, signal.SIGUSR1)
    except Exception:
        pass

    return mode


def cycle_zen_mode(
    slot: Optional[int] = None,
    layout_updater: Optional[Callable[..., None]] = None,
    notify_fn: Optional[Callable[[str, str], None]] = None,
    surface_mgr=None,
) -> str:
    """Cycle normal -> full -> zen -> super-zen -> normal."""
    nxt = next_zen_mode()
    return apply_zen_mode(
        nxt,
        slot=slot,
        layout_updater=layout_updater,
        notify_fn=notify_fn,
        surface_mgr=surface_mgr,
    )


def set_focus_state(
    state: str,
    slot: Optional[int] = None,
    layout_updater: Optional[Callable[..., None]] = None,
    notify_fn: Optional[Callable[[str, str], None]] = None,
    surface_mgr=None,
) -> bool:
    """Apply a unified focus state (idle | focus | deep_focus | break)."""
    normalized = str(state or "idle").strip().lower().replace("-", "_")
    if normalized not in FOCUS_TO_ZEN:
        print(f"Invalid focus state: {state}", file=sys.stderr)
        return False
    apply_zen_mode(
        FOCUS_TO_ZEN[normalized],
        slot=slot,
        focus_state=normalized,
        layout_updater=layout_updater,
        notify_fn=notify_fn,
        surface_mgr=surface_mgr,
    )
    return True
