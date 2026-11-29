#!/usr/bin/env python3
"""fit_output.py — Fit a viewed output to the accessor's monitor.

Policy: local-priority-else-resize.
- If the output's local physical display is ON and active (compositor
  enabled + DRM connected + DPMS on): LOCAL PRIORITY — keep the mode.
- Else (panel off / output disabled / headless / virtual): RESIZE the
  output to fit the accessing monitor geometry.

Physical outputs use EDID modes only (best fit-within WxH, never larger
than the accessor); virtual/headless outputs use exact custom modes.
Changes go through `niri msg output`, which is temporary (forgotten on
config change) — no config writes, no restart needed.

Runs ON the viewed node: directly for local viewership, or shipped over
ssh stdin by nori_viewer for remote nodes (always the current version,
no fleet deploy step).
"""

import argparse
import glob
import json
import os
import subprocess
import sys
import time


def mode_str(width: int, height: int, refresh_mhz: int) -> str:
    """Format a niri mode string: 1920x1080@60.000 (matches `niri msg outputs`)."""
    return f"{width}x{height}@{refresh_mhz / 1000:.3f}"


def pick_edid_mode(modes, max_w: int, max_h: int):
    """Best EDID mode fitting within max_w x max_h.

    Maximizes area, ties broken by highest refresh. Returns the mode dict
    or None when nothing fits (caller keeps the current mode).
    """
    best = None
    for m in modes or []:
        try:
            w, h = int(m["width"]), int(m["height"])
        except (KeyError, TypeError, ValueError):
            continue
        if w <= 0 or h <= 0 or w > max_w or h > max_h:
            continue
        key = (w * h, int(m.get("refresh_rate") or 0))
        if best is None or key > best[0]:
            best = (key, m)
    return best[1] if best else None


def resolve_current_mode(entry: dict) -> dict:
    """Resolve entry['current_mode'] to a mode dict.

    niri reports it as an index into modes (int), None, or (defensively)
    a mode dict. Out-of-range/odd values yield {} instead of crashing.
    """
    raw = entry.get("current_mode")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, int) and not isinstance(raw, bool):
        modes = entry.get("modes") or []
        if 0 <= raw < len(modes) and isinstance(modes[raw], dict):
            return modes[raw]
    return {}


def display_is_on(entry: dict, drm: dict) -> bool:
    """True when the local physical display is ON and active (local priority).

    Requires all three: compositor-enabled (logical set), DRM connected,
    DPMS on. Anything else (panel asleep, output disabled, unplugged,
    virtual) is resize-eligible.
    """
    if not isinstance(entry, dict) or entry.get("logical") is None:
        return False
    return bool(drm.get("connected")) and bool(drm.get("dpms_on"))


def decide(name: str, entry, drm: dict, acc_w: int, acc_h: int) -> dict:
    """Pure policy decision. Returns an action dict (no side effects)."""
    if not isinstance(entry, dict):
        return {"action": "fail", "reason": f"unknown output {name!r}"}
    if acc_w <= 0 or acc_h <= 0:
        return {"action": "fail", "reason": f"bad accessor geometry {acc_w}x{acc_h}"}
    if display_is_on(entry, drm):
        cur = resolve_current_mode(entry)
        return {"action": "keep", "reason": "local-priority",
                "detail": "local display ON and active; mode untouched",
                "current": {"width": cur.get("width"), "height": cur.get("height")}}
    logical = entry.get("logical") or {}
    if drm.get("virtual"):
        target = {"action": "resize-custom", "reason": "headless-fit",
                  "width": acc_w, "height": acc_h,
                  "mode": mode_str(acc_w, acc_h, 60000)}
    else:
        exact = pick_edid_mode([m for m in (entry.get("modes") or [])
                                if isinstance(m, dict)
                                and m.get("width") == acc_w
                                and m.get("height") == acc_h],
                               acc_w, acc_h)
        if exact is not None:
            target = {"action": "resize", "reason": "panel-off-fit",
                      "width": acc_w, "height": acc_h,
                      "mode": mode_str(acc_w, acc_h,
                                       int(exact.get("refresh_rate") or 60000))}
        else:
            # No exact EDID mode: try an exact custom mode first (panels
            # with scalers usually accept CVT timings), falling back to the
            # best smaller EDID mode when the panel refuses.
            best = pick_edid_mode(entry.get("modes"), acc_w, acc_h)
            target = {"action": "resize-custom", "reason": "panel-off-fit",
                      "width": acc_w, "height": acc_h,
                      "mode": mode_str(acc_w, acc_h, 60000),
                      "fallback_mode": (mode_str(best["width"], best["height"],
                                                 int(best.get("refresh_rate") or 60000))
                                        if best else None),
                      "fallback_size": ([best["width"], best["height"]]
                                        if best else None)}
    cur = resolve_current_mode(entry)
    if entry.get("logical") is not None and (
        (logical.get("width"), logical.get("height")) == (target["width"], target["height"])
        or (cur.get("width"), cur.get("height")) == (target["width"], target["height"])
    ):
        return {"action": "keep", "reason": "already-fit",
                "detail": f"already at fitted {target['width']}x{target['height']}"}
    return target


def rank_candidates(entries):
    """Order (path, mtime) socket candidates: host compositor first, then newest.

    The host socket (niri.wayland-1.*.sock) owns the physical outputs, so it
    wins over newer slot sockets (niri.wayland-nori-N.*.sock).
    """
    def key(entry):
        path, mtime = entry
        host = ".wayland-1." in os.path.basename(path)
        return (0 if host else 1, -mtime)
    return [p for p, _ in sorted(entries, key=key)]


def resolve_socket(explicit=None, output_name=None):
    """NIRI_SOCKET: explicit arg, env, else the socket that owns output_name.

    Falls back to the ranked-first candidate when no socket reports the
    output (the caller then fails closed with 'unknown output').
    """
    if explicit:
        return explicit
    env = os.environ.get("NIRI_SOCKET")
    if env:
        return env
    uid = os.getuid()
    entries = []
    for path in glob.glob(f"/run/user/{uid}/niri.wayland-*.sock"):
        if "broker" in path:
            continue
        try:
            entries.append((path, os.stat(path).st_mtime))
        except OSError:
            continue
    cands = rank_candidates(entries)
    if not cands:
        return None
    if output_name:
        for cand in cands:
            try:
                if output_name in load_outputs(cand):
                    return cand
            except Exception:  # noqa: BLE001 - try next candidate
                continue
    return cands[0]


def niri_bin():
    """Compositor CLI: prefer local nori build (IPC-matched), else PATH niri."""
    cand = os.path.expanduser("~/.local/bin/nori")
    if os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    return "niri"


def load_outputs(sock: str):
    env = dict(os.environ, NIRI_SOCKET=sock)
    res = subprocess.run([niri_bin(), "msg", "--json", "outputs"],
                         env=env, capture_output=True, text=True, timeout=5)
    if res.returncode != 0:
        raise RuntimeError(f"niri msg outputs failed: {res.stderr.strip()}")
    return json.loads(res.stdout)


def find_drm(name: str) -> dict:
    """DRM state for an output: connected / DPMS / virtual (no DRM node)."""
    nodes = [p for p in glob.glob(f"/sys/class/drm/*-{name}") if os.path.isdir(p)]
    if not nodes:
        return {"connected": False, "dpms_on": False, "virtual": True, "node": None}
    node = sorted(nodes)[0]
    try:
        with open(os.path.join(node, "status")) as f:
            status = f.read().strip()
    except OSError:
        status = "unknown"
    try:
        with open(os.path.join(node, "dpms")) as f:
            dpms = f.read().strip()
    except OSError:
        dpms = "unknown"
    return {"connected": status == "connected",
            "dpms_on": dpms == "On",
            "virtual": False, "node": node,
            "status": status, "dpms": dpms}


def niri_output(sock: str, *args: str):
    env = dict(os.environ, NIRI_SOCKET=sock)
    return subprocess.run([niri_bin(), "msg", "output", *args],
                          env=env, capture_output=True, text=True, timeout=10)


def snapshot_mode_string(entry: dict):
    """Best-effort mode string restoring entry's current geometry (or None)."""
    logical = entry.get("logical") or {}
    w, h = logical.get("width"), logical.get("height")
    if not w or not h:
        return None
    for m in entry.get("modes") or []:
        if isinstance(m, dict) and m.get("width") == w and m.get("height") == h:
            return ("mode", mode_str(w, h, int(m.get("refresh_rate") or 60000)))
    return ("custom-mode", mode_str(w, h, 60000))


def readback_geom(sock: str, name: str):
    after = load_outputs(sock).get(name) or {}
    cur = resolve_current_mode(after)
    if cur.get("width") and cur.get("height"):
        return cur.get("width"), cur.get("height")
    logical = after.get("logical") or {}
    return logical.get("width"), logical.get("height")


def apply(sock: str, name: str, decision: dict, drm_before: dict,
          entry_before: dict) -> dict:
    """Execute a resize decision, verify by readback, restore DPMS if Sole.

    Custom attempts that the panel refuses fall back to the EDID mode
    (when one was decided); anything still failing restores the snapshot.
    """
    def attempt(cmd: str, mode: str, expect):
        res = niri_output(sock, name, cmd, mode)
        time.sleep(0.8)
        try:
            geom = readback_geom(sock, name)
        except Exception:  # noqa: BLE001 - readback failure is a mismatch
            return False
        return res.returncode == 0 and geom == expect

    fell_back = False
    if decision["action"] == "resize-custom" and decision.get("fallback_mode"):
        fw, fh = decision.get("fallback_size") or (None, None)
        if not attempt("custom-mode", decision["mode"],
                       (decision["width"], decision["height"])):
            fell_back = True
            if not attempt("mode", decision["fallback_mode"], (fw, fh)):
                restore = snapshot_mode_string(entry_before)
                if restore:
                    niri_output(sock, name, *restore)
                return {"ok": False, "action": decision["action"],
                        "reason": "verify-mismatch", "restored": bool(restore),
                        "detail": "custom refused and fallback failed"}
    else:
        cmd = "custom-mode" if decision["action"] == "resize-custom" else "mode"
        if not attempt(cmd, decision["mode"],
                       (decision["width"], decision["height"])):
            restore = snapshot_mode_string(entry_before)
            if restore:
                niri_output(sock, name, *restore)
            return {"ok": False, "action": decision["action"],
                    "reason": "verify-mismatch", "restored": bool(restore),
                    "detail": f"mode {decision['mode']} did not stick"}
    mode = decision["fallback_mode"] if fell_back else decision["mode"]
    w, h = decision["width"], decision["height"]
    if fell_back:
        try:
            w, h = readback_geom(sock, name)
        except Exception:  # noqa: BLE001 - keep decided size on readback error
            pass
    result = {"ok": True, "action": decision["action"], "reason": decision["reason"],
              "mode": mode, "width": w, "height": h, "fell_back": fell_back}
    # Preserve the physical state we found: if the panel was DPMS-off and
    # the mode change woke it, put it back to sleep — but only when it is
    # the sole enabled output (never darken a room's other live screens).
    try:
        drm_after = find_drm(name)
        if (not drm_before.get("dpms_on") and drm_after.get("dpms_on")
                and not drm_after.get("virtual")):
            outs = load_outputs(sock)
            enabled = [k for k, v in outs.items()
                       if isinstance(v, dict) and v.get("logical") is not None]
            if enabled == [name]:
                env = dict(os.environ, NIRI_SOCKET=sock)
                subprocess.run([niri_bin(), "msg", "action", "power-off-monitors"],
                               env=env, capture_output=True, timeout=10)
                result["dpms_restored"] = "off"
    except Exception:  # noqa: BLE001 - best effort only
        pass
    return result


def apply_force(drm: dict) -> dict:
    """Manual override: treat a lit panel as resize-eligible (keeps virtual)."""
    return {**drm, "connected": True, "dpms_on": False}


def run_fit(name: str, acc_w: int, acc_h: int, sock=None, dry_run=False,
            force=False, transform=None, scale=None) -> dict:
    """Decide (+ optionally apply) the fit for one output. Returns JSON-able result."""
    sock = resolve_socket(sock, output_name=name)
    if not sock:
        return {"ok": False, "action": "fail", "reason": "no-socket",
                "detail": "no NIRI_SOCKET found"}
    try:
        outputs = load_outputs(sock)
    except Exception as e:  # noqa: BLE001 - surfaced in result
        return {"ok": False, "action": "fail", "reason": "outputs-failed",
                "detail": str(e)[:200]}
    entry = outputs.get(name)
    drm = find_drm(name)
    if force:
        drm = apply_force(drm)
    decision = decide(name, entry, drm, acc_w, acc_h)
    base = {"output": name, "accessor": f"{acc_w}x{acc_h}",
            "drm": {k: drm.get(k) for k in ("connected", "dpms_on", "virtual")}}
    if decision["action"] == "fail":
        return {**base, "ok": False, **decision}
    if decision["action"] == "keep":
        out = {**base, "ok": True, **decision}
        logical = (entry or {}).get("logical") or {}
        if not dry_run and (transform or scale is not None):
            if transform and str(logical.get("transform", "")).lower() != str(transform).lower():
                niri_output(sock, name, "transform", str(transform).lower())
                out["transform"] = str(transform).lower()
            if scale is not None:
                cur_scale = logical.get("scale")
                try:
                    needs_scale = cur_scale is None or abs(float(cur_scale) - float(scale)) > 1e-4
                except (TypeError, ValueError):
                    needs_scale = True
                if needs_scale:
                    niri_output(sock, name, "scale", str(scale))
                    out["scale"] = scale
        return out
    if dry_run:
        return {**base, "ok": True, "dry_run": True, **decision}
    # Resizing a compositor-disabled output: enable first, then set the mode.
    if not isinstance(entry, dict) or entry.get("logical") is None:
        res = niri_output(sock, name, "on")
        if res.returncode != 0:
            return {**base, "ok": False, "action": decision["action"],
                    "reason": "enable-failed",
                    "detail": (res.stderr or res.stdout).strip()[:200]}
        time.sleep(0.8)
    out = {**base, **apply(sock, name, decision, drm, entry or {})}
    if out.get("ok"):
        if transform:
            niri_output(sock, name, "transform", str(transform).lower())
            out["transform"] = str(transform).lower()
        if scale is not None:
            niri_output(sock, name, "scale", str(scale))
            out["scale"] = scale
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Fit a viewed output to the accessor monitor.")
    ap.add_argument("output", help="Output name on the viewed node (e.g. HDMI-A-1)")
    ap.add_argument("width", type=int, help="Accessor monitor logical width")
    ap.add_argument("height", type=int, help="Accessor monitor logical height")
    ap.add_argument("--socket", default=None, help="NIRI_SOCKET (default: auto)")
    ap.add_argument("--transform", default=None, help="Target transform (normal, 90, 180, 270)")
    ap.add_argument("--scale", type=float, default=None, help="Target output scale")
    ap.add_argument("--dry-run", action="store_true", help="Decide only, change nothing")
    ap.add_argument("--force", action="store_true",
                    help="Manual override: resize even when the local panel is ON")
    args = ap.parse_args(argv)
    result = run_fit(args.output, args.width, args.height,
                     sock=args.socket, dry_run=args.dry_run, force=args.force,
                     transform=args.transform, scale=args.scale)
    print(json.dumps(result), flush=True)
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
