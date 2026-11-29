#!/usr/bin/env python3
"""zaxis_hud.py — Live Z-Axis Compositor Overlay for Mod+Z / Mod+Shift+Z.

Renders a 60fps GTK3 + GtkLayerShell (Layer.OVERLAY, KeyboardMode.NONE)
centered depth-stack carousel on the host compositor showing Back (prev),
Active (center, popped forward in Z), and Forward (next) options for both:
  - mode="socket": Mod+Z / Mod+Ctrl+Z cycling heads/slots on node:current
  - mode="node":   Mod+Shift+Z / Mod+Ctrl+Alt+Z cycling physical fleet nodes

Runs as a lightweight persistent daemon on $XDG_RUNTIME_DIR/atop-zaxis-hud.sock
so every keypress triggers an instant (<16ms) animated transition without
stealing keyboard focus, with optional debounced commit for remote nodes.
"""

import argparse
import json
import math
import os
import socket
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple


HUD_WIDTH = 860
HUD_HEIGHT = 280
CARD_W = 248
CARD_H = 144
HOLD_MS = 900
ANIM_MS = 250.0
FADE_MS = 180.0


def hud_socket_path() -> str:
    run_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(run_dir, "atop-zaxis-hud.sock")


def atop_view_status_path() -> str:
    """Return path to the atop viewer/throttle status JSON file."""
    override = os.environ.get("PIXOS_ATOP_VIEW_STATUS_FILE", "").strip()
    if override:
        return override
    run_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(run_dir, "pixos-atop-view-status.json")


def read_atop_view_status(path: Optional[str] = None) -> Dict[str, Any]:
    """Read /run/user/<uid>/pixos-atop-view-status.json safely.

    Returns ``{"updated_ts": float, "sessions": [...]}``; never raises on
    missing or malformed files.
    """
    target = path or atop_view_status_path()
    empty: Dict[str, Any] = {"updated_ts": 0.0, "sessions": []}
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return empty
    if not isinstance(data, dict):
        return empty
    raw_sessions = data.get("sessions")
    sessions = [s for s in raw_sessions if isinstance(s, dict)] if isinstance(raw_sessions, list) else []
    try:
        updated_ts = float(data.get("updated_ts") or 0.0)
    except (TypeError, ValueError):
        updated_ts = 0.0
    return {"updated_ts": updated_ts, "sessions": sessions}


def format_view_throttle_badge(session: Optional[Dict[str, Any]]) -> str:
    """Format a compact viewer/throttle badge from a view-status session dict.

    Examples: ``60Hz LAN``, ``SLOW 2Hz TS``, ``FROZEN``, ``HOLD``.
    """
    if not session or not isinstance(session, dict):
        return ""

    view_state = str(session.get("view_state") or "").strip().lower()
    if bool(session.get("agent_hold")) or view_state == "hold":
        return "HOLD"

    throttled = bool(session.get("throttled"))
    fps_raw = session.get("fps")
    try:
        fps_val = float(fps_raw) if fps_raw is not None else 0.0
    except (TypeError, ValueError):
        fps_val = 0.0

    if view_state in ("frozen", "unviewed-frozen") or (
        throttled and fps_val <= 0.0 and view_state not in ("slow", "unviewed-slow")
    ):
        return "FROZEN"

    raw_transport = str(session.get("transport") or "").strip().upper()
    transport = {
        "TAILSCALE": "TS",
        "TAILNET": "TS",
        "DIRECT": "LAN",
        "WAYPIPE": "WP",
    }.get(raw_transport, raw_transport)

    fps_str = f"{int(round(fps_val))}Hz" if fps_val > 0.0 else ""

    if view_state in ("slow", "unviewed-slow", "throttled") or throttled:
        parts = ["SLOW"]
        if fps_str:
            parts.append(fps_str)
        if transport:
            parts.append(transport)
        return " ".join(parts)

    parts = []
    if fps_str:
        parts.append(fps_str)
    if transport:
        parts.append(transport)
    if parts:
        return " ".join(parts)
    if view_state:
        return view_state.upper()
    return ""


def _match_session_for_item(
    item: Dict[str, Any],
    status_data: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Find the view-status session entry corresponding to a HUD card item."""
    if not status_data or not isinstance(status_data, dict):
        return None
    sessions = status_data.get("sessions") or []
    if not sessions:
        return None
    item_name = str(item.get("session") or item.get("name") or "").strip()
    item_slot = item.get("slot")
    item_host = str(item.get("host") or item.get("node") or "").strip()
    for sess in sessions:
        if item_name and str(sess.get("name") or "").strip() == item_name:
            return sess
    for sess in sessions:
        if item_slot is not None and sess.get("slot") == item_slot:
            sess_host = str(sess.get("host") or "").strip()
            if not item_host or not sess_host or sess_host == item_host:
                return sess
    return None


def send_oversight_pill(text: str = "", tone: str = "locked", hide: bool = False) -> bool:
    """Show or hide the subtle top-center Oversight Pill on the HUD daemon."""
    if "unittest" in sys.modules:
        return False
    payload: Dict[str, Any] = {"action": "oversight", "hide": bool(hide)}
    if not hide:
        payload["text"] = text
        payload["tone"] = tone
    return bool(send_hud_update(payload, spawn_if_missing=not hide))


def _ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def _wrapped_delta(idx: int, pos: float, n: int) -> float:
    """Shortest signed cyclic distance from scroll_pos to idx in [-n/2, n/2]."""
    if n <= 0:
        return 0.0
    d = (idx - pos) % n
    if d > n / 2.0:
        d -= n
    return d


def compute_z_cards(
    items: List[Dict[str, Any]],
    scroll_pos: float,
    width: int = HUD_WIDTH,
    height: int = HUD_HEIGHT,
    fade_alpha: float = 1.0,
) -> List[Dict[str, Any]]:
    """Compute Z-axis perspective geometry for visible cards, sorted back-to-front.

    Pure function (no GTK/Cairo dependency) so layout math is unit-testable.
    """
    n = len(items)
    if n == 0:
        return []
    cx = width / 2.0
    cy = height / 2.0 + 16.0
    max_vis = min(n, 5)
    half_span = (max_vis - 1) / 2.0

    cards: List[Dict[str, Any]] = []
    for idx, item in enumerate(items):
        d = _wrapped_delta(idx, scroll_pos, n)
        if abs(d) > half_span + 0.65 and n > 2:
            continue
        z = 1.0 / (1.0 + 0.42 * abs(d))
        x = cx + d * 212.0 * (0.76 + 0.24 * z)
        y = cy + abs(d) * 16.0
        alpha = max(0.0, 1.0 - 0.36 * abs(d)) * max(0.0, min(1.0, fade_alpha))
        if alpha <= 0.01:
            continue
        cards.append({
            "index": idx,
            "item": item,
            "delta": d,
            "z": z,
            "scale": z,
            "x": x,
            "y": y,
            "alpha": alpha,
            "is_center": abs(d) < 0.35,
            "role": "active" if abs(d) < 0.35 else ("back" if d < 0 else "forward"),
        })

    # Draw back-to-front so the active Z=1.0 card overlaps receded neighbors.
    cards.sort(key=lambda c: abs(c["delta"]), reverse=True)
    return cards


def send_hud_update(payload: Dict[str, Any], spawn_if_missing: bool = True) -> bool:
    """Send a Z-axis HUD update to the running daemon (<1ms), auto-spawning if needed."""
    sock_path = hud_socket_path()
    msg = (json.dumps(payload) + "\n").encode("utf-8")

    def _try_send() -> bool:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.25)
        try:
            s.connect(sock_path)
            s.sendall(msg)
            return True
        except OSError:
            return False
        finally:
            try:
                s.close()
            except OSError:
                pass

    if _try_send():
        return True
    if not spawn_if_missing:
        return False

    try:
        subprocess.Popen(
            [sys.executable, os.path.realpath(__file__), "--daemon"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        return False

    # Give daemon up to 1.0s to import GTK3 + bind socket on cold start.
    for _ in range(40):
        time.sleep(0.025)
        if _try_send():
            return True
    return False


def _rounded_rect(ctx, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2.0, h / 2.0)
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()


class ZAxisHudDaemon:
    """GTK3 + GtkLayerShell overlay daemon rendering the centered Z-axis stack."""

    def __init__(self) -> None:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import Gtk, Gdk, GLib, GtkLayerShell
        import cairo

        self.Gtk = Gtk
        self.Gdk = Gdk
        self.GLib = GLib
        self.cairo = cairo

        self.win = Gtk.Window()
        self.win.set_decorated(False)
        self.win.set_app_paintable(True)
        self.win.set_default_size(HUD_WIDTH, HUD_HEIGHT)

        screen = self.win.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.win.set_visual(visual)

        GtkLayerShell.init_for_window(self.win)
        GtkLayerShell.set_layer(self.win, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_keyboard_mode(self.win, GtkLayerShell.KeyboardMode.NONE)
        GtkLayerShell.set_namespace(self.win, "atop-zaxis-hud")

        self.area = Gtk.DrawingArea()
        self.area.set_size_request(HUD_WIDTH, HUD_HEIGHT)
        self.area.connect("draw", self._on_draw)
        self.win.add(self.area)

        # Click-through: never intercept pointer events from the session.
        self.win.connect("realize", self._on_realize)

        self.mode = "socket"
        self.node = "local"
        self.items: List[Dict[str, Any]] = []
        self.active_index = 0
        self.start_pos = 0.0
        self.target_pos = 0.0
        self.scroll_pos = 0.0
        self.anim_start_ms = 0.0
        self.hide_after_ms = 0.0
        self.fade_alpha = 0.0
        self._tick_id: Optional[int] = None
        self._commit_timer_id: Optional[int] = None
        self._pending_commit_cmd: Optional[List[str]] = None
        self._server_sock: Optional[socket.socket] = None
        self._thumb_cache: Dict[str, Tuple[float, Any, float]] = {}
        self._view_status: Dict[str, Any] = {"updated_ts": 0.0, "sessions": []}

        # Subtle top-center Oversight Pill (click-through, Layer.OVERLAY)
        self.pill_text = ""
        self.pill_tone = "locked"
        self._pill_hide_id: Optional[int] = None
        self.pill_win = Gtk.Window()
        self.pill_win.set_decorated(False)
        self.pill_win.set_app_paintable(True)
        self.pill_win.set_default_size(460, 32)
        if visual is not None:
            self.pill_win.set_visual(visual)
        GtkLayerShell.init_for_window(self.pill_win)
        GtkLayerShell.set_layer(self.pill_win, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_keyboard_mode(self.pill_win, GtkLayerShell.KeyboardMode.NONE)
        GtkLayerShell.set_anchor(self.pill_win, GtkLayerShell.Edge.TOP, True)
        GtkLayerShell.set_margin(self.pill_win, GtkLayerShell.Edge.TOP, 10)
        GtkLayerShell.set_namespace(self.pill_win, "atop-zaxis-oversight-pill")
        self.pill_area = Gtk.DrawingArea()
        self.pill_area.set_size_request(460, 32)
        self.pill_area.connect("draw", self._on_draw_pill)
        self.pill_win.add(self.pill_area)
        self.pill_win.connect("realize", self._on_realize)

    def _on_realize(self, widget) -> None:
        try:
            region = self.cairo.Region()
            widget.input_shape_combine_region(region)
        except Exception:
            pass

    def _get_thumb_surface(self, path: Optional[str]):
        if not path:
            return None
        # Stat at most every 250ms per path: this runs per card per frame.
        now = time.monotonic()
        cached = self._thumb_cache.get(path)
        if cached and now - cached[2] < 0.25:
            return cached[1]
        try:
            st = os.stat(path)
        except OSError:
            self._thumb_cache[path] = (0.0, None, now)
            return None
        if cached and cached[0] == st.st_mtime:
            self._thumb_cache[path] = (cached[0], cached[1], now)
            return cached[1]
        surf = None
        if st.st_size > 0:
            try:
                surf = self.cairo.ImageSurface.create_from_png(path)
            except Exception:
                surf = None  # cache the failure too; never re-decode per frame
        self._thumb_cache[path] = (st.st_mtime, surf, now)
        return surf

    def _cancel_commit(self) -> None:
        if self._commit_timer_id is not None:
            try:
                self.GLib.source_remove(self._commit_timer_id)
            except Exception:
                pass
            self._commit_timer_id = None
        self._pending_commit_cmd = None

    def _fire_commit(self) -> bool:
        self._commit_timer_id = None
        cmd = self._pending_commit_cmd
        self._pending_commit_cmd = None
        if cmd:
            try:
                subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except Exception:
                pass
        return False

    def apply_payload(self, data: Dict[str, Any]) -> None:
        if data.get("action") == "oversight":
            if self._pill_hide_id is not None:
                try:
                    self.GLib.source_remove(self._pill_hide_id)
                except Exception:
                    pass
                self._pill_hide_id = None
            if data.get("hide"):
                self.pill_win.hide()
                return
            self.pill_text = str(data.get("text") or "")
            self.pill_tone = str(data.get("tone") or "locked")
            self.pill_win.show_all()
            self.pill_area.queue_draw()
            if self.pill_tone == "steer":
                self._pill_hide_id = self.GLib.timeout_add(2200, self._hide_pill_once)
            return

        if data.get("action") == "hide":
            self._cancel_commit()
            self.fade_alpha = 0.0
            self.win.hide()
            return

        items = data.get("items") or []
        if not items:
            return
        self._view_status = read_atop_view_status()
        n = len(items)
        new_mode = str(data.get("mode") or "socket")
        new_idx = int(data.get("active_index") or 0) % n
        prev_idx = data.get("prev_index")
        direction = int(data.get("direction") or 1)

        was_visible = self.win.get_visible() and self.fade_alpha > 0.05 and new_mode == self.mode
        if was_visible and len(self.items) == n:
            cur = self.scroll_pos
        elif prev_idx is not None:
            cur = float(int(prev_idx) % n)
        else:
            cur = float((new_idx - direction) % n)

        # Compute shortest directional target from cur so wrap-around animates smoothly.
        delta = (new_idx - cur) % n
        if direction >= 0 and delta == 0 and new_idx != int(round(cur)) % n:
            delta = n
        elif direction < 0 and delta > 0:
            delta -= n
        elif direction >= 0 and delta > n / 2.0 and n > 2:
            delta -= n

        self.mode = new_mode
        self.node = str(data.get("node") or "local")
        self.items = items
        self.active_index = new_idx
        self.start_pos = cur
        self.target_pos = cur + delta
        self.scroll_pos = cur
        now_ms = time.monotonic() * 1000.0
        self.anim_start_ms = now_ms
        self.hide_after_ms = now_ms + HOLD_MS
        self.fade_alpha = 1.0

        # Debounced commit (used for Mod+Shift+Z / Mod+Ctrl+Alt+Z node cycling).
        self._cancel_commit()
        commit_ms = int(data.get("commit_after_ms") or 0)
        commit_cmd = data.get("commit_cmd")
        if commit_ms > 0 and isinstance(commit_cmd, list) and commit_cmd:
            self._pending_commit_cmd = [str(x) for x in commit_cmd]
            self._commit_timer_id = self.GLib.timeout_add(commit_ms, self._fire_commit)

        self.win.show_all()
        if self._tick_id is None:
            self._tick_id = self.area.add_tick_callback(self._on_frame)
        self.area.queue_draw()

    def _on_frame(self, widget, clock) -> bool:
        keep = self._on_tick()
        if not keep:
            self._tick_id = None
        return keep

    def _on_tick(self) -> bool:
        now_ms = time.monotonic() * 1000.0
        t = (now_ms - self.anim_start_ms) / ANIM_MS
        eased = _ease_out_cubic(t)
        self.scroll_pos = self.start_pos + (self.target_pos - self.start_pos) * eased

        if now_ms >= self.hide_after_ms:
            fade_t = (now_ms - self.hide_after_ms) / FADE_MS
            self.fade_alpha = max(0.0, 1.0 - fade_t)
            if self.fade_alpha <= 0.0:
                self.win.hide()
                return False

        self.area.queue_draw()
        return True

    def _on_draw(self, widget, ctx) -> bool:
        ctx.set_operator(self.cairo.OPERATOR_SOURCE)
        ctx.set_source_rgba(0, 0, 0, 0)
        ctx.paint()
        ctx.set_operator(self.cairo.OPERATOR_OVER)

        if not self.items or self.fade_alpha <= 0.01:
            return False

        # Accent palette: cyan for socket/head cycle, violet for fleet node cycle.
        if self.mode == "node":
            acc = (0.65, 0.55, 0.98)
            header_text = f"Z-AXIS  ·  FLEET NODES  ({len(self.items)})"
        else:
            acc = (0.35, 0.84, 1.0)
            node_tag = "local" if self.node in ("local", "", None) else f"@{self.node}"
            header_text = f"Z-AXIS  ·  HEADS [{node_tag}]"

        # Top header pill
        ctx.save()
        _rounded_rect(ctx, HUD_WIDTH / 2.0 - 160, 12, 320, 28, 14)
        ctx.set_source_rgba(0.06, 0.08, 0.12, 0.88 * self.fade_alpha)
        ctx.fill_preserve()
        ctx.set_source_rgba(acc[0], acc[1], acc[2], 0.50 * self.fade_alpha)
        ctx.set_line_width(1.2)
        ctx.stroke()

        ctx.select_font_face("Sans", self.cairo.FONT_SLANT_NORMAL, self.cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(11.5)
        ext = ctx.text_extents(header_text)
        ctx.set_source_rgba(acc[0], acc[1], acc[2], 0.96 * self.fade_alpha)
        ctx.move_to(HUD_WIDTH / 2.0 - ext.width / 2.0, 30)
        ctx.show_text(header_text)
        ctx.restore()

        cards = compute_z_cards(self.items, self.scroll_pos, HUD_WIDTH, HUD_HEIGHT, self.fade_alpha)
        for c in cards:
            self._draw_card(ctx, c, acc)
        return False

    def _draw_card(self, ctx, c: Dict[str, Any], acc) -> None:
        item = c["item"]
        scale = c["scale"]
        alpha = c["alpha"]
        is_center = c["is_center"]
        role = c["role"]

        ctx.save()
        ctx.translate(c["x"], c["y"])
        ctx.scale(scale, scale)

        x0, y0 = -CARD_W / 2.0, -CARD_H / 2.0

        # Depth shadow
        _rounded_rect(ctx, x0 + 2, y0 + 8, CARD_W, CARD_H, 16)
        ctx.set_source_rgba(0.0, 0.0, 0.0, (0.50 if is_center else 0.28) * alpha)
        ctx.fill()

        # Glass card base
        _rounded_rect(ctx, x0, y0, CARD_W, CARD_H, 16)
        if is_center:
            ctx.set_source_rgba(0.08, 0.11, 0.17, 0.94 * alpha)
        else:
            ctx.set_source_rgba(0.06, 0.08, 0.13, 0.86 * alpha)
        ctx.fill()

        # Cached thumbnail preview inside card (clipped to rounded rect)
        thumb_surf = self._get_thumb_surface(item.get("thumb"))
        if thumb_surf is not None and thumb_surf.get_width() > 0 and thumb_surf.get_height() > 0:
            ctx.save()
            _rounded_rect(ctx, x0, y0, CARD_W, CARD_H, 16)
            ctx.clip()
            sx = CARD_W / float(thumb_surf.get_width())
            sy = CARD_H / float(thumb_surf.get_height())
            sc = max(sx, sy)
            ctx.translate(-thumb_surf.get_width() * sc / 2.0, -thumb_surf.get_height() * sc / 2.0)
            ctx.scale(sc, sc)
            ctx.set_source_surface(thumb_surf, 0, 0)
            ctx.paint_with_alpha((0.42 if is_center else 0.25) * alpha)
            ctx.restore()
            # Dark gradient scrim for crisp text legibility
            _rounded_rect(ctx, x0, y0, CARD_W, CARD_H, 16)
            ctx.set_source_rgba(0.05, 0.07, 0.11, (0.52 if is_center else 0.62) * alpha)
            ctx.fill()

        # Border
        _rounded_rect(ctx, x0, y0, CARD_W, CARD_H, 16)
        if is_center:
            ctx.set_source_rgba(acc[0], acc[1], acc[2], 0.92 * alpha)
            ctx.set_line_width(2.2)
        else:
            ctx.set_source_rgba(1.0, 1.0, 1.0, 0.18 * alpha)
            ctx.set_line_width(1.0)
        ctx.stroke()

        # Role badge (◀ BACK / ACTIVE / NEXT ▶)
        badge = "ACTIVE" if role == "active" else ("◀ BACK" if role == "back" else "NEXT ▶")
        ctx.select_font_face("Sans", self.cairo.FONT_SLANT_NORMAL, self.cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(10.0)
        if is_center:
            ctx.set_source_rgba(acc[0], acc[1], acc[2], 0.98 * alpha)
        else:
            ctx.set_source_rgba(0.74, 0.80, 0.90, 0.82 * alpha)
        b_ext = ctx.text_extents(badge)
        ctx.move_to(-b_ext.width / 2.0, y0 + 28)
        ctx.show_text(badge)

        # Title
        title = str(item.get("title") or "")
        ctx.select_font_face("Sans", self.cairo.FONT_SLANT_NORMAL, self.cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(17.5 if is_center else 15.5)
        t_ext = ctx.text_extents(title)
        ctx.set_source_rgba(0.97, 0.98, 1.0, 0.98 * alpha)
        ctx.move_to(-t_ext.width / 2.0, y0 + 74)
        ctx.show_text(title)

        # Subtitle
        sub = str(item.get("subtitle") or "")
        if len(sub) > 30:
            sub = sub[:29] + "…"
        ctx.select_font_face("Sans", self.cairo.FONT_SLANT_NORMAL, self.cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(11.5)
        s_ext = ctx.text_extents(sub)
        ctx.set_source_rgba(0.76, 0.82, 0.91, 0.88 * alpha)
        ctx.move_to(-s_ext.width / 2.0, y0 + 104)
        ctx.show_text(sub)

        # Live viewer / throttle badge
        sess = _match_session_for_item(item, getattr(self, "_view_status", None))
        view_badge = str(item.get("view_badge") or format_view_throttle_badge(sess) or "")
        if view_badge:
            ctx.select_font_face("Sans", self.cairo.FONT_SLANT_NORMAL, self.cairo.FONT_WEIGHT_BOLD)
            ctx.set_font_size(9.5)
            vb_ext = ctx.text_extents(view_badge)
            if view_badge == "HOLD":
                bc = (0.98, 0.78, 0.25)
            elif view_badge == "FROZEN":
                bc = (0.58, 0.68, 0.82)
            elif view_badge.startswith("SLOW"):
                bc = (0.98, 0.56, 0.24)
            else:
                bc = (0.28, 0.90, 0.64)
            bw = vb_ext.width + 14.0
            bh = 16.0
            bx = -bw / 2.0
            by = y0 + 116.0
            _rounded_rect(ctx, bx, by, bw, bh, 8.0)
            ctx.set_source_rgba(bc[0], bc[1], bc[2], 0.16 * alpha)
            ctx.fill()
            _rounded_rect(ctx, bx, by, bw, bh, 8.0)
            ctx.set_source_rgba(bc[0], bc[1], bc[2], 0.65 * alpha)
            ctx.set_line_width(0.9)
            ctx.stroke()
            ctx.set_source_rgba(bc[0], bc[1], bc[2], 0.96 * alpha)
            ctx.move_to(-vb_ext.width / 2.0, by + 11.5)
            ctx.show_text(view_badge)

        ctx.restore()

    def _hide_pill_once(self) -> bool:
        self._pill_hide_id = None
        self.pill_win.hide()
        return False

    def _on_draw_pill(self, widget, ctx) -> bool:
        ctx.set_source_rgba(0, 0, 0, 0)
        ctx.set_operator(self.cairo.OPERATOR_SOURCE)
        ctx.paint()
        ctx.set_operator(self.cairo.OPERATOR_OVER)

        w, h = 460.0, 32.0
        _rounded_rect(ctx, 2, 2, w - 4, h - 4, 14)
        ctx.set_source_rgba(0.06, 0.08, 0.13, 0.88)
        ctx.fill()

        tone_colors = {
            "locked": (0.95, 0.38, 0.32),
            "warm": (0.96, 0.74, 0.24),
            "steer": (0.28, 0.86, 0.56),
        }
        r, g, b = tone_colors.get(self.pill_tone, (0.36, 0.72, 1.0))
        _rounded_rect(ctx, 2, 2, w - 4, h - 4, 14)
        ctx.set_source_rgba(r, g, b, 0.85)
        ctx.set_line_width(1.4)
        ctx.stroke()

        ctx.select_font_face("Sans", self.cairo.FONT_SLANT_NORMAL, self.cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(11.0)
        ctx.set_source_rgba(0.95, 0.97, 1.0, 0.96)
        ext = ctx.text_extents(self.pill_text)
        ctx.move_to((w - ext.width) / 2.0, 20.5)
        ctx.show_text(self.pill_text)
        return False

    def _start_socket_server(self) -> None:
        sock_path = hud_socket_path()
        os.makedirs(os.path.dirname(sock_path), exist_ok=True)
        try:
            os.unlink(sock_path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(16)
        srv.setblocking(False)
        self._server_sock = srv
        self.GLib.io_add_watch(srv.fileno(), self.GLib.IO_IN, self._on_accept)

    def _on_accept(self, fd, cond) -> bool:
        assert self._server_sock is not None
        try:
            conn, _ = self._server_sock.accept()
        except OSError:
            return True
        try:
            conn.settimeout(0.2)
            chunks = []
            while True:
                buf = conn.recv(4096)
                if not buf:
                    break
                chunks.append(buf)
                if b"\n" in buf:
                    break
            raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
            if raw:
                for line in raw.splitlines():
                    data = json.loads(line)
                    if isinstance(data, dict):
                        self.apply_payload(data)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
        return True

    def run(self) -> int:
        self._start_socket_server()
        self.Gtk.main()
        return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="PiX OS Z-Axis Live Compositor HUD")
    ap.add_argument("--daemon", action="store_true", help="Run persistent layer-shell HUD daemon")
    ap.add_argument("--hide", action="store_true", help="Hide running HUD")
    args = ap.parse_args(argv)
    if args.hide:
        send_hud_update({"action": "hide"}, spawn_if_missing=False)
        return 0
    if args.daemon:
        return ZAxisHudDaemon().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
