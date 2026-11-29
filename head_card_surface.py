#!/usr/bin/env python3
"""head_card_surface.py — temporary per-head diagnostic surface for Z-Axis heads.

Spawned by `pixos surface test-surface start --slot N`. One instance per head
(headless output) of the slot compositor. It fills the head with a loud,
colour-coded card whose text is updated in-process from Niri IPC (`NIRI_SOCKET`
`EventStream` + JSON queries) and local runtime/cgroup state:
slot / head / output / mode / 1:1 physical pairing / viewer windows / verdict.

Exits on SIGTERM, on its TTL (default 300s unless `--persist`), or when
`test-surface stop` removes the pidfile.
"""
import argparse
import json
import os
import re
import select
import signal
import socket
import struct
import sys
import threading
import time
from typing import Any, Dict, List, Optional

HERE = os.path.dirname(os.path.realpath(__file__))

# One accent per head so two heads can never be mistaken for each other.
HEAD_COLORS = [
    (0.20, 0.55, 0.95), (0.95, 0.45, 0.15), (0.20, 0.75, 0.40),
    (0.80, 0.30, 0.80), (0.90, 0.80, 0.15), (0.15, 0.80, 0.80),
]

_PROVENANCE_MOD = None
_LEASE_MGR_CLS = None


def _get_provenance_mod():
    global _PROVENANCE_MOD
    if _PROVENANCE_MOD is None:
        try:
            if HERE not in sys.path:
                sys.path.insert(0, HERE)
            import surface_provenance as _sp
            _PROVENANCE_MOD = _sp
        except Exception:
            _PROVENANCE_MOD = False
    return _PROVENANCE_MOD if _PROVENANCE_MOD is not False else None


def _get_lease_manager():
    global _LEASE_MGR_CLS
    if _LEASE_MGR_CLS is None:
        try:
            for cand in (
                os.path.normpath(os.path.join(HERE, "..", "..", "cli", "src")),
                os.path.normpath(os.path.join(HERE, "..", "src")),
            ):
                if os.path.isdir(cand) and cand not in sys.path:
                    sys.path.insert(0, cand)
            from display.lease import HeadLeaseManager
            _LEASE_MGR_CLS = HeadLeaseManager
        except Exception:
            _LEASE_MGR_CLS = False
    if _LEASE_MGR_CLS is False:
        return None
    try:
        return _LEASE_MGR_CLS()
    except Exception:
        return None


def _find_niri_socket(display: str, run_dir: Optional[str] = None) -> Optional[str]:
    """Return newest `niri.<display>.*.sock` path in XDG_RUNTIME_DIR, if present."""
    rd = run_dir or os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        socks = sorted(
            (p for p in os.listdir(rd)
             if p.startswith(f"niri.{display}.") and p.endswith(".sock")),
            key=lambda n: os.path.getmtime(os.path.join(rd, n)),
        )
        if socks:
            return os.path.join(rd, socks[-1])
    except OSError:
        pass
    return None


def _niri_ipc_call(sock_path: Optional[str], request: Any, timeout: float = 1.5) -> Optional[Any]:
    """Send one JSON request over Niri's Unix IPC socket and return `Ok` payload."""
    if not sock_path:
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(sock_path)
            sock.sendall((json.dumps(request) + "\n").encode("utf-8"))
            with sock.makefile("r", encoding="utf-8") as fh:
                line = fh.readline()
            if not line:
                return None
            resp = json.loads(line)
            if isinstance(resp, dict) and "Ok" in resp:
                return resp["Ok"]
    except Exception:
        return None
    return None


def _niri_peer_pid(sock_path: Optional[str]) -> Optional[int]:
    """Read compositor PID via SO_PEERCRED on NIRI_SOCKET without spawning a process."""
    if not sock_path or not hasattr(socket, "SO_PEERCRED"):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            sock.connect(sock_path)
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            pid, _uid, _gid = struct.unpack("3i", creds)
            return int(pid) if pid > 0 else None
    except Exception:
        return None


def _proc_info(pid: Any) -> Dict[str, Any]:
    """Return best-effort {'state': str, 'view_only': bool} for a local PID."""
    if not pid:
        return {"state": "?", "view_only": False}
    state = "?"
    view_only = False
    try:
        with open(f"/proc/{int(pid)}/stat", "r", encoding="utf-8", errors="ignore") as f:
            raw = f.read()
        rp = raw.rfind(")")
        if rp != -1:
            parts = raw[rp + 2:].split()
            if parts:
                state = parts[0]
    except Exception:
        pass
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
            args = [a.decode("utf-8", errors="ignore") for a in f.read().split(b"\x00") if a]
        view_only = "--view-only" in args
    except Exception:
        pass
    return {"state": state, "view_only": view_only}


def _read_cgroup_unit(cg_dirs: List[str], fallback_pid: Optional[int] = None) -> Dict[str, Any]:
    """Read freezer state, task count, and main PID directly from cgroup v2."""
    for cg in cg_dirs:
        if not os.path.isdir(cg):
            continue
        freezer = "running"
        try:
            with open(os.path.join(cg, "cgroup.freeze"), "r", encoding="utf-8") as f:
                if f.read().strip() == "1":
                    freezer = "frozen"
        except OSError:
            pass
        tasks = None
        try:
            with open(os.path.join(cg, "pids.current"), "r", encoding="utf-8") as f:
                raw = f.read().strip()
                if raw.isdigit():
                    tasks = int(raw)
        except OSError:
            pass
        main_pid = fallback_pid
        if main_pid is None:
            try:
                with open(os.path.join(cg, "cgroup.procs"), "r", encoding="utf-8") as f:
                    first = f.readline().strip()
                    if first.isdigit() and int(first) > 0:
                        main_pid = int(first)
            except OSError:
                pass
        active = "active" if (main_pid or (tasks is not None and tasks > 0)) else "inactive"
        return {"active": active, "freezer": freezer, "main_pid": main_pid, "tasks": tasks}
    return {
        "active": "active" if fallback_pid else "unknown",
        "freezer": "running",
        "main_pid": fallback_pid,
        "tasks": None,
    }


def _slot_unit_info_inproc(slot: int, compositor_pid: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """In-process cgroup v2 telemetry for nori@<slot> and nori-surfaces@<slot>."""
    if slot <= 0:
        return {
            "nori": {"active": "active", "freezer": "running", "main_pid": compositor_pid, "tasks": None},
            "surfaces": {"active": "unknown", "freezer": "n/a", "main_pid": None, "tasks": None},
        }
    uid = os.getuid()
    app_slice = f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/app.slice"
    nori_dirs = [
        os.path.join(app_slice, "app-nori.slice", f"nori@{slot}.service"),
        os.path.join(app_slice, f"nori@{slot}.service"),
    ]
    surf_dirs = [
        os.path.join(app_slice, "app-nori.slice", "app-nori-surfaces.slice", f"nori-surfaces@{slot}.service"),
        os.path.join(app_slice, "app-nori-surfaces.slice", f"nori-surfaces@{slot}.service"),
        os.path.join(app_slice, f"nori-surfaces@{slot}.service"),
    ]
    nori_info = _read_cgroup_unit(nori_dirs, fallback_pid=compositor_pid)
    surf_info = _read_cgroup_unit(surf_dirs)
    if surf_info["active"] == "unknown":
        surf_info["freezer"] = "n/a"
    return {"nori": nori_info, "surfaces": surf_info}


def collect_head_state(
    slot: int,
    *,
    run_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Collect per-head diagnostic state in-process without spawning subprocesses."""
    rd = run_dir or os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    sd = state_dir or os.path.expanduser("~/.local/state/atop/zaxis")
    disp = "wayland-1" if slot == 0 else f"wayland-nori-{slot}"

    slot_sock = _find_niri_socket(disp, rd)
    host_sock = slot_sock if slot == 0 else _find_niri_socket("wayland-1", rd)

    def _query(sock_path: Optional[str], req: str, key: str, default: Any):
        res = _niri_ipc_call(sock_path, req)
        if isinstance(res, dict) and key in res:
            return res[key]
        return default

    slot_outs = _query(slot_sock, "Outputs", "Outputs", {}) or {}
    slot_wins = _query(slot_sock, "Windows", "Windows", []) or []
    slot_wss = _query(slot_sock, "Workspaces", "Workspaces", []) or []
    slot_ws_out = {w.get("id"): w.get("output") for w in slot_wss if isinstance(w, dict)}

    if slot == 0:
        host_outs, host_wins, host_wss = slot_outs, slot_wins, slot_wss
    else:
        host_outs = _query(host_sock, "Outputs", "Outputs", {}) or {}
        host_wins = _query(host_sock, "Windows", "Windows", []) or []
        host_wss = _query(host_sock, "Workspaces", "Workspaces", []) or []
    ws_out = {w.get("id"): w.get("output") for w in host_wss if isinstance(w, dict)}

    physical = [k for k, v in host_outs.items() if isinstance(v, dict) and v.get("logical")]
    physical.sort(key=lambda n: (not n.startswith("eDP"), n))
    heads_names = sorted(k for k in slot_outs if k.startswith("headless"))
    if slot == 0:
        heads_names = sorted(k for k, v in slot_outs.items() if v.get("logical"))

    state: Dict[str, Any] = {}
    try:
        with open(os.path.join(sd, "active_view.json"), "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        pass

    viewers: Dict[int, List[Dict[str, Any]]] = {}
    for w in host_wins:
        app = (w.get("app_id") or "") if isinstance(w, dict) else ""
        m = re.match(rf"^nori-viewer-s{slot}-h(\d+)$", app)
        if m:
            vpid = w.get("pid")
            pinfo = _proc_info(vpid)
            viewers.setdefault(int(m.group(1)), []).append({
                "window_id": w.get("id"),
                "title": w.get("title"),
                "pid": vpid,
                "proc_state": pinfo["state"],
                "view_only": pinfo["view_only"],
                "host_output": ws_out.get(w.get("workspace_id")),
                "floating": bool(w.get("is_floating")),
            })
    per_output: Dict[Any, int] = {}
    for lst in viewers.values():
        for v in lst:
            per_output[v["host_output"]] = per_output.get(v["host_output"], 0) + 1

    lease = None
    lease_locked = False
    hlm = _get_lease_manager()
    if hlm is not None and slot > 0:
        try:
            lease = hlm.get_lease(slot)
            lease_locked = bool(hlm.is_input_locked(slot))
        except Exception:
            pass

    ev: Dict[str, Any] = {}
    is_non_deck = lambda _w: True
    sp = _get_provenance_mod()
    if sp is not None:
        try:
            is_non_deck = sp._is_non_deck_window
            ev = sp.evaluate_slot_need(slot, node="local", windows=slot_wins, lease=lease)
        except Exception:
            pass

    app_wins = [w for w in slot_wins if isinstance(w, dict) and is_non_deck(w)]
    deck_wins = [w for w in slot_wins if isinstance(w, dict) and not is_non_deck(w)]

    comp_pid = _niri_peer_pid(slot_sock)
    units = _slot_unit_info_inproc(slot, compositor_pid=comp_pid)

    burst_active = False
    burst_ttl_ms = 0
    try:
        with open(os.path.join(rd, f"nori-burst-{slot}"), "r", encoding="utf-8", errors="ignore") as bf:
            parts = bf.read().strip().split()
            if parts:
                exp_ms = int(parts[0])
                now_ms = int(time.time() * 1000)
                if exp_ms > now_ms:
                    burst_active = True
                    burst_ttl_ms = exp_ms - now_ms
    except Exception:
        pass

    surface_throttled = any(
        os.path.exists(os.path.join(rd, f"{surf}-{disp}.throttle"))
        for surf in ("niri-pocket", "glasses-dock", "sidebar")
    )
    view_only_lock = os.path.exists(os.path.join(rd, f"atop-view-only-slot{slot}.lock"))

    test_surface_count = 0
    try:
        ts_dir = os.path.join(rd, "atop-test-surface")
        if os.path.isdir(ts_dir):
            for fname in os.listdir(ts_dir):
                if fname.startswith(f"slot{slot}-head") and fname.endswith(".pid"):
                    try:
                        with open(os.path.join(ts_dir, fname), "r", encoding="utf-8") as pf:
                            tpid = int(pf.read().strip())
                        os.kill(tpid, 0)
                        test_surface_count += 1
                    except Exception:
                        pass
    except Exception:
        pass

    heads = []
    for name in heads_names:
        try:
            h = int(name.rsplit("-", 1)[1])
        except ValueError:
            h = len(heads) + 1
        o = slot_outs.get(name) or {}
        lg = o.get("logical") or {}
        modes = o.get("modes") or []
        cm = o.get("current_mode")
        mode = modes[cm] if isinstance(cm, int) and 0 <= cm < len(modes) else (modes[0] if modes else {})
        target = physical[h - 1] if 0 < h <= len(physical) else None
        vs = viewers.get(h, [])
        if target is None:
            verdict = "EXTRA HEAD (no physical output)" + (" + VIEWER SPAWNED" if vs else "")
        elif not vs:
            verdict = "NO VIEWER"
        elif len(vs) > 1:
            verdict = f"DUPLICATE VIEWERS x{len(vs)}"
        elif vs[0]["host_output"] != target:
            verdict = f"MISPLACED on {vs[0]['host_output']}"
        else:
            verdict = "OK 1:1"
        head_wins = [w for w in slot_wins if isinstance(w, dict) and slot_ws_out.get(w.get("workspace_id")) == name]
        head_app_wins = [w for w in head_wins if is_non_deck(w)]
        head_input_reasons = []
        if lease_locked or ev.get("input_locked"):
            head_input_reasons.append("lease-locked")
        if view_only_lock:
            head_input_reasons.append("view-only-lock")
        if any(v.get("view_only") for v in vs):
            head_input_reasons.append("viewer-view-only")
        if any(v.get("proc_state") == "T" for v in vs):
            head_input_reasons.append("viewer-SIGSTOP")
        if units["nori"]["freezer"] == "frozen":
            head_input_reasons.append("compositor-frozen")
        heads.append({
            "head": h,
            "output": name,
            "logical": f"{lg.get('width')}x{lg.get('height')}@{lg.get('x')},{lg.get('y')}",
            "scale": lg.get("scale"),
            "mode": (f"{mode.get('width')}x{mode.get('height')}@"
                     f"{(mode.get('refresh_rate') or 0) / 1000:.0f}Hz") if mode else None,
            "target_physical": target,
            "viewers": vs,
            "verdict": verdict,
            "head_windows": len(head_wins),
            "head_app_windows": len(head_app_wins),
            "head_app_ids": [(w.get("app_id") or w.get("title") or "?") for w in head_app_wins[:4]],
            "input_allowed": len(head_input_reasons) == 0,
            "input_reasons": head_input_reasons,
        })

    total_viewers = sum(len(v) for v in viewers.values())
    slot_input_reasons = []
    if lease_locked or ev.get("input_locked"):
        slot_input_reasons.append("lease-locked")
    if view_only_lock:
        slot_input_reasons.append("view-only-lock")
    if any(v.get("view_only") for lst in viewers.values() for v in lst):
        slot_input_reasons.append("viewer-view-only")
    if any(v.get("proc_state") == "T" for lst in viewers.values() for v in lst):
        slot_input_reasons.append("viewer-SIGSTOP")
    if units["nori"]["freezer"] == "frozen":
        slot_input_reasons.append("compositor-frozen")

    return {
        "ok": True,
        "slot": slot,
        "node": "local",
        "display": disp,
        "ts": time.time(),
        "physical_outputs": physical,
        "head_count": len(heads),
        "viewer_count": total_viewers,
        "viewers_per_host_output": per_output,
        "one_to_one": bool(heads)
        and all(h["verdict"] == "OK 1:1" for h in heads if h["target_physical"])
        and total_viewers == min(len(heads), len(physical)),
        "heads": heads,
        "throttling": {
            "surface_throttled": surface_throttled,
            "burst_active": burst_active,
            "burst_ttl_s": round(burst_ttl_ms / 1000.0, 1) if burst_active else 0.0,
            "nori_freezer": units["nori"]["freezer"],
            "surfaces_freezer": units["surfaces"]["freezer"],
            "any_viewer_stopped": any(v.get("proc_state") == "T" for lst in viewers.values() for v in lst),
        },
        "windows": {
            "total": len(slot_wins),
            "deck": len(deck_wins),
            "apps": len(app_wins),
            "app_ids": [(w.get("app_id") or w.get("title") or "?") for w in app_wins[:6]],
        },
        "processes": {
            "compositor_pid": units["nori"]["main_pid"],
            "compositor_state": units["nori"]["active"],
            "nori_tasks": units["nori"]["tasks"],
            "surfaces_tasks": units["surfaces"]["tasks"],
            "viewer_pids": [
                {"head": h_id, "pid": v.get("pid"), "state": v.get("proc_state"), "view_only": v.get("view_only", False)}
                for h_id, lst in sorted(viewers.items()) for v in lst
            ],
            "test_surfaces": test_surface_count,
        },
        "provenance": {
            "classification": ev.get("classification", "unknown"),
            "owner": ev.get("owner", "none"),
            "needed": bool(ev.get("needed", False)),
            "warm": bool(ev.get("warm", False)),
            "user_surfaces": ev.get("user_surfaces", 0),
            "agent_surfaces": ev.get("agent_surfaces", 0),
            "test_windows": ev.get("test_windows", 0),
            "harness": ev.get("harness") or (lease or {}).get("harness") or "",
            "worktree_slug": ev.get("worktree_slug") or (lease or {}).get("worktree_slug") or "",
            "lease_pid": (lease or {}).get("pid"),
            "steer_state": ev.get("steer_state") or (lease or {}).get("steer_state") or "",
            "reason": ev.get("reason", ""),
        },
        "input": {
            "allowed": len(slot_input_reasons) == 0,
            "reasons": slot_input_reasons,
            "lease_locked": bool(lease_locked or ev.get("input_locked")),
            "view_only_lock": view_only_lock,
            "overlay_keyboard": "NONE",
        },
        "active_view": {k: state.get(k) for k in ("active_slot", "remote_host", "mode", "heads", "pids", "attach_seq")},
        "state_age_s": round(time.time() - float(state.get("timestamp") or 0), 1) if state else None,
    }


def throttle_signature(data: dict) -> tuple:
    """Pure throttle/freeze-cycle signature: changes once per freeze/throttle cycle."""
    th = data.get("throttling") or {}
    return (
        bool(th.get("surface_throttled")),
        str(th.get("nori_freezer") or "?"),
        str(th.get("surfaces_freezer") or "?"),
        bool(th.get("any_viewer_stopped")),
    )


def poll_atop(slot: int) -> dict:
    """In-process replacement for the legacy `atop heads` subprocess poller."""
    try:
        return collect_head_state(slot)
    except Exception as exc:  # keep painting; show the failure on the card
        return {"ok": False, "error": f"atop state read failed: {exc}"}


def build_lines(data: dict, head: int, output: str, polls: int, age: float):
    """Pure text model of the card (unit-testable, no GTK)."""
    if not data.get("ok"):
        return [("ATOP POLL ERROR", "bad"), (str(data.get("error")), "dim")]
    mine = next((h for h in data.get("heads", []) if h.get("head") == head), None)
    lines = [
        (f"SLOT {data['slot']}  ·  HEAD {head}", "title"),
        (f"{output}   ({data.get('display')})", "sub"),
    ]
    if mine is None:
        lines.append(("head vanished from atop heads", "bad"))
    else:
        verdict = mine["verdict"]
        lines += [
            (f"verdict: {verdict}", "ok" if verdict.startswith("OK") else "bad"),
            (f"logical {mine['logical']}  scale {mine['scale']}", "body"),
            (f"mode {mine['mode']}", "body"),
            (f"paired host output: {mine['target_physical'] or '— none —'}", "body"),
        ]
        for v in mine["viewers"] or [{"host_output": None}]:
            if v.get("window_id") is None:
                lines.append(("viewer window: none", "dim"))
            else:
                pst = v.get("proc_state") or "?"
                vo = " [view-only]" if v.get("view_only") else ""
                lines.append((f"viewer win#{v['window_id']} on {v['host_output']}"
                              f" pid {v.get('pid')} ({pst}){vo}", "body"))
    lines += [
        ("", "body"),
        (f"physical outputs ({len(data['physical_outputs'])}): "
         + ", ".join(data["physical_outputs"]), "body"),
        (f"heads in slot: {data['head_count']}   viewers total: {data['viewer_count']}", "body"),
        (f"viewers per host output: {data['viewers_per_host_output'] or '{}'}", "body"),
        (f"1:1 ruling: {'HOLDS' if data['one_to_one'] else 'VIOLATED / incomplete'}",
         "ok" if data["one_to_one"] else "bad"),
    ]

    th = data.get("throttling") or {}
    if th:
        surf_t = "THROTTLED" if th.get("surface_throttled") else "live"
        burst_s = f"{th['burst_ttl_s']}s" if th.get("burst_active") else "off"
        v_stop = " SIGSTOP" if th.get("any_viewer_stopped") else ""
        lines.append((
            f"throttle: surf={surf_t}  nori={th.get('nori_freezer', '?')}"
            f"  surf_cg={th.get('surfaces_freezer', '?')}  burst={burst_s}{v_stop}",
            "bad" if (th.get("surface_throttled") or th.get("nori_freezer") == "frozen" or th.get("any_viewer_stopped")) else "body",
        ))

    wins = data.get("windows") or {}
    if wins:
        hw = mine.get("head_windows", 0) if mine else 0
        apps = wins.get("apps", 0)
        app_list = ", ".join(wins.get("app_ids") or [])
        app_suffix = f" [{app_list}]" if app_list else ""
        lines.append((
            f"windows: total={wins.get('total', 0)} (head={hw})"
            f"  deck={wins.get('deck', 0)}  apps={apps}{app_suffix}",
            "body",
        ))

    procs = data.get("processes") or {}
    if procs:
        cpid = procs.get("compositor_pid") or "—"
        cst = procs.get("compositor_state") or "?"
        nt = procs.get("nori_tasks")
        st = procs.get("surfaces_tasks")
        tasks_s = f"{nt if nt is not None else '—'}/{st if st is not None else '—'}"
        lines.append((
            f"procs: comp={cpid}({cst})  tasks(nori/surf)={tasks_s}"
            f"  cards={procs.get('test_surfaces', 0)}",
            "body",
        ))

    prov = data.get("provenance") or {}
    if prov:
        cls = prov.get("classification", "unknown")
        owner = prov.get("owner", "none")
        us = prov.get("user_surfaces", 0)
        ags = prov.get("agent_surfaces", 0)
        lease_bit = ""
        if prov.get("harness") or prov.get("lease_pid"):
            lease_bit = f"  lease={prov.get('harness') or 'agent'}/{prov.get('worktree_slug') or '?'} pid={prov.get('lease_pid')}"
        lines.append((
            f"spawn: {cls} · owner={owner} (user_surf={us}, agent_surf={ags}){lease_bit}",
            "body",
        ))

    inp = data.get("input") or {}
    if inp:
        allowed = inp.get("allowed", True)
        reasons = (mine.get("input_reasons") if mine and "input_reasons" in mine else inp.get("reasons")) or []
        if mine and "input_allowed" in mine:
            allowed = bool(mine["input_allowed"])
        kbd = inp.get("overlay_keyboard", "NONE")
        if allowed:
            lines.append((f"input: ALLOWED (overlay kbd={kbd})", "ok"))
        else:
            lines.append((f"input: BLOCKED [{', '.join(reasons)}] (overlay kbd={kbd})", "bad"))

    lines += [
        (f"active_view: slot={data['active_view'].get('active_slot')} "
         f"mode={data['active_view'].get('mode')} heads={data['active_view'].get('heads')}",
         "dim"),
        (f"poll #{polls}   state age {data.get('state_age_s')}s   "
         f"{time.strftime('%H:%M:%S')}", "dim"),
    ]
    return lines


DEFAULT_TTL_S = 300.0


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", type=int, required=True)
    ap.add_argument("--head", type=int, required=True)
    ap.add_argument("--output", default=None, help="compositor output name (headless-N)")
    ap.add_argument("--ttl", type=float, default=DEFAULT_TTL_S,
                    help=f"Auto-expire TTL in seconds (default {DEFAULT_TTL_S}; ignored with --persist)")
    ap.add_argument("--persist", action="store_true",
                    help="Keep diagnostic card alive indefinitely (disables TTL auto-expire)")
    ap.add_argument("--pidfile", default=None)
    ap.add_argument("--interval", type=float, default=2.0,
                    help="Fallback refresh interval in seconds when idle")
    return ap


def _open_event_stream(disp: str) -> Optional[socket.socket]:
    sock_path = _find_niri_socket(disp)
    if not sock_path:
        return None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(1.5)
        sock.connect(sock_path)
        sock.sendall(b'"EventStream"\n')
        sock.setblocking(False)
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        return None


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)
    output = args.output or f"headless-{args.head}"
    disp_name = "wayland-1" if args.slot == 0 else f"wayland-nori-{args.slot}"

    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import Gtk, Gdk, GLib, GtkLayerShell

    win = Gtk.Window()
    win.set_decorated(False)
    win.set_app_paintable(True)
    GtkLayerShell.init_for_window(win)
    GtkLayerShell.set_layer(win, GtkLayerShell.Layer.TOP)
    GtkLayerShell.set_namespace(win, f"atop-test-surface-s{args.slot}-h{args.head}")
    GtkLayerShell.set_keyboard_mode(win, GtkLayerShell.KeyboardMode.NONE)
    GtkLayerShell.set_exclusive_zone(win, 0)
    for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                 GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
        GtkLayerShell.set_anchor(win, edge, True)
    # Inset card: leave a border of the head visible so other surfaces
    # (windows, notification cards) show around it.
    for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                 GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
        GtkLayerShell.set_margin(win, edge, 24)

    # Pin to this head's monitor: match connector/model, else sorted index.
    disp = Gdk.Display.get_default()
    mons = [disp.get_monitor(i) for i in range(disp.get_n_monitors())]
    chosen = next((m for m in mons if (m.get_model() or "") == output), None)
    if chosen is None and mons:
        chosen = mons[min(max(args.head - 1, 0), len(mons) - 1)]
    if chosen is not None:
        GtkLayerShell.set_monitor(win, chosen)

    state = {"lines": [("polling atop heads…", "dim")], "polls": 0, "t0": time.monotonic()}
    accent = HEAD_COLORS[(args.head - 1) % len(HEAD_COLORS)]
    palette = {"title": (1, 1, 1), "sub": (0.85, 0.9, 1), "body": (0.92, 0.94, 0.98),
               "dim": (0.65, 0.7, 0.78), "ok": (0.35, 0.9, 0.5), "bad": (1.0, 0.4, 0.35)}
    sizes = {"title": 0.075, "sub": 0.036, "body": 0.030, "dim": 0.026, "ok": 0.036, "bad": 0.036}

    def on_draw(widget, ctx):
        w, h = widget.get_allocated_width(), widget.get_allocated_height()
        ctx.set_source_rgb(0.05, 0.06, 0.09)
        ctx.paint()
        ctx.set_source_rgb(*accent)
        ctx.rectangle(0, 0, w, h * 0.012)
        ctx.fill()
        ctx.rectangle(0, h * 0.988, w, h * 0.012)
        ctx.fill()
        ctx.set_line_width(max(6, w * 0.006))
        ctx.rectangle(3, 3, w - 6, h - 6)
        ctx.stroke()
        ctx.select_font_face("Monospace", 0, 1)
        y = h * 0.08
        for text, kind in state["lines"]:
            ctx.set_font_size(h * sizes.get(kind, 0.022))
            ctx.set_source_rgb(*(accent if kind == "title" else palette.get(kind, (1, 1, 1))))
            ctx.move_to(w * 0.05, y)
            ctx.show_text(text)
            y += h * sizes.get(kind, 0.022) * 1.38
        return False

    area = Gtk.DrawingArea()
    area.connect("draw", on_draw)

    overlay = Gtk.Overlay()
    overlay.add(area)
    win.add(overlay)

    state["hidden"] = False
    state["hidden_sig"] = None

    hide_btn = Gtk.Button(label="hide until next freeze/throttle")
    hide_btn.set_halign(Gtk.Align.END)
    hide_btn.set_valign(Gtk.Align.END)
    hide_btn.set_margin_end(12)
    hide_btn.set_margin_bottom(12)

    def on_hide_clicked(_btn):
        print(f"[head_card] hide_btn clicked (s{args.slot}-h{args.head})", file=sys.stderr, flush=True)
        state["hidden"] = True
        GLib.idle_add(win.hide)

    hide_btn.connect("clicked", on_hide_clicked)
    overlay.add_overlay(hide_btn)
    overlay.set_overlay_pass_through(hide_btn, False)

    # Restrict the layer surface's input region to hide_btn's allocation so
    # clicks elsewhere pass through to slot windows underneath. Without this
    # the Layer.TOP surface swallows every pointer event on the output.
    def update_input_region(*_args):
        try:
            import cairo
        except ImportError as exc:
            print(f"[head_card] cairo import failed: {exc}", file=sys.stderr, flush=True)
            return False
        gdk_win = win.get_window()
        if gdk_win is None:
            return False
        # Gtk.Overlay gives each overlay child its own GdkWindow, so the
        # button's allocation x/y are (0, 0) in that child window — translate
        # into win coordinates for the input shape.
        coords = hide_btn.translate_coordinates(win, 0, 0)
        if coords is None:
            return False
        bx, by = coords
        alloc = hide_btn.get_allocation()
        if alloc.width <= 1 or alloc.height <= 1:
            return False
        rect = cairo.RectangleInt(int(bx), int(by), int(alloc.width), int(alloc.height))
        region = cairo.Region(rect)
        # Widget-level call so GTK preserves the shape across resizes; the
        # GdkWindow call applies it to the current surface (committed on
        # Wayland with the queued draw below).
        win.input_shape_combine_region(region)
        gdk_win.input_shape_combine_region(region, 0, 0)
        win.queue_draw()
        print(
            f"[head_card] input_region := ({rect.x}, {rect.y}, {rect.width}x{rect.height}) "
            f"in win ({win.get_allocated_width()}x{win.get_allocated_height()})",
            file=sys.stderr,
            flush=True,
        )
        return False

    def schedule_input_region(*_args):
        GLib.idle_add(update_input_region)
        return False

    # Window resizes move the bottom-right button without changing its size,
    # so watch win too — not just the button's own size-allocate. Note:
    # map-event is X11-only; on Wayland use the GtkWidget::map signal.
    win.connect("size-allocate", schedule_input_region)
    hide_btn.connect("size-allocate", schedule_input_region)
    win.connect("map", schedule_input_region)

    stop_evt = threading.Event()

    def refresh():
        data = poll_atop(args.slot)
        state["polls"] += 1
        sig = throttle_signature(data)
        if state["hidden"]:
            if state["hidden_sig"] is not None and sig != state["hidden_sig"]:
                state["hidden"] = False
                state["hidden_sig"] = None
                GLib.idle_add(win.show_all)
            else:
                return
        else:
            state["hidden_sig"] = sig
        state["lines"] = build_lines(data, args.head, output, state["polls"], 0.0)
        GLib.idle_add(area.queue_draw)

    def event_watcher():
        stream = None
        fallback = max(0.5, float(args.interval))
        try:
            while not stop_evt.is_set():
                refresh()
                if stream is None:
                    stream = _open_event_stream(disp_name)
                if stream is not None:
                    try:
                        readable, _, _ = select.select([stream], [], [], fallback)
                        if readable:
                            drained = False
                            while True:
                                try:
                                    chunk = stream.recv(65536)
                                    if not chunk:
                                        raise ConnectionResetError("EOF")
                                    drained = True
                                except BlockingIOError:
                                    break
                            if drained:
                                # Coalesce rapid compositor event bursts.
                                stop_evt.wait(0.05)
                    except Exception:
                        try:
                            stream.close()
                        except Exception:
                            pass
                        stream = None
                else:
                    stop_evt.wait(fallback)
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    threading.Thread(target=event_watcher, daemon=True).start()

    def quit_(*_):
        stop_evt.set()
        Gtk.main_quit()
        return False

    signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(quit_))
    if not args.persist:
        GLib.timeout_add(int(args.ttl * 1000), quit_)

    def watch_pidfile():
        if args.pidfile and not os.path.exists(args.pidfile):
            return quit_()
        return True

    GLib.timeout_add(1000, watch_pidfile)
    win.show_all()
    Gtk.main()
    if args.pidfile:
        try:
            os.unlink(args.pidfile)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
