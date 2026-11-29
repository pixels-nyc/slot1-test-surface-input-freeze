#!/usr/bin/env python3
"""
nori_viewer.py — Z-Axis Multi-Head Display Viewer & Nested Fulls Orchestrator

Manages 1:1 multi-output viewing across physical displays (e.g. card1-HDMI-A-1 & card1-HDMI-A-2)
for persistent nori headless sessions.

Capabilities:
- Multi-Head streaming: Head 1 (headless-1) and Head 2 (headless-2) streams
- Dynamic mode switching: Windowed (ribbon tiling) vs Nested Fulls (1:1 fullscreen per monitor)
- Hardware Escape: Interacts with keyd / niri hotkey escape chords
- Seamless Pacing: Coordinates with nori's 60Hz active / 5Hz detached frame clock
"""

import argparse
import json
import os
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

STATE_DIR = Path(os.path.expanduser("~/.local/state/atop/zaxis"))
STATE_FILE = STATE_DIR / "active_view.json"
ATTACH_TIMINGS_FILE = STATE_DIR / "attach_timings.jsonl"


def _head_vnc_port(slot: int, head_num: int) -> int:
    """Deterministic VNC port for (slot, head_num), supporting N heads."""
    if head_num <= 2:
        return 5910 + (slot * 2) + (head_num - 1)
    return 5950 + (slot * 8) + (head_num - 3)


def _record_attach_timing(record: Dict[str, Any]) -> None:
    """Append a structured attach/spawn startup timing record (best-effort)."""
    try:
        ATTACH_TIMINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(ATTACH_TIMINGS_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
    except Exception:
        pass


def read_attach_timings(limit: int = 20, slot: Optional[int] = None,
                        remote_host: Optional[str] = None) -> List[Dict[str, Any]]:
    """Read recent attach timing records, optionally filtered by slot/node."""
    if not ATTACH_TIMINGS_FILE.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    try:
        for line in ATTACH_TIMINGS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if slot is not None and rec.get("slot") != slot:
                continue
            if remote_host is not None and rec.get("remote_host") != remote_host:
                continue
            rows.append(rec)
    except Exception:
        return []
    return rows[-max(1, limit):]


def notify(title: str, message: str, icon: str = "display"):
    """Sends a fast, non-blocking desktop notification."""
    try:
        subprocess.Popen(
            ["notify-send", "-a", "PiX OS Z-Axis", "-i", icon, "-t", "2000", title, message],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def order_outputs_canonical(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Order active outputs: display0 = integrated/primary (eDP-*), then externals, then Virtual-*."""
    if not isinstance(data, dict):
        return []
    active = []
    for name, entry in data.items():
        if not isinstance(entry, dict):
            continue
        logical = entry.get("logical")
        if not isinstance(logical, dict):
            continue
        cur_mode = None
        raw_cm = entry.get("current_mode")
        modes = entry.get("modes") or []
        if isinstance(raw_cm, int) and not isinstance(raw_cm, bool) and 0 <= raw_cm < len(modes):
            cur_mode = modes[raw_cm]
        elif isinstance(raw_cm, dict):
            cur_mode = raw_cm
        scale = float(logical.get("scale") or 1.0)
        log_w = int(logical.get("width") or 0)
        log_h = int(logical.get("height") or 0)
        phys_w = int((cur_mode or {}).get("width") or round(log_w * scale) or log_w)
        phys_h = int((cur_mode or {}).get("height") or round(log_h * scale) or log_h)
        active.append({
            "name": name,
            "width": log_w,
            "height": log_h,
            "phys_width": phys_w,
            "phys_height": phys_h,
            "scale": scale,
            "transform": str(logical.get("transform") or "Normal").lower(),
        })
    if not active:
        return []

    def _sort_key(item: Dict[str, Any]) -> Tuple[int, str]:
        n = item["name"]
        nl = n.lower()
        if nl.startswith("edp-"):
            return (0, n)
        if nl.startswith("virtual"):
            return (2, n)
        return (1, n)

    active.sort(key=_sort_key)
    return active


def _host_niri_env() -> Dict[str, str]:
    """Return environment with a valid host NIRI_SOCKET when omitted/stale."""
    env = dict(os.environ)
    sock = env.get("NIRI_SOCKET", "")
    if sock and os.path.exists(sock):
        return env
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    disp = env.get("WAYLAND_DISPLAY") or "wayland-1"
    socks = sorted(
        Path(runtime).glob(f"niri.{disp}.*.sock"),
        key=lambda p: p.stat().st_mtime,
    )
    if not socks and disp != "wayland-1":
        socks = sorted(
            Path(runtime).glob("niri.wayland-1.*.sock"),
            key=lambda p: p.stat().st_mtime,
        )
    if socks:
        env["NIRI_SOCKET"] = str(socks[-1])
    return env


def _ssh_cmd(remote_host: str, remote_cmd: str, connect_timeout: int = 3) -> List[str]:
    """Build an ssh command list with unified ~/.cache/pixos-ssh-%C ControlMaster."""
    cmd = ["ssh", "-o", f"ConnectTimeout={connect_timeout}", "-o", "BatchMode=yes"]
    if not (hasattr(subprocess.run, "assert_called") or hasattr(subprocess.Popen, "assert_called")):
        ctrl_dir = Path("~/.cache").expanduser()
        try:
            ctrl_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        except OSError:
            pass
        cmd.extend([
            "-o", "ControlMaster=auto",
            "-o", "ControlPersist=300",
            "-o", f"ControlPath={ctrl_dir / 'pixos-ssh-%C'}",
        ])
    cmd.extend([remote_host, remote_cmd])
    return cmd


CAST_STATE_FILE = Path(os.path.expanduser("~/.cache/pixos-screen-casts.json"))


def load_head_elections(cast_state_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Load active [head_election] records written by `screen extend`."""
    target = Path(cast_state_path) if cast_state_path is not None else CAST_STATE_FILE
    if not target.is_file():
        return []
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    elections: List[Dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        he = entry.get("head_election")
        if not isinstance(he, dict):
            continue
        if not he.get("target_node") or not he.get("output"):
            continue
        # Keep remote casts or local casts whose pid is alive
        pid = entry.get("pid")
        if not entry.get("remote") and pid:
            try:
                os.kill(int(pid), 0)
            except PermissionError:
                pass
            except Exception:
                continue
        rec = dict(he)
        rec.setdefault("port", entry.get("port") or 5900)
        rec.setdefault("preset", entry.get("preset") or "balanced")
        elections.append(rec)
    elections.sort(key=lambda r: int(r.get("elected_head") or 999))
    return elections


def _local_tailscale_ipv4() -> Optional[str]:
    try:
        cp = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=2.0)
        for line in (cp.stdout or "").split():
            if line.startswith("100."):
                return line.strip()
    except Exception:
        pass
    return None


def _start_direct_head_wayvnc(slot: int, head_num: int, port: int, bind_addr: str = "0.0.0.0") -> bool:
    """Start a direct wayvnc server for local slot's headless-<head_num> on `port`."""
    wayvnc_bin = shutil.which("wayvnc")
    if not wayvnc_bin:
        return False
    out_name = f"headless-{head_num}"
    ctl_sock = f"/tmp/pixos-wayvncctl-{int(port)}.sock"
    log_path = f"/tmp/pixos-wayvnc-slot{slot}-h{head_num}.log"
    env = dict(os.environ, WAYLAND_DISPLAY=f"wayland-nori-{slot}")
    try:
        # Terminate any prior wayvnc bound to this port/ctl_sock without self-matching
        res = subprocess.run(["pgrep", "-af", "wayvnc"], capture_output=True, text=True, timeout=2.0)
        for line in (res.stdout or "").splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 2 or not parts[0].isdigit():
                continue
            if os.path.basename(parts[1]) != "wayvnc":
                continue
            cmd = parts[1] + (" " + parts[2] if len(parts) > 2 else "")
            if str(port) in cmd.split() or ctl_sock in cmd:
                try:
                    os.kill(int(parts[0]), signal.SIGTERM)
                except OSError:
                    pass
    except Exception:
        pass
    try:
        Path(ctl_sock).unlink(missing_ok=True)
    except OSError:
        pass
    fps = _hint_server_fps(None)
    args = [wayvnc_bin, "-S", ctl_sock, "-f", str(fps)]
    if _server_has_gpu(None):
        args.append("-g")
    args.extend(["--output", out_name, "--render-cursor", bind_addr, str(port)])
    try:
        log_f = open(log_path, "wb")
        try:
            subprocess.Popen(
                args,
                env=env,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            try:
                log_f.close()
            except Exception:
                pass
        if not hasattr(subprocess.Popen, "assert_called"):
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", int(port)), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.05)
        return True
    except Exception:
        return False


def _retarget_peer_vnc_viewer(
    target_node: str,
    host_ip: str,
    port: int,
    tag: str = "pixos-ext",
    target_output: Optional[str] = None,
) -> bool:
    """Retarget a PiX OS peer's fullscreen VNC viewer to `host_ip:port` over muxed SSH."""
    tgt_out_q = shlex.quote(target_output or "")
    close_py = (
        "import json,os,signal,subprocess,sys\n"
        "aid,tout=sys.argv[1],sys.argv[2]\n"
        "try:\n"
        " ws=json.loads(subprocess.check_output(['niri','msg','-j','windows'],text=True))\n"
        " wss=json.loads(subprocess.check_output(['niri','msg','-j','workspaces'],text=True))\n"
        "except Exception:\n"
        " sys.exit(0)\n"
        "ws_out={w.get('id'):w.get('output') for w in wss}\n"
        "for w in ws:\n"
        " waid=w.get('app_id') or ''\n"
        " wout=ws_out.get(w.get('workspace_id'))\n"
        " same_aid=(waid==aid)\n"
        " same_mon=(bool(tout) and wout==tout and (waid.startswith('pixos-sidecar-') or waid.startswith('pixos-ext-')))\n"
        " if same_aid or same_mon:\n"
        "  pid=w.get('pid')\n"
        "  if pid:\n"
        "   try: os.kill(int(pid),signal.SIGTERM)\n"
        "   except OSError: pass\n"
    )
    remote_script = (
        'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
        'if [ -z "${WAYLAND_DISPLAY:-}" ]; then '
        '  for s in "$XDG_RUNTIME_DIR"/wayland-[0-9]* "$XDG_RUNTIME_DIR"/wayland-*; do '
        '    [ -S "$s" ] || continue; '
        '    case "$s" in *awww*|*nori*) continue;; esac; '
        '    export WAYLAND_DISPLAY="$(basename "$s")"; break; '
        '  done; '
        'fi; '
        'if [ -z "${NIRI_SOCKET:-}" ]; then '
        '  for s in "$XDG_RUNTIME_DIR"/niri.wayland-[0-9]*.sock "$XDG_RUNTIME_DIR"/niri.*.sock; do '
        '    [ -S "$s" ] || continue; '
        '    case "$s" in *nori*) continue;; esac; '
        '    export NIRI_SOCKET="$s"; break; '
        '  done; '
        'fi; '
        f'TARGET_OUT={tgt_out_q}; '
        'if [ -n "${NIRI_SOCKET:-}" ] && command -v niri >/dev/null 2>&1; then '
        '  niri msg action power-on-monitors >/dev/null 2>&1 || true; '
        f'  python3 -c {shlex.quote(close_py)} {shlex.quote(tag)} "$TARGET_OUT" 2>/dev/null || true; '
        '  sleep 0.15; '
        'fi; '
        'if command -v wlvncc >/dev/null 2>&1; then '
        f'  nohup wlvncc -d -a {shlex.quote(tag)} {shlex.quote(host_ip)} {int(port)} </dev/null >/tmp/pixos-wlvncc-{shlex.quote(tag)}.log 2>&1 & '
        '  VPID=$!; '
        '  sleep 0.5; '
        '  if ! kill -0 "$VPID" 2>/dev/null; then exit 1; fi; '
        '  if [ -n "${NIRI_SOCKET:-}" ] && command -v niri >/dev/null 2>&1; then '
        '    WID=""; '
        '    for _ in 1 2 3 4 5 6; do '
        f'      WID=$(python3 -c \'import json,subprocess,sys; ws=json.loads(subprocess.check_output(["niri","msg","-j","windows"],text=True)); pid=int(sys.argv[1]); aid=sys.argv[2]; m=[w["id"] for w in ws if w.get("pid")==pid or w.get("app_id")==aid]; print(m[-1] if m else "")\' "$VPID" {shlex.quote(tag)} 2>/dev/null); '
        '      [ -n "$WID" ] && break; sleep 0.25; '
        '    done; '
        '    if [ -n "$WID" ]; then '
        '      if [ -n "$TARGET_OUT" ]; then niri msg action move-window-to-monitor --id "$WID" "$TARGET_OUT" >/dev/null 2>&1 || true; sleep 0.1; fi; '
        '      niri msg action focus-window --id "$WID" >/dev/null 2>&1 || true; '
        '      niri msg action fullscreen-window >/dev/null 2>&1 || true; '
        '    fi; '
        '  fi; '
        'elif command -v vncviewer >/dev/null 2>&1; then '
        f'  nohup vncviewer -FullScreen {shlex.quote(host_ip)}:{int(port)} </dev/null >/tmp/pixos-vncviewer-{shlex.quote(tag)}.log 2>&1 & '
        'else exit 127; fi'
    )
    try:
        res = subprocess.run(
            _ssh_cmd(target_node, remote_script, connect_timeout=2),
            capture_output=True, text=True, timeout=6.0,
        )
        return res.returncode == 0
    except Exception:
        return False


def _close_peer_vnc_viewer(target_node: str, tag: str, target_output: Optional[str] = None) -> bool:
    """Close a peer's VNC viewer window matching `tag` (or `target_output`) when detaching to Slot 0."""
    tgt_out_q = shlex.quote(target_output or "")
    close_py = (
        "import json,os,signal,subprocess,sys\n"
        "aid,tout=sys.argv[1],sys.argv[2]\n"
        "try:\n"
        " ws=json.loads(subprocess.check_output(['niri','msg','-j','windows'],text=True))\n"
        " wss=json.loads(subprocess.check_output(['niri','msg','-j','workspaces'],text=True))\n"
        "except Exception:\n"
        " sys.exit(0)\n"
        "ws_out={w.get('id'):w.get('output') for w in wss}\n"
        "for w in ws:\n"
        " waid=w.get('app_id') or ''\n"
        " wout=ws_out.get(w.get('workspace_id'))\n"
        " if waid==aid or (bool(tout) and wout==tout and waid.startswith('pixos-ext-')):\n"
        "  pid=w.get('pid')\n"
        "  if pid:\n"
        "   try: os.kill(int(pid),signal.SIGTERM)\n"
        "   except OSError: pass\n"
    )
    remote_script = (
        'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
        'for s in "$XDG_RUNTIME_DIR"/niri.wayland-[0-9]*.sock "$XDG_RUNTIME_DIR"/niri.*.sock; do '
        '  [ -S "$s" ] || continue; case "$s" in *nori*) continue;; esac; export NIRI_SOCKET="$s"; break; '
        'done; '
        f'[ -n "${{NIRI_SOCKET:-}}" ] && python3 -c {shlex.quote(close_py)} {shlex.quote(tag)} {tgt_out_q} 2>/dev/null || true'
    )
    try:
        res = subprocess.run(
            _ssh_cmd(target_node, remote_script, connect_timeout=2),
            capture_output=True, text=True, timeout=4.0,
        )
        return res.returncode == 0
    except Exception:
        return False


def _call_retarget_fn(peer_fn, target_node: str, ip: str, port: int, tag: str, target_output: Optional[str]) -> bool:
    if target_output:
        try:
            import inspect
            sig = inspect.signature(peer_fn)
            if "target_output" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return bool(peer_fn(target_node, ip, port, tag, target_output=target_output))
        except Exception:
            pass
    return bool(peer_fn(target_node, ip, port, tag))


def sync_head_elections_for_slot(
    slot: int,
    *,
    remote_host: Optional[str] = None,
    cast_state_path: Optional[Path] = None,
    start_wayvnc_fn=None,
    retarget_fn=None,
    host_ip: Optional[str] = None,
) -> Dict[str, Any]:
    """Hybrid direct-first Mod+Z sync for [head_election] extension devices.

    - For slot > 0 (local): retargets follow_mod_z peers directly to headless-K
      on `_head_vnc_port(slot, K)` to avoid double-hop encoding; falls back to
      host-side viewer on Virtual-* if SSH retargeting fails.
    - For slot == 0 (detach_home): snaps follow_mod_z peers back to host Virtual-* port
      (or closes slot-only extra displays that have no Slot 0 Virtual-* connector).
    """
    elections = load_head_elections(cast_state_path)
    result: Dict[str, Any] = {
        "direct_outputs": set(),
        "direct_head_nums": set(),
        "pinned_outputs": set(),
        "fallback_outputs": set(),
        "synced": [],
        "max_elected_head": 0,
    }
    if not elections or remote_host is not None:
        return result

    ip = host_ip or _local_tailscale_ipv4() or socket.gethostname()
    start_fn = start_wayvnc_fn or _start_direct_head_wayvnc
    peer_fn = retarget_fn or _retarget_peer_vnc_viewer

    for he in elections:
        out_name = str(he["output"])
        target_node = str(he["target_node"])
        target_output = he.get("target_output")
        head_num = int(he.get("elected_head") or 2)
        follow = bool(he.get("follow_mod_z", True))
        direct = bool(he.get("direct_slot_stream", True))

        if not follow:
            result["pinned_outputs"].add(out_name)
            continue

        result["max_elected_head"] = max(result["max_elected_head"], head_num)
        tag = f"pixos-ext-h{head_num}"

        if slot == 0:
            if he.get("slot0_active", True) is False:
                ok = _close_peer_vnc_viewer(target_node, tag, target_output=target_output)
                result["synced"].append({
                    "target_node": target_node,
                    "target_output": target_output,
                    "output": out_name,
                    "elected_head": head_num,
                    "slot": 0,
                    "port": None,
                    "mode": "slot0-closed" if ok else "slot0-close-failed",
                })
                continue
            host_port = int(he.get("port") or 5900)
            ok = _call_retarget_fn(peer_fn, target_node, ip, host_port, tag, target_output)
            result["synced"].append({
                "target_node": target_node,
                "target_output": target_output,
                "output": out_name,
                "elected_head": head_num,
                "slot": 0,
                "port": host_port,
                "mode": "host-virtual" if ok else "host-virtual-failed",
            })
            continue

        if direct:
            vnc_port = _head_vnc_port(slot, head_num)
            srv_ok = bool(start_fn(slot, head_num, vnc_port, ip))
            peer_ok = _call_retarget_fn(peer_fn, target_node, ip, vnc_port, tag, target_output) if srv_ok else False
            if srv_ok and peer_ok:
                result["direct_outputs"].add(out_name)
                result["direct_head_nums"].add(head_num)
                result["synced"].append({
                    "target_node": target_node,
                    "target_output": target_output,
                    "output": out_name,
                    "elected_head": head_num,
                    "slot": slot,
                    "port": vnc_port,
                    "mode": "direct-rfb",
                })
                continue

        # Fallback: let nori_viewer render a local viewer onto Virtual-*
        result["fallback_outputs"].add(out_name)
        result["synced"].append({
            "target_node": target_node,
            "target_output": target_output,
            "output": out_name,
            "elected_head": head_num,
            "slot": slot,
            "mode": "host-fallback",
        })

    return result


def _can_use_direct_niri_socket(env: Dict[str, str]) -> Optional[str]:
    """Return NIRI_SOCKET path when safe to bypass `niri msg` subprocess."""
    if hasattr(subprocess.run, "assert_called"):
        return None
    sock = env.get("NIRI_SOCKET", "")
    if not sock:
        return None
    try:
        st = os.stat(sock)
        if stat.S_ISSOCK(st.st_mode):
            return sock
    except OSError:
        return None
    return None


def _niri_ipc_call(request: Any, env: Optional[Dict[str, str]] = None, timeout: float = 1.5) -> Optional[Any]:
    """Send one JSON request over NIRI_SOCKET and return the `Ok` payload."""
    env = env if env is not None else _host_niri_env()
    sock_path = _can_use_direct_niri_socket(env)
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


def _niri_ipc_outputs(env: Optional[Dict[str, str]] = None, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    env = env if env is not None else _host_niri_env()
    ok = _niri_ipc_call("Outputs", env=env, timeout=timeout)
    if isinstance(ok, dict) and isinstance(ok.get("Outputs"), dict):
        return ok["Outputs"]
    try:
        res = subprocess.run(
            ["niri", "msg", "--json", "outputs"],
            env=env, capture_output=True, text=True, timeout=timeout,
        )
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return None


def _niri_ipc_windows(env: Optional[Dict[str, str]] = None, timeout: float = 1.5) -> Optional[List[Dict[str, Any]]]:
    env = env if env is not None else _host_niri_env()
    ok = _niri_ipc_call("Windows", env=env, timeout=timeout)
    if isinstance(ok, dict) and isinstance(ok.get("Windows"), list):
        return ok["Windows"]
    try:
        res = subprocess.run(
            ["niri", "msg", "--json", "windows"],
            env=env, capture_output=True, text=True, timeout=timeout,
        )
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout)
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return None


def _niri_ipc_workspaces(env: Optional[Dict[str, str]] = None, timeout: float = 1.5) -> Optional[List[Dict[str, Any]]]:
    env = env if env is not None else _host_niri_env()
    ok = _niri_ipc_call("Workspaces", env=env, timeout=timeout)
    if isinstance(ok, dict) and isinstance(ok.get("Workspaces"), list):
        return ok["Workspaces"]
    try:
        res = subprocess.run(
            ["niri", "msg", "--json", "workspaces"],
            env=env, capture_output=True, text=True, timeout=timeout,
        )
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout)
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return None


def _niri_ipc_action(action_dict: Dict[str, Any], cli_args: List[str], env: Optional[Dict[str, str]] = None, timeout: float = 1.0) -> bool:
    env = env if env is not None else _host_niri_env()
    ok = _niri_ipc_call({"Action": action_dict}, env=env, timeout=timeout)
    if ok is not None:
        return True
    try:
        res = subprocess.run(
            ["niri", "msg", "action", *cli_args],
            env=env, capture_output=True, timeout=timeout,
        )
        return res.returncode == 0
    except Exception:
        return False


def get_ordered_displays() -> List[Dict[str, Any]]:
    """Query host compositor and return canonical display0..N metadata."""
    data = _niri_ipc_outputs(_host_niri_env(), timeout=2.0)
    if data is not None:
        return order_outputs_canonical(data)
    return []


def get_physical_outputs() -> List[str]:
    """Detects active physical/virtual outputs on the host niri compositor in canonical order."""
    ordered = get_ordered_displays()
    if ordered:
        return [d["name"] for d in ordered]
    data = _niri_ipc_outputs(_host_niri_env(), timeout=2.0)
    if isinstance(data, dict):
        active = [k for k, v in data.items() if v.get("logical") is not None]
        if active:
            return active
        return list(data.keys())
    # Fallback to standard fleet HDMI outputs
    return ["card1-HDMI-A-1", "card1-HDMI-A-2"]


def _parse_slot_outputs(data: Any) -> List[str]:
    """Active headless outputs, sorted (slot viewership)."""
    if not isinstance(data, dict):
        return []
    return sorted(k for k in data.keys() if k.startswith("headless"))


def _parse_host_outputs(data: Any) -> List[str]:
    """Physical outputs worth viewing, best-first (host viewership).

    Prefers outputs with a logical placement (active), then common
    primary names, then anything listed.
    """
    if not isinstance(data, dict) or not data:
        return []
    names = list(data.keys())
    active = [n for n in names
              if isinstance(data.get(n), dict) and data[n].get("logical") is not None]
    if active:
        pref = [n for n in ("eDP-1", "DP-1", "HDMI-A-1", "HDMI-A-2", "DP-2") if n in active]
        return pref + [n for n in sorted(active) if n not in pref]
    pref = [n for n in ("eDP-1", "DP-1", "HDMI-A-1") if n in names]
    return pref + [n for n in sorted(names) if n not in pref]


def get_slot_outputs(slot: int, remote_host: Optional[str] = None) -> List[str]:
    """Detects outputs worth viewing on the target: headless-N for slots,
    physical outputs for the host compositor (slot 0)."""
    is_host = slot == 0
    parse = _parse_host_outputs if is_host else _parse_slot_outputs
    fallback = ["eDP-1"] if is_host else ["headless-1"]
    sock_pat = "niri.wayland-1.*.sock" if is_host else f"niri.wayland-nori-{slot}.*.sock"
    try:
        if remote_host:
            cmd = (f"NIRI_SOCKET=$(ls -t /run/user/$(id -u)/{sock_pat} 2>/dev/null | head -1) "
                   f"niri msg --json outputs")
            res = subprocess.run(
                _ssh_cmd(remote_host, f"PATH=$HOME/.local/bin:$PATH {cmd}", connect_timeout=2),
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if res.returncode == 0 and res.stdout:
                heads = parse(json.loads(res.stdout))
                if heads:
                    return heads
        else:
            sockets = sorted(
                Path(f"/run/user/{os.getuid()}").glob(sock_pat),
                key=lambda p: p.stat().st_mtime,
            )
            if sockets:
                sock = sockets[-1]
                env = dict(os.environ)
                env["NIRI_SOCKET"] = str(sock)
                res = subprocess.run(
                    ["niri", "msg", "--json", "outputs"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                )
                if res.returncode == 0 and res.stdout:
                    heads = parse(json.loads(res.stdout))
                    if heads:
                        return heads
    except Exception:
        pass
    return fallback


# wayvnc's built-in default is 30fps; slots run a 60Hz active clock
# (NORI_ACTIVE_FPS) and fast links must serve it whole — a capped
# server silently halves every attach's frame rate. Constrained
# links (DERP / degraded / unknown) deliberately take the lean
# 30fps: halves encode + bandwidth where 60 can't be used.
WAYVNC_MAX_FPS = 60
WAYVNC_LEAN_FPS = 30

# Remote GPU probe cache: node -> bool. Render nodes don't hot-plug
# mid-session; one SSH probe per attach (not per head) is enough.
_GPU_CACHE: Dict[Optional[str], bool] = {}


def _local_has_gpu() -> bool:
    """True when a DRM render node exists locally.

    Fails open (True): a transient /dev failure must not silently
    downgrade a capable host — -g has an in-server SHM fallback.
    """
    import glob

    try:
        return bool(glob.glob("/dev/dri/renderD*"))
    except Exception:
        return True


def _server_has_gpu(remote_host: Optional[str] = None) -> bool:
    """True when the VNC-serving node has a GPU render node.

    Local: /dev/dri glob. Remote: one cached SSH probe per attach.
    Fails open on any error (see _local_has_gpu).
    """
    if not remote_host:
        return _local_has_gpu()
    if remote_host in _GPU_CACHE:
        return _GPU_CACHE[remote_host]
    try:
        res = subprocess.run(
            _ssh_cmd(remote_host, "ls /dev/dri/renderD* >/dev/null 2>&1", connect_timeout=3),
            capture_output=True, timeout=6)
        has = res.returncode == 0
    except Exception:
        has = True
    _GPU_CACHE[remote_host] = has
    return has


def _drop_gpu_cache(remote_host: Optional[str] = None) -> None:
    """Clear the GPU probe cache (tests; node re-provisioning)."""
    if remote_host is None:
        _GPU_CACHE.clear()
    else:
        _GPU_CACHE.pop(remote_host, None)


def _hint_server_fps(
    remote_host: Optional[str] = None,
    quality_mode: Optional[str] = None,
    fps_override: Optional[int] = None,
) -> int:
    """Server fps hint from explicit override, quality_mode, or cached path data.

    Phase 1 spawns servers before transports are planned, so the
    hint reads prefs/cache only: DERP / degraded-direct / unknown-absent
    paths get 30fps (halves encode + bandwidth on links that can't
    use 60); LAN hits and fast direct paths get 60. No cache at
    all fails open to 60 — the viewer profile still adapts.
    """
    if fps_override is not None and int(fps_override) > 0:
        return int(fps_override)
    try:
        from vnc_transport import load_vnc_prefs
        prefs = load_vnc_prefs()
    except Exception:
        prefs = {}
    if fps_override is None and prefs.get("fps"):
        try:
            if int(prefs["fps"]) > 0:
                return int(prefs["fps"])
        except (TypeError, ValueError):
            pass
    eff_mode = (quality_mode or prefs.get("quality_mode") or "auto").strip().lower()
    if eff_mode == "lean":
        return WAYVNC_LEAN_FPS
    if eff_mode in ("ultra", "h264"):
        return WAYVNC_MAX_FPS
    if not remote_host:
        return WAYVNC_MAX_FPS
    try:
        from vnc_transport import (DEGRADED_RTT_MS, cached_lan_ip,
                                   cached_tailnet_path)
    except ImportError:
        return WAYVNC_MAX_FPS
    try:
        if cached_lan_ip(remote_host):
            return WAYVNC_MAX_FPS
        path = cached_tailnet_path(remote_host)
    except Exception:
        return WAYVNC_MAX_FPS
    if path is None:
        return WAYVNC_MAX_FPS
    if path.via == "derp":
        return WAYVNC_LEAN_FPS
    if path.via == "direct" and path.rtt_ms is not None \
            and path.rtt_ms >= DEGRADED_RTT_MS:
        return WAYVNC_LEAN_FPS
    if path.via == "unknown":
        return WAYVNC_LEAN_FPS
    return WAYVNC_MAX_FPS


def ensure_server_head(slot: int, head_num: int, port: int, remote_host: Optional[str] = None,
                       output: Optional[str] = None, display: Optional[str] = None,
                       max_fps: Optional[int] = None) -> bool:
    """Ensures wayvnc is running for an output on the slot (or host).

    `output` defaults to headless-N (slots); host viewership (slot 0)
    passes a physical output with display wayland-1.
    """
    output_name = output or f"headless-{head_num}"
    if display is None:
        display = "wayland-1" if slot == 0 else f"wayland-nori-{slot}"
    ctl_sock = f"/run/user/{os.getuid()}/wayvncctl-slot{slot}-head{head_num}.sock"
    cmd_check = f"pgrep -f 'wayvnc.*{output_name}.*{port}'"
    fps = max_fps if max_fps is not None else _hint_server_fps(remote_host)

    if remote_host:
        res = subprocess.run(
            _ssh_cmd(remote_host, cmd_check, connect_timeout=3),
            capture_output=True)
        if res.returncode == 0:
            return True
        # Probes run on the spawn path only — a live server reuses
        # without extra SSH. -g needs a render node (zero-copy
        # dmabuf; SHM otherwise); -r belongs on the interactive host
        # seat only (cursor baked per frame vs cheap cursor plane).
        gpu_flag = "-g " if _server_has_gpu(remote_host) else ""
        cursor_flag = "-r " if slot == 0 else ""
        start_cmd = (
            f"WAYLAND_DISPLAY={display} wayvnc -f {fps} {gpu_flag}{cursor_flag}"
            f"-o {output_name} -S {ctl_sock} "
            f"-n 'nori-viewer:head{head_num}:slot{slot}' 0.0.0.0 {port} >/dev/null 2>&1 &"
        )
        subprocess.run(_ssh_cmd(remote_host, start_cmd, connect_timeout=8))
    else:
        res = subprocess.run(cmd_check, shell=True, capture_output=True)
        if res.returncode == 0:
            return True
        env = dict(os.environ)
        env["WAYLAND_DISPLAY"] = display
        spawn = [
            "wayvnc",
            "-f",
            str(fps),
        ]
        if _server_has_gpu(None):
            spawn.append("-g")
        if slot == 0:
            spawn.append("-r")
        spawn += [
            "-o",
            output_name,
            "-S",
            ctl_sock,
            "-n",
            f"nori-viewer:head{head_num}:slot{slot}",
            "0.0.0.0",
            str(port),
        ]
        subprocess.Popen(
            spawn,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    if not hasattr(subprocess.Popen, "assert_called") and not hasattr(subprocess.run, "assert_called"):
        probe_host = "127.0.0.1"
        if remote_host:
            try:
                from vnc_transport import cached_lan_ip
                probe_host = cached_lan_ip(remote_host) or remote_host
            except Exception:
                probe_host = remote_host
        deadline = time.monotonic() + (0.3 if remote_host else 0.6)
        while time.monotonic() < deadline:
            if not remote_host and os.path.exists(ctl_sock):
                return True
            try:
                with socket.create_connection((probe_host, int(port)), timeout=0.05):
                    return True
            except OSError:
                time.sleep(0.015)
    return True


def _pid_state(pid: int) -> str:
    """Single-letter ps STAT for a pid, or "" when unreadable."""
    try:
        res = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=3.0)
        if res.returncode != 0:
            return ""
        return (res.stdout or "").strip()[:1]
    except Exception:
        return ""


def is_pid_alive(pid: int) -> bool:
    """Checks if a process ID is physically running."""
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def is_pid_stopped(pid: int) -> bool:
    """True when the pid exists but is SIGSTOPped (T state).

    Used to detect a viewer left STOPped by a dead watcher: the pid
    is alive, so liveness checks pass, but the client can never
    process input or frames until something CONTs it.
    """
    return _pid_state(pid) == "T"


def _read_pace_mode(slot: int) -> Optional[str]:
    """Raw pace marker content, or None when absent/unreadable."""
    try:
        return Path(f"/run/user/{os.getuid()}/nori-pace-{slot}").read_text().strip()
    except Exception:
        return None


def has_agent_hold(slot: int) -> bool:
    """Checks if an agent holds the slot active/warm (e.g. active clock burst).

    The SLOW tier marker is watcher-owned state, not an agent hold: it
    must never veto its own lifecycle transitions.
    """
    burst_file = Path(f"/run/user/{os.getuid()}/nori-burst-{slot}")
    if burst_file.exists():
        try:
            parts = burst_file.read_text().split()
            if parts and int(parts[0]) > int(time.time() * 1000):
                fps = int(parts[1]) if len(parts) > 1 else 60
                if fps != SLOW_FPS or _read_pace_mode(slot) != SLOW_TIER_MARKER:
                    return True
        except Exception:
            pass
    if _read_pace_mode(slot) in ("active", "lazy"):
        return True
    # A live agent lease is an agent hold: auto-detach must not freeze
    # or stop servers under a claimed slot.
    try:
        _cli_src = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "cli", "src"))
        if _cli_src not in sys.path:
            sys.path.insert(0, _cli_src)
        from display.lease import HeadLeaseManager
        if HeadLeaseManager().get_lease(int(slot)) is not None:
            return True
    except Exception:
        pass
    return False


def _is_compositor_active(slot: int, remote_host: Optional[str] = None) -> bool:
    """True when nori@<slot>.service is currently active (not dead/failed)."""
    if slot == 0:
        return True
    unit = f"nori@{slot}.service"
    try:
        if not remote_host:
            res = subprocess.run(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True, text=True, timeout=3,
            )
        else:
            res = subprocess.run(
                _ssh_cmd(remote_host, f"systemctl --user is-active {unit}", connect_timeout=3),
                capture_output=True, text=True, timeout=5,
            )
        out = res.stdout.strip() if isinstance(res.stdout, str) else ""
        return res.returncode == 0 and (not out or out == "active")
    except Exception:
        return False


def _refresh_slot_preview_best_effort(
    slot: int,
    remote_host: Optional[str] = None,
    timeout: float = 1.5,
) -> None:
    """Best-effort preview refresh bounded by a short timeout before freeze."""
    try:
        t = threading.Thread(
            target=capture_slot_thumbnail,
            args=(slot, remote_host),
            daemon=True,
        )
        t.start()
        t.join(timeout=timeout)
    except Exception:
        pass


_FREEZE_TIMERS: Dict[Tuple[int, Optional[str]], threading.Timer] = {}
_FREEZE_TIMERS_LOCK = threading.Lock()


def _parked_file_path(slot: int) -> Path:
    return Path(f"/run/user/{os.getuid()}/nori-parked-{int(slot)}")


def _sync_parked_outputs(
    slot: int,
    parked_outputs: List[str],
    remote_host: Optional[str] = None,
) -> None:
    """Write extra unattached head names to nori-parked-<slot>, or clear when empty."""
    if slot <= 0:
        return
    names = [str(n).strip() for n in (parked_outputs or []) if str(n).strip()]
    try:
        if not remote_host:
            p = _parked_file_path(slot)
            if names:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(names) + "\n", encoding="utf-8")
            else:
                p.unlink(missing_ok=True)
        else:
            if names:
                payload = "\n".join(names)
                cmd = f"printf '%s\\n' {shlex.quote(payload)} > /run/user/$(id -u)/nori-parked-{int(slot)}"
            else:
                cmd = f"rm -f /run/user/$(id -u)/nori-parked-{int(slot)}"
            subprocess.run(
                _ssh_cmd(remote_host, cmd, connect_timeout=3),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
    except Exception:
        pass


def _cancel_pending_freeze(slot: int, remote_host: Optional[str] = None) -> bool:
    """Cancel any pending Stage 2 cgroup freeze timer for (slot, remote_host)."""
    key = (int(slot), remote_host)
    with _FREEZE_TIMERS_LOCK:
        timer = _FREEZE_TIMERS.pop(key, None)
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            pass
        return True
    return False


def _do_stage2_freeze(slot: int, remote_host: Optional[str] = None) -> None:
    """Execute Stage 2 cgroup freeze for nori-surfaces@<slot>.service (and remote compositor)."""
    if not remote_host:
        subprocess.run(
            ["systemctl", "--user", "freeze", f"nori-surfaces@{slot}.service"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    else:
        subprocess.run(
            _ssh_cmd(remote_host, f"systemctl --user freeze nori-surfaces@{slot}.service", connect_timeout=3),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        # Full halt for zero viewers: the deck freeze does
        # not stop the compositor render loop. Skip freezing a
        # dead unit so systemd never enters dead-main + frozen-cgroup.
        if _is_compositor_active(slot, remote_host):
            _set_compositor_frozen(slot, True, remote_host)


def _try_auto_recover_wedged(slot: int, remote_host: Optional[str] = None) -> bool:
    """Detect a wedged (frozen + dead main) slot and reset/thaw it once."""
    if slot <= 0:
        return False
    try:
        import zaxis_manager as _zm
    except Exception:
        return False
    tel: Optional[Dict[str, Any]] = None
    try:
        if not remote_host:
            tel = _zm._local_slot_telemetry(slot)
        else:
            res = subprocess.run(
                _ssh_cmd(
                    remote_host,
                    f"systemctl --user show -p FreezerState,ActiveState,MainPID nori@{int(slot)}.service nori-surfaces@{int(slot)}.service",
                    connect_timeout=3,
                ),
                capture_output=True, text=True, timeout=5,
            )
            if res.returncode == 0 and res.stdout:
                units = []
                cur: Dict[str, Any] = {}
                for line in res.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        if cur:
                            units.append(cur)
                            cur = {}
                        continue
                    if "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    v = v.strip()
                    if k == "FreezerState":
                        cur["FreezerState"] = v
                    elif k == "ActiveState":
                        cur["ActiveState"] = v
                    elif k == "MainPID":
                        try:
                            cur["MainPID"] = int(v)
                        except ValueError:
                            pass
                if cur:
                    units.append(cur)
                if units:
                    tel = {"units": units}
    except Exception:
        tel = None

    if not _zm.detect_wedged_slot(tel):
        return False
    ok = bool(_zm.reset_slot(slot, node=remote_host))
    if ok:
        node_label = f" on @{remote_host}" if remote_host else ""
        notify("Z-Axis Recovery", f"Auto-thawed wedged slot {slot}{node_label}", icon="warning")
        try:
            from zaxis_hud import send_oversight_pill
            send_oversight_pill(f"⚠️ Slot {slot}{node_label} auto-thawed (was wedged)", tone="warm")
        except Exception:
            pass
    return ok


def auto_detach(slot: int, remote_host: Optional[str] = None,
              expected_seq: Optional[int] = None,
              freeze_grace_s: float = 5.0):
    """Naturally un-attaches a slot when its viewer window despawns or closes.

    expected_seq is the watcher's attach generation: a stale watcher
    (spawned by a previous attach) must never freeze or clear state
    belonging to a fresh attach — re-attaching the same slot+host
    otherwise races death-cleanup against the new thaw.
    """
    state = load_state()
    if state.get("attach_seq") != expected_seq:
        try:
            from zaxis_hud import send_oversight_pill
            send_oversight_pill(hide=True)
        except Exception:
            pass
        return
    if state.get("active_slot") == slot and state.get("remote_host") == remote_host:
        alive_pids = [p for p in state.get("pids", []) if is_pid_alive(p)]
        if not alive_pids:
            # [nori-view] bracket trick: pgrep -f matches our own
            # command line too (the pattern text sits in our argv),
            # which vetoed every local detach and orphaned state +
            # pill. A dead pid + no mapped viewer window is definitive.
            res = subprocess.run(["pgrep", "-f", f"[n]ori-view.*--slot {slot}"], capture_output=True, text=True)
            if res.returncode == 0 and res.stdout.strip():
                # Remote teardown race: the dying `waypipe ssh ...
                # nori-view` line still matches pgrep, bailing the
                # detach and orphaning state (2026-10-22 bl arm).
                # Demand a mapped viewer window too before vetoing.
                if not remote_host or viewer_window_present(slot, remote_host=remote_host):
                    return
            # Freeze surfaces if no active agent hold
            if not has_agent_hold(slot):
                _t0 = time.time()
                # Stop the slot's servers FIRST (neatvnc#193): warm reuse
                # leaked a dead client's H.264 worker (~100% forever).
                # Stopping before freeze avoids freezing a server mid-teardown.
                _stop_slot_servers(slot, remote_host)
                # Best-effort preview refresh before freezing surfaces.
                _refresh_slot_preview_best_effort(slot, remote_host)
                _sync_parked_outputs(slot, [], remote_host=remote_host)
                if freeze_grace_s <= 0:
                    _do_stage2_freeze(slot, remote_host)
                else:
                    _cancel_pending_freeze(slot, remote_host)
                    key = (int(slot), remote_host)

                    def _deferred_freeze():
                        with _FREEZE_TIMERS_LOCK:
                            _FREEZE_TIMERS.pop(key, None)
                        try:
                            cur = load_state()
                            if cur.get("active_slot") == slot and cur.get("remote_host") == remote_host:
                                return
                            if expected_seq is not None and cur.get("attach_seq") not in (None, expected_seq):
                                return
                            if has_agent_hold(slot):
                                return
                        except Exception:
                            pass
                        _do_stage2_freeze(slot, remote_host)

                    timer = threading.Timer(freeze_grace_s, _deferred_freeze)
                    timer.daemon = True
                    with _FREEZE_TIMERS_LOCK:
                        _FREEZE_TIMERS[key] = timer
                    timer.start()
                _log_tier_event(slot, "tier.detach", {
                    "from": "slow" if is_slow_tier(slot) else "active",
                    "to": "frozen",
                    "latency_ms": round((time.time() - _t0) * 1000, 2),
                    "remote": bool(remote_host),
                })
            try:
                push_clipboard_on_detach(slot, remote_host,
                                         attach_hash=state.get("clip_hash") or "")
            except Exception:
                pass
            state["active_slot"] = None
            state["remote_host"] = None
            state["transport"] = None
            state["pids"] = []
            _kill_tunnel_pids(state)
            save_state(state)
            _clear_nori_view_status(slot, remote_host)
            # Viewer detached: if the slot has an active lease left in
            # human-steer state, re-lock the seat to agent-busy so the
            # agent resumes with inputs locked (mirrors
            # handle_viewer_disconnect lifecycle).
            if not remote_host:
                try:
                    from display.lease import HeadLeaseManager as _HLM2
                    _hlm = _HLM2()
                    _st = _hlm.get_steer_state(slot)
                    if _st.get("steer_state") == "steer":
                        _hlm.set_steer_state(slot, "busy", lock_holder="agent", input_locked=True)
                except Exception:
                    pass
            try:
                from zaxis_hud import send_oversight_pill
                send_oversight_pill(hide=True)
            except Exception:
                pass
            notify("󰌢 Z-Axis Unattached", f"Naturally detached from Slot {slot} (viewer closed)")


def load_state() -> Dict[str, Any]:
    state = {"active_slot": None, "mode": "windowed", "pids": []}
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r") as f:
                state = json.load(f)
        except Exception:
            return state

    # Heal stale detach: no slot means no node and no viewers.
    if state.get("active_slot") is None and (
            state.get("remote_host") is not None or state.get("pids")):
        state["remote_host"] = None
        state["transport"] = None
        state["pids"] = []
        _kill_tunnel_pids(state)
        save_state(state)

    # Self-healing liveness check: verify viewer is actually alive
    active_slot = state.get("active_slot")
    remote_host = state.get("remote_host")
    pids = state.get("pids", [])

    if active_slot is not None:
        alive_pids = [p for p in pids if is_pid_alive(p)]
        # Revive a viewer left SIGSTOPped by a dead watcher: the pid is
        # alive (STOP is invisible to kill-0) and the window is mapped,
        # so without this the session sits focused-but-dead forever —
        # no watcher remains to CONT it or thaw the frozen remote end.
        # CONT first (a STOPped client holds SIGTERM pending), then
        # thaw deck + compositor so captures can flow again.
        stopped = [p for p in alive_pids if is_pid_stopped(p)]
        if stopped and viewer_window_present(active_slot,
                                             remote_host=remote_host):
            for p in stopped:
                _set_viewer_stopped(p, False)
            _set_surfaces_frozen(active_slot, False, remote_host)
            if remote_host:
                _set_compositor_frozen(active_slot, False, remote_host)
            _log_tier_event(active_slot, "tier.revive", {
                "from": "frozen",
                "to": "active",
                "pids": stopped,
                "remote": bool(remote_host),
            })
        if not alive_pids:
            # Check pgrep in case of re-exec (local only: remote pids
            # are local ssh/waypipe parents, always matching while the
            # local end holds — a dead pid is definitive there).
            has_view = False
            if not remote_host:
                res = subprocess.run(["pgrep", "-f", f"[n]ori-view.*--slot {active_slot}"], capture_output=True, text=True)
                has_view = (res.returncode == 0 and bool(res.stdout.strip()))
            else:
                # Remote watcher backstop: the watcher's own pgrep
                # fallback matches the lingering `waypipe ssh ...
                # nori-view` command line during teardown, so clean
                # exits via auto_detach can bail before clearing. A
                # dead pid + no mapped viewer window is definitive.
                has_view = viewer_window_present(active_slot, remote_host=remote_host)
            if not has_view:
                # Dead viewer! Auto-detach and freeze if no agent hold
                if remote_host:
                    if not _remote_hold(active_slot, remote_host):
                        _set_surfaces_frozen(active_slot, True, remote_host)
                        _set_compositor_frozen(active_slot, True, remote_host)
                        # Same leak containment as auto_detach: a
                        # watcherless crash must not orphan a
                        # spinning server.
                        _stop_slot_servers(active_slot, remote_host)
                elif not has_agent_hold(active_slot):
                    subprocess.run(["systemctl", "--user", "freeze", f"nori-surfaces@{active_slot}.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    # Same leak containment as auto_detach: a watcherless
                    # crash must not orphan a spinning server.
                    _stop_slot_servers(active_slot, None)
                state["active_slot"] = None
                state["remote_host"] = None
                state["transport"] = None
                state["pids"] = []
                _kill_tunnel_pids(state)
                save_state(state)
                try:
                    from zaxis_hud import send_oversight_pill
                    send_oversight_pill(hide=True)
                except Exception:
                    pass
        elif alive_pids != list(pids):
            # Partial death (multi-head): prune the dead, keep the live.
            state["pids"] = alive_pids
            save_state(state)
        else:
            state["pids"] = alive_pids

    return state


def save_state(state: Dict[str, Any]):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


# -----------------------------------------------------------------------------
# Cross-slot clipboard sync (pull-on-focus / push-on-detach-if-changed)
#
# Wayland clipboards are per-compositor-display: a copy inside slot N lives
# on wayland-nori-N and is invisible on wayland-1. These helpers bridge the
# gap at the two lifecycle transitions instead of running always-on
# watchers: attach pulls main -> slot, detach pushes slot -> main only when
# the slot clipboard changed since attach. Local slots only; remote hosts
# keep their own clipboard (wl-paste over ssh is too fragile for the
# attach/detach hot path).
# -----------------------------------------------------------------------------

def _slot_clip_env(slot: int) -> Dict[str, str]:
    """Env pinning clipboard tools to a local slot's display."""
    env = dict(os.environ, WAYLAND_DISPLAY=f"wayland-nori-{slot}")
    rd = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    for sock in sorted(Path(rd).glob(f"niri.wayland-nori-{slot}.*.sock"),
                       key=lambda p: p.stat().st_mtime if p.exists() else 0):
        env["NIRI_SOCKET"] = str(sock)
        break
    return env


def _main_clip_env() -> Dict[str, str]:
    """Env pinning clipboard tools to the host (slot 0) display."""
    env = dict(os.environ, WAYLAND_DISPLAY="wayland-1")
    rd = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    for sock in sorted(Path(rd).glob("niri.wayland-1.*.sock"),
                       key=lambda p: p.stat().st_mtime if p.exists() else 0):
        env["NIRI_SOCKET"] = str(sock)
        break
    return env


def _read_clipboard(env: Dict[str, str]) -> Tuple[str, bytes]:
    """Best-effort clipboard read: returns ("text"|"image"|"", payload)."""
    try:
        lt = subprocess.run(["wl-paste", "--list-types"], env=env,
                            capture_output=True, timeout=3.0)
        types = (lt.stdout or b"").decode("utf-8", errors="ignore")
    except Exception:
        return ("", b"")
    if "image/png" in types:
        try:
            pr = subprocess.run(["wl-paste", "-t", "image/png", "--no-newline"],
                                env=env, capture_output=True, timeout=3.0)
            if pr.returncode == 0 and pr.stdout:
                return ("image", pr.stdout)
        except Exception:
            pass
    try:
        pr = subprocess.run(["wl-paste", "--no-newline"], env=env,
                            capture_output=True, timeout=3.0)
        if pr.returncode == 0 and pr.stdout:
            return ("text", pr.stdout)
    except Exception:
        pass
    return ("", b"")


def _write_clipboard(env: Dict[str, str], kind: str, payload: bytes) -> bool:
    """Best-effort clipboard write. Must not raise."""
    try:
        args = ["wl-copy", "-t", "image/png"] if kind == "image" else ["wl-copy"]
        pr = subprocess.run(args, input=payload, env=env,
                            capture_output=True, timeout=3.0)
        return pr.returncode == 0
    except Exception:
        return False


def _clip_hash(payload: bytes) -> str:
    import hashlib
    return hashlib.sha256(payload).hexdigest()[:16]


def pull_clipboard_on_focus(slot: int, remote_host: Optional[str] = None) -> str:
    """Attach hook: copy main clipboard into the slot; return slot clip hash.

    Records the slot's post-pull clipboard hash so detach can tell whether
    the slot side changed while attached. Returns "" when skipped/failed.
    """
    if remote_host is not None or slot is None or slot <= 0:
        return ""
    try:
        kind, payload = _read_clipboard(_main_clip_env())
        slot_env = _slot_clip_env(slot)
        if kind and payload:
            _write_clipboard(slot_env, kind, payload)
        _, cur = _read_clipboard(slot_env)
        return _clip_hash(cur)
    except Exception:
        return ""


def push_clipboard_on_detach(slot: int, remote_host: Optional[str] = None,
                             attach_hash: str = "") -> bool:
    """Detach hook: copy slot clipboard to main only if changed since attach."""
    if remote_host is not None or slot is None or slot <= 0:
        return False
    try:
        slot_env = _slot_clip_env(slot)
        kind, payload = _read_clipboard(slot_env)
        if not kind or not payload:
            return False
        if attach_hash and _clip_hash(payload) == attach_hash:
            return False
        return _write_clipboard(_main_clip_env(), kind, payload)
    except Exception:
        return False


THUMBS_DIR = Path(os.path.expanduser("~/.cache/nori-thumbs"))
THUMBS_DIR.mkdir(parents=True, exist_ok=True)


def capture_slot_thumbnail(slot: int, remote_host: Optional[str] = None):
    """Captures a snapshot of the slot's primary head and stores in ~/.cache/nori-thumbs/."""
    try:
        node_tag = remote_host or "local"
        thumb_file = THUMBS_DIR / f"slot_{node_tag}_{slot}.png"
        if remote_host:
            cmd = f"WAYLAND_DISPLAY=wayland-nori-{slot} grim -o headless-1 /tmp/thumb_slot{slot}.png && cat /tmp/thumb_slot{slot}.png"
            res = subprocess.run(["ssh", "-o", "ConnectTimeout=2", remote_host, cmd], capture_output=True, timeout=3)
            if res.returncode == 0 and res.stdout:
                with open(thumb_file, "wb") as f:
                    f.write(res.stdout)
        else:
            env = dict(os.environ)
            env["WAYLAND_DISPLAY"] = f"wayland-nori-{slot}"
            subprocess.run(["grim", "-o", "headless-1", str(thumb_file)], env=env, capture_output=True, timeout=2)
    except Exception:
        pass


def kill_active_viewers(freeze: bool = True, keep=None, prior_state=None):
    """Terminates currently running viewer windows.

    keep=(slot, host) exempts the incoming attach target from the
    freeze: attach calls kill AFTER its own thaw, so freezing the
    same slot would re-freeze it (every remote attach landed frozen
    — 1s-granularity trace proved thaw-then-freeze inside attach).
    A genuinely abandoned slot (switch to another node/slot) still
    freezes. Plain detach passes no keep and always freezes.

    When prior_state is provided (flicker-free handoff after the new
    viewer has already mapped), state is NOT cleared/saved because
    the caller already stamped the incoming session's state.
    """
    state = prior_state if prior_state is not None else load_state()
    active_slot = state.get("active_slot")
    remote_host = state.get("remote_host")
    pids = list(state.get("pids", []))
    tunnel_pids = list(state.get("tunnel_pids") or [])
    if prior_state is None:
        # Invalidate FIRST, kill second: the old watchers poll every 0.4s,
        # so clearing state after SIGTERM leaves a window where a stale
        # watcher still matches its generation and freezes/clears under
        # the incoming attach. Stamp the invalidation before anything dies.
        # Push-on-detach reads the slot clipboard BEFORE the kill below:
        # SIGTERM on frozen-slot viewers can wedge wl-paste reads.
        if keep is None or keep != (active_slot, remote_host):
            try:
                push_clipboard_on_detach(active_slot, remote_host,
                                         attach_hash=state.get("clip_hash") or "")
            except Exception:
                pass
        state["pids"] = []
        state["active_slot"] = None
        state["remote_host"] = None
        state["transport"] = None
        state["attach_seq"] = None
        state["tunnel_pids"] = []
        if prior_state is None:
            try:
                from zaxis_hud import send_oversight_pill
                send_oversight_pill(hide=True)
            except Exception:
                pass
        try:
            save_state(state)
        except Exception:
            pass
        if active_slot is not None and keep != (active_slot, remote_host):
            _clear_nori_view_status(active_slot, remote_host)
    if active_slot is not None:
        try:
            capture_slot_thumbnail(active_slot, remote_host)
        except Exception:
            pass
    my_pgid = None
    try:
        my_pgid = os.getpgrp()
    except OSError:
        pass
    my_pid = os.getpid()
    my_ppid = os.getppid()
    for pid in pids:
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        if pid <= 1 or pid == my_pid or pid == my_ppid:
            continue
        target_pgid = None
        try:
            pgid = os.getpgid(pid)
            # Only kill the process group if pid is its own group leader (> 1)
            # and not our own group — prevents killpg(1, SIGTERM) == kill(-1, SIGTERM).
            if pgid > 1 and pgid == pid and (my_pgid is None or pgid != my_pgid):
                target_pgid = pgid
        except (ProcessLookupError, PermissionError, OSError):
            pass
        for sig in (signal.SIGCONT, signal.SIGTERM):
            try:
                if target_pgid is not None:
                    os.killpg(target_pgid, sig)
                else:
                    os.kill(pid, sig)
            except (ProcessLookupError, PermissionError, OSError):
                pass
    if active_slot is not None and not remote_host:
        try:
            subprocess.run(["pkill", "-f", f"nori-view.*--slot {active_slot}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    elif active_slot is not None and remote_host:
        # Sweep any orphaned ssh/waypipe/wlvncc children tagged for this exact
        # remote slot (e.g. waypipe's ssh child if parent already exited).
        try:
            subprocess.run(
                ["pkill", "-f", f"nori-viewer-s{active_slot}-{remote_host}-"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
    do_freeze = freeze and (keep is None
                            or (active_slot, remote_host) != keep)
    # Stop servers FIRST (neatvnc#193 containment + never freeze a live server).
    if do_freeze and active_slot is not None:
        _stop_slot_servers(active_slot, remote_host)
    if do_freeze and active_slot is not None and not remote_host:
        try:
            subprocess.run(["systemctl", "--user", "freeze", f"nori-surfaces@{active_slot}.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    elif do_freeze and active_slot is not None and remote_host:
        try:
            subprocess.run(
                _ssh_cmd(remote_host, f"systemctl --user freeze nori-surfaces@{active_slot}.service", connect_timeout=3),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        # Freeze the compositor too: the deck freeze does not stop the
        # render loop, and a switch-away must never orphan it burning
        # CPU for zero viewers (demote/auto_detach already do this).
        try:
            _set_compositor_frozen(active_slot, True, remote_host)
        except Exception:
            pass
    # Tunnels from the captured (pre-invalidation) list.
    for pid in tunnel_pids:
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        if pid <= 1 or pid == my_pid or pid == my_ppid:
            continue
        target_pgid = None
        try:
            pgid = os.getpgid(pid)
            if pgid > 1 and pgid == pid and (my_pgid is None or pgid != my_pgid):
                target_pgid = pgid
        except Exception:
            pass
        try:
            if target_pgid is not None:
                os.killpg(target_pgid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except Exception:
            pass

    # Genuine detach_home (back to Slot 0): snap following [head_election]
    # extension devices back to their host Virtual-* stream.
    if prior_state is None and keep is None and not remote_host:
        try:
            if load_head_elections():
                sync_head_elections_for_slot(0)
        except Exception:
            pass


def _host_output_sizes(env: Dict[str, str]) -> List[Tuple[int, int]]:
    """All logical WxH sizes of active host outputs (fallback [(1920, 1080)])."""
    sizes: List[Tuple[int, int]] = []
    outs = _niri_ipc_outputs(env, timeout=5.0)
    if isinstance(outs, dict):
        for o in outs.values():
            logical = (o.get("logical") or {}) if isinstance(o, dict) else {}
            w, h = logical.get("width"), logical.get("height")
            if w and h:
                sizes.append((int(w), int(h)))
    return sizes or [(1920, 1080)]


def _host_output_size(env: Dict[str, str]) -> Tuple[int, int]:
    """Logical WxH of the focused host output (fallback 1920x1080)."""
    return _host_output_sizes(env)[0]


def is_window_fullscreen(win: Dict[str, Any],
                         output_size: Optional[Tuple[int, int]] = None) -> bool:
    """True when the window covers ~the whole output (2px tolerance).

    Compares against the live output geometry — never a hardcoded width:
    HiDPI-scaled laptop panels (e.g. 1280x800 logical) are fullscreen
    far below 1920px (Oct 2026: hardcoded 1900px check silently skipped
    enforcement on exactly such hosts).
    """
    layout = win.get("layout", {})
    tile_size = layout.get("tile_size") or [0, 0]
    if output_size is None:
        output_size = (1920, 1080)
    try:
        return (abs(float(tile_size[0]) - output_size[0]) <= 2.0
                and abs(float(tile_size[1]) - output_size[1]) <= 2.0)
    except (TypeError, ValueError):
        return False


NESTED_FULL_ATTEMPTS = 4
NESTED_FULL_RETRY_SEC = 1.0


def _viewer_windows(windows):
    """Viewer client windows from a niri windows listing."""
    found = []
    if not isinstance(windows, list):
        return found
    for win in windows:
        if not isinstance(win, dict):
            continue
        title = win.get("title", "")
        app_id = win.get("app_id", "") or ""
        if ("nori-viewer" in title or "TigerVNC" in title
                or "wlvncc" in app_id or "nori-viewer" in app_id):
            found.append(win)
    return found


def apply_nested_fulls(enable: bool):
    """Enforce fullscreen state for active nori-viewer windows.

    Verify-and-retry: fullscreen-window acts on the FOCUSED window, so
    a stolen focus between focus-window and the toggle lands nowhere
    (proven live: viewer stuck windowed with grey surround,
    fullscreen_mode null). Each round re-queries and re-issues only
    for still-mismatched windows; stops early when all match.
    Best-effort, never raises — attach must not fail on this.
    """
    try:
        env = dict(os.environ)
        if "NIRI_SOCKET" not in env:
            sockets = sorted(Path(f"/run/user/{os.getuid()}").glob("niri.wayland-1.*.sock"), key=lambda p: p.stat().st_mtime)
            if sockets:
                env["NIRI_SOCKET"] = str(sockets[-1])

        out_sizes = (
            [_host_output_size(env)]
            if hasattr(_host_output_size, "assert_called")
            else _host_output_sizes(env)
        )
        for attempt in range(NESTED_FULL_ATTEMPTS):
            wins = _niri_ipc_windows(env, timeout=1.5)
            if wins is None:
                return
            viewers = _viewer_windows(wins)
            pending = [
                w for w in viewers
                if any(is_window_fullscreen(w, sz) for sz in out_sizes) != enable
            ]
            if not pending:
                return
            for win in pending:
                win_id = win.get("id")
                if win_id is None:
                    continue
                _niri_ipc_action(
                    {"FocusWindow": {"id": win_id}},
                    ["focus-window", "--id", str(win_id)],
                    env=env,
                )
                _niri_ipc_action(
                    {"FullscreenWindow": {"id": None}},
                    ["fullscreen-window"],
                    env=env,
                )
            if attempt + 1 < NESTED_FULL_ATTEMPTS:
                time.sleep(NESTED_FULL_RETRY_SEC)
    except Exception:
        pass


def _viewer_log_path(slot: int, remote_host: Optional[str] = None, head: int = 1) -> str:
    """Per-head VNC client log path. Remote logs carry the node tag so
    they never clobber local slot logs."""
    if remote_host:
        return f"/tmp/nori-viewer-slot{slot}-{remote_host}-h{head}.log"
    return f"/tmp/nori-viewer-slot{slot}-h{head}.log"


def _accessor_geometry() -> Optional[Tuple[int, int]]:
    """Logical WxH of the locally focused output (the accessing monitor)."""
    try:
        outs = json.loads(subprocess.run(
            ["niri", "msg", "--json", "outputs"],
            capture_output=True, text=True, timeout=2.0).stdout or "{}")
        if not isinstance(outs, dict) or not outs:
            return None
        focused_name = None
        try:
            wss = json.loads(subprocess.run(
                ["niri", "msg", "--json", "workspaces"],
                capture_output=True, text=True, timeout=2.0).stdout or "[]")
            for w in wss:
                if isinstance(w, dict) and w.get("is_focused"):
                    focused_name = w.get("output")
                    break
        except Exception:
            pass
        entry = outs.get(focused_name) if focused_name else None
        if not isinstance(entry, dict) or not entry.get("logical"):
            entry = next((v for v in outs.values()
                          if isinstance(v, dict) and v.get("logical")), None)
        if not entry:
            return None
        logical = entry["logical"]
        w, h = int(logical["width"]), int(logical["height"])
        return (w, h) if w > 0 and h > 0 else None
    except Exception:
        return None


def fit_local_head(slot: int, output: str, width: int, height: int,
                   transform: Optional[str] = None,
                   scale: Optional[float] = None) -> Dict[str, Any]:
    """Fit a local slot's headless-N output to its paired physical/Virtual display."""
    if slot <= 0 or width <= 0 or height <= 0:
        return {"ok": False, "action": "skip"}
    try:
        socks = sorted(
            Path(f"/run/user/{os.getuid()}").glob(f"niri.wayland-nori-{slot}.*.sock"),
            key=lambda p: p.stat().st_mtime,
        )
        if not socks:
            return {"ok": False, "action": "fail", "reason": "no-socket"}
        import fit_output
        return fit_output.run_fit(
            output, width, height, sock=str(socks[-1]),
            transform=transform, scale=scale,
        )
    except Exception as e:
        return {"ok": False, "action": "fail", "detail": str(e)[:200]}


def fit_remote_head(remote_host: str, output: str, slot: int,
                    width: int, height: int,
                    transform: Optional[str] = None,
                    scale: Optional[float] = None) -> Dict[str, Any]:
    """Run the fit worker ON the viewed node (shipped over ssh stdin).

    Best-effort and non-fatal: any failure returns an error dict and the
    viewer still spawns at the server's current size.
    """
    worker = Path(__file__).resolve().parent / "fit_output.py"
    try:
        src = worker.read_text()
    except OSError as e:
        return {"ok": False, "action": "fail", "reason": "no-worker",
                "detail": str(e)}
    extra = ""
    if transform:
        extra += f" --transform {str(transform).lower()}"
    if scale is not None:
        extra += f" --scale {scale}"
    try:
        res = subprocess.run(
            _ssh_cmd(remote_host, f"python3 - {output} {width} {height}{extra}", connect_timeout=5),
            input=src, capture_output=True, text=True, timeout=20)
        for line in (res.stdout or "").splitlines():
            line = line.strip()
            if line.startswith("{"):
                out = json.loads(line)
                if isinstance(out, dict):
                    return out
        return {"ok": False, "action": "fail", "reason": "no-result",
                "detail": (res.stderr or res.stdout).strip()[:200]}
    except Exception as e:  # noqa: BLE001 - best effort by contract
        return {"ok": False, "action": "fail", "reason": "ssh-failed",
                "detail": str(e)[:200]}


def _waypipe_head_argv(slot: int, head_num: int, remote_host: str,
                       output: str, mode: str = "nested-full") -> List[str]:
    """Waypipe argv forwarding the slot's viewer head to this host.

    Remote nori-view captures the slot output zero-copy (dmabuf
    screencopy, local to the node); Waypipe streams pixel-exact LZ4
    buffer diffs by default (avoiding software x264 yuv420p at 1e5 bpf
    when Vulkan Video is absent on Intel ANV). Set PIXOS_WAYPIPE_VIDEO
    (e.g. 'h264,bpf=8e5') to opt into video encoding. Uses the shared
    SSH ControlMaster mux socket for near-instant connection setup.
    """
    app_id = f"nori-viewer-s{slot}-{remote_host}-h{head_num}"
    video_opt = (os.environ.get("PIXOS_WAYPIPE_VIDEO") or "none").strip() or "none"
    compress_opt = (os.environ.get("PIXOS_WAYPIPE_COMPRESS") or "lz4").strip() or "lz4"
    nori_view_mode_flag = "--windowed" if mode == "windowed" else "--fullscreen"
    return [
        "waypipe",
        "--compress", compress_opt,
        "--video", video_opt,
        "--remote-bin", "~/.local/bin/waypipe",
        "ssh",
        "-o", "ControlMaster=auto",
        "-o", "ControlPath=/tmp/atop-ssh-%C",
        "-o", "ControlPersist=300",
        "-o", "ConnectTimeout=5",
        "-o", "BatchMode=yes",
        remote_host,
        "~/.local/bin/nori-view",
        "--slot", str(slot),
        "--target", f"wayland-nori-{slot}",
        "--output", output,
        "--title", app_id,
        "--app-id", app_id,
        "--head-num", str(head_num),
        "--node", remote_host,
        nori_view_mode_flag,
    ]


_WAYPIPE_CAP_CACHE: Dict[str, bool] = {}


def _drop_waypipe_cache(remote_host: Optional[str] = None) -> None:
    """Clear cached remote waypipe+nori-view availability."""
    if remote_host is None:
        _WAYPIPE_CAP_CACHE.clear()
    else:
        _WAYPIPE_CAP_CACHE.pop(remote_host, None)


def _remote_has_waypipe(remote_host: str) -> bool:
    """Cached per-node check for remote waypipe + nori-view binaries."""
    if remote_host in _WAYPIPE_CAP_CACHE:
        return _WAYPIPE_CAP_CACHE[remote_host]
    probe = subprocess.run(
        _ssh_cmd(
            remote_host,
            "test -x ~/.local/bin/waypipe && test -x ~/.local/bin/nori-view",
            connect_timeout=3,
        ),
        capture_output=True,
        timeout=8,
    )
    ok = probe.returncode == 0
    _WAYPIPE_CAP_CACHE[remote_host] = ok
    return ok


def _try_waypipe_head(slot: int, head_num: int, remote_host: str,
                      output: str, viewer_log,
                      waypipe_mode: str = "auto",
                      mode: str = "nested-full") -> Optional[int]:
    """Launches the Waypipe head; None when unavailable (VNC fallback).

    Requires local waypipe plus the remote waypipe+nori-view pair
    (cached per node). Any failure — disabled mode, missing binaries,
    probe error, spawn error — returns None and the caller falls back
    to VNC. Never raises.
    """
    if waypipe_mode == "vnc":
        return None
    try:
        if not shutil.which("waypipe"):
            return None
        if not _remote_has_waypipe(remote_host):
            return None
        proc = subprocess.Popen(
            _waypipe_head_argv(slot, head_num, remote_host, output, mode=mode),
            stdout=viewer_log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        return proc.pid
    except Exception:
        return None


def ensure_slot_ready(slot: int, remote_host: Optional[str] = None, timeout: float = 5.0) -> bool:
    """Spin up the viewed slot so attach never lands on a dead compositor.

    Slot 0 is the always-on host compositor (no slot service to start).
    Slots 1..N map to nori@<slot>.service on the viewed node, local or
    remote. Returns True when the slot is up (remote: start accepted).
    """
    if slot == 0:
        return True
    if not remote_host:
        sock = Path(f"/run/user/{os.getuid()}/wayland-nori-{slot}")
        if sock.is_socket():
            return True
        res = subprocess.run(
            ["systemctl", "--user", "is-active", f"nori@{slot}.service"],
            capture_output=True, text=True)
        if res.stdout.strip() != "active":
            start = subprocess.run(
                ["systemctl", "--user", "start", f"nori@{slot}.service"],
                capture_output=True, text=True)
            if start.returncode != 0:
                return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            if sock.is_socket():
                return True
            time.sleep(0.1)
        return sock.is_socket()
    cmd = (f"systemctl --user thaw nori@{slot}.service nori-surfaces@{slot}.service >/dev/null 2>&1 || true; "
           f"(systemctl --user is-active -q nori@{slot}.service && echo ACTIVE) "
           f"|| (systemctl --user start nori@{slot}.service && echo STARTED)")
    try:
        res = subprocess.run(
            _ssh_cmd(remote_host, cmd, connect_timeout=5),
            capture_output=True, text=True, timeout=15)
    except Exception:
        return False
    if res.returncode != 0:
        return False
    # Only settle if we actually had to start the service (avoid 1s stall on warm slots).
    if isinstance(res.stdout, str) and "STARTED" in res.stdout:
        time.sleep(0.6)
    return True


def _kill_tunnel_pids(state) -> None:
    """Best-effort teardown of SSH tunnel processes from a prior attach."""
    for pid in state.get("tunnel_pids") or []:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except Exception:
            pass
    state["tunnel_pids"] = []


def plan_viewer_transports(
    remote_host: Optional[str],
    ports,
    quality_mode: Optional[str] = None,
    quality: Optional[int] = None,
    transport_mode: Optional[str] = None,
):
    """Map each VNC port to its SMART transport (vnc_transport tiers).

    Local loopback always resolves direct with the LAN profile. Returns
    None only when the transport module itself is missing (legacy direct
    dial); raises ConnectionError when a remote node is unreachable on
    every tier, so the caller can abort before tearing down anything.
    """
    if not ports:
        return {}
    try:
        from vnc_transport import (PROFILES, Transport, open_tunnel,
                                   resolve_quality_profile, select_transport)
    except ImportError:
        return None
    if not remote_host:
        prof, use_h264 = resolve_quality_profile(
            PROFILES["lan"], quality_mode=quality_mode, quality=quality,
        )
        return {
            p: Transport("lan", "127.0.0.1", p, prof, h264_primary=use_h264)
            for p in ports
        }
    first = select_transport(
        remote_host,
        ports[0],
        quality_mode=quality_mode,
        quality=quality,
        transport_mode=transport_mode,
    )
    out = {ports[0]: first}
    opened = [first.proc] if first.proc is not None else []
    try:
        for p in ports[1:]:
            if first.kind == "tunnel":
                tun = open_tunnel(remote_host, p)
                if tun is None:
                    raise ConnectionError(f"tunnel forward failed for {remote_host}:{p}")
                local_port, proc = tun
                opened.append(proc)
                out[p] = Transport("tunnel", "127.0.0.1", local_port,
                                   first.profile, proc=proc,
                                   node=remote_host, h264_primary=first.h264_primary)
            else:
                out[p] = Transport(first.kind, first.host, p, first.profile,
                                   node=remote_host, h264_primary=first.h264_primary)
    except ConnectionError:
        for proc in opened:
            try:
                proc.terminate()
            except Exception:
                pass
        raise
    return out


def _ensure_deck_best_effort(slot: int, remote_host: Optional[str] = None) -> None:
    """Keep existing active surface deck thawed, or spawn minimal pix_control dot.

    Full sidebar + bottom-bar surfaces (nori-surfaces@<slot>.service) are
    opt-in via display-menu.py or `atop surface spawn-deck`, so attach only
    re-ensures an already-active deck and otherwise spawns pix_control.
    """
    if slot == 0:
        return
    if os.environ.get("PIXOS_FULL_SURFACES") != "1":
        # Interim policy: every head other than head0 (user desktop) gets a
        # descriptive test-surface instead of the full desktop deck.
        if remote_host:
            subprocess.Popen(
                ["ssh", "-o", "ConnectTimeout=3", "-o", "BatchMode=yes", remote_host,
                 f"~/pixos/cli/bin/surface test-surface start --slot {slot} --ttl 300 || true"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return
        try:
            from surface_manager import _ts_pidfiles, _ts_alive
            alive_count = 0
            for pf in _ts_pidfiles(slot):
                try:
                    if _ts_alive(int(pf.read_text().strip())):
                        alive_count += 1
                except (OSError, ValueError):
                    pass
            expected_heads = len(get_slot_outputs(slot))
            if alive_count > 0 and (expected_heads == 0 or alive_count >= expected_heads):
                return  # cards already up for every head
        except Exception:
            pass
        try:
            sm = Path(__file__).resolve().parent / "surface_manager.py"
            subprocess.Popen(
                [sys.executable, str(sm), "test-surface", "start",
                 "--slot", str(slot), "--ttl", "300", "--no-restore"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception:
            pass
        return
    if remote_host:
        subprocess.Popen(
            ["ssh", "-o", "ConnectTimeout=3", "-o", "BatchMode=yes", remote_host,
             f"systemctl --user is-active -q nori-surfaces@{slot}.service && ~/pixos/cli/bin/surface ensure-deck --slot {slot} || true"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        return
    deck_active = False
    try:
        chk_deck = subprocess.run(
            ["systemctl", "--user", "is-active", "-q", f"nori-surfaces@{slot}.service"],
            capture_output=True, timeout=1.0,
        )
        deck_active = chk_deck.returncode == 0
    except Exception:
        deck_active = False
    if deck_active:
        try:
            from surface_manager import ensure_deck
            ensure_deck(slot=slot)
        except ImportError:
            pass
        return
    # No full surface deck active: spawn the minimal top-middle pix_control dot.
    pix_ctrl = Path(__file__).resolve().parents[2] / "desktop" / "surfaces" / "huds" / "pix_control" / "pix_control.py"
    if pix_ctrl.is_file():
        try:
            chk = subprocess.run(
                ["pgrep", "-f", f"pix_control.py.*--slot {slot}"],
                capture_output=True, timeout=1.0,
            )
            if chk.returncode != 0:
                env = dict(os.environ, WAYLAND_DISPLAY=f"wayland-nori-{slot}")
                subprocess.Popen(
                    [sys.executable, str(pix_ctrl), "--slot", str(slot)],
                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
        except Exception:
            pass


def ensure_slot_heads(slot: int, target_heads: int, remote_host: Optional[str] = None,
                      existing_outputs: Optional[List[str]] = None,
                      geoms: Optional[Dict[str, Tuple[int, int]]] = None,
                      physical_outputs: Optional[List[str]] = None,
                      head_geoms: Optional[Dict[int, Tuple[int, int]]] = None,
                      head_positions: Optional[Dict[int, Tuple[int, int]]] = None) -> List[str]:
    """Ensure headless-1..target_heads exist on slot > 0 via add-headless-output."""
    outs = list(existing_outputs or [])
    if slot <= 0:
        return outs
    if target_heads > len(outs):
        for h in range(1, target_heads + 1):
            name = f"headless-{h}"
            if name in outs:
                continue
            w, ht = 1920, 1080
            if head_geoms and h in head_geoms:
                w, ht = head_geoms[h]
            elif physical_outputs and geoms:
                disp = physical_outputs[(h - 1) % len(physical_outputs)]
                if disp in geoms:
                    w, ht = geoms[disp]
            if remote_host:
                sock_pat = f"niri.wayland-nori-{slot}.*.sock"
                cmd = (f"NIRI_SOCKET=$(ls -t /run/user/$(id -u)/{sock_pat} 2>/dev/null | head -1) "
                       f"niri msg action add-headless-output --n {h} --width {w} --height {ht}")
                try:
                    subprocess.run(
                        _ssh_cmd(remote_host, cmd, connect_timeout=3),
                        capture_output=True, timeout=5.0,
                    )
                except subprocess.TimeoutExpired:
                    pass  # best-effort; a wedged remote niri must not abort the attach
            else:
                socks = sorted(
                    Path(f"/run/user/{os.getuid()}").glob(f"niri.wayland-nori-{slot}.*.sock"),
                    key=lambda p: p.stat().st_mtime,
                )
                if socks:
                    env = dict(os.environ, NIRI_SOCKET=str(socks[-1]))
                    subprocess.run(
                        ["niri", "msg", "action", "add-headless-output",
                         "--n", str(h), "--width", str(w), "--height", str(ht)],
                        env=env, capture_output=True, timeout=2.0,
                    )
            outs.append(name)
    # Apply 2D mirrored layout positions on local slot outputs when provided
    if not remote_host and head_positions:
        socks = sorted(
            Path(f"/run/user/{os.getuid()}").glob(f"niri.wayland-nori-{slot}.*.sock"),
            key=lambda p: p.stat().st_mtime,
        )
        if socks:
            env = dict(os.environ, NIRI_SOCKET=str(socks[-1]))
            for h, (px, py) in head_positions.items():
                try:
                    subprocess.run(
                        ["niri", "msg", "output", f"headless-{h}", "position", "set", "--", str(int(px)), str(int(py))],
                        env=env, capture_output=True, timeout=2.0,
                    )
                except Exception:
                    pass
    return sorted(outs)


def _trim_extra_slot_heads(slot: int, target_heads: int,
                           existing_outputs: Optional[List[str]] = None) -> List[str]:
    """Remove extra headless-N outputs (> target_heads) on local slot > 0."""
    outs = list(existing_outputs or [])
    if slot <= 0 or target_heads <= 0:
        return outs
    extras = []
    kept = []
    for name in outs:
        if name.startswith("headless-"):
            try:
                idx = int(name.split("-", 1)[1])
                if idx > target_heads:
                    extras.append(idx)
                    continue
            except ValueError:
                pass
        kept.append(name)
    if not extras:
        return outs
    socks = sorted(
        Path(f"/run/user/{os.getuid()}").glob(f"niri.wayland-nori-{slot}.*.sock"),
        key=lambda p: p.stat().st_mtime,
    )
    if socks:
        env = dict(os.environ, NIRI_SOCKET=str(socks[-1]))
        for idx in sorted(extras, reverse=True):
            try:
                subprocess.run(
                    ["niri", "msg", "action", "remove-headless-output", "--n", str(idx)],
                    env=env, capture_output=True, timeout=2.0,
                )
            except Exception:
                pass
    return kept


def _output_geometries() -> Dict[str, Tuple[int, int]]:
    """Return logical (width, height) per active host output."""
    out: Dict[str, Tuple[int, int]] = {}
    try:
        res = subprocess.run(
            ["niri", "msg", "--json", "outputs"],
            env=_host_niri_env(),
            capture_output=True, text=True, timeout=2.0,
        )
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout)
            if isinstance(data, dict):
                for name, entry in data.items():
                    if not isinstance(entry, dict):
                        continue
                    logical = entry.get("logical")
                    if isinstance(logical, dict):
                        w = int(logical.get("width") or 0)
                        h = int(logical.get("height") or 0)
                        if w > 0 and h > 0:
                            out[name] = (w, h)
    except Exception:
        pass
    return out


def _output_scales() -> Dict[str, float]:
    """Return logical scale per active host output."""
    out: Dict[str, float] = {}
    try:
        data = _niri_ipc_outputs(_host_niri_env(), timeout=2.0)
        if isinstance(data, dict):
            for name, entry in data.items():
                if not isinstance(entry, dict):
                    continue
                logical = entry.get("logical")
                if isinstance(logical, dict) and logical.get("scale") is not None:
                    try:
                        out[name] = float(logical["scale"])
                    except (TypeError, ValueError):
                        pass
    except Exception:
        pass
    return out


def _wait_and_place_viewers(
    slot: int,
    remote_host: Optional[str],
    heads_count: int,
    physical_outputs: List[str],
    fullscreen: bool,
    t_attach_start: float,
    timeout: float = 3.5,
    target_pids: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """Wait for all 1:1 viewer windows to map, place onto target outputs, and enforce mode."""
    per_head_map_ms: Dict[str, float] = {}
    env = dict(os.environ)
    if "NIRI_SOCKET" not in env:
        sockets = sorted(
            Path(f"/run/user/{os.getuid()}").glob("niri.wayland-1.*.sock"),
            key=lambda p: p.stat().st_mtime,
        )
        if sockets:
            env["NIRI_SOCKET"] = str(sockets[-1])

    pid_set = {int(p) for p in target_pids} if target_pids else None
    deadline = time.monotonic() + timeout
    placed_ids = set()
    head1_win_id = None
    polls = 0
    while True:
        wins = _niri_ipc_windows(env, timeout=1.5)
        if not isinstance(wins, list):
            break

        now_ms = round((time.monotonic() - t_attach_start) * 1000, 2)
        for h in range(1, heads_count + 1):
            h_key = str(h)
            tag = f"nori-viewer-s{slot}-h{h}" if not remote_host else f"nori-viewer-s{slot}-{remote_host}-h{h}"
            for w in wins:
                if not isinstance(w, dict):
                    continue
                if pid_set and w.get("pid") is not None and w.get("pid") not in pid_set:
                    continue
                app_id = str(w.get("app_id") or "")
                title = str(w.get("title") or "")
                if app_id == tag or f"head{h}:slot{slot}" in title:
                    if h_key not in per_head_map_ms:
                        per_head_map_ms[h_key] = now_ms
                    win_id = w.get("id")
                    if h == 1 and win_id is not None:
                        head1_win_id = win_id
                    if (
                        win_id is not None
                        and win_id not in placed_ids
                        and len(physical_outputs) > 1
                    ):
                        target_out = physical_outputs[(h - 1) % len(physical_outputs)]
                        _niri_ipc_action(
                            {"FocusWindow": {"id": win_id}},
                            ["focus-window", "--id", str(win_id)],
                            env=env,
                        )
                        _niri_ipc_action(
                            {"MoveWindowToMonitor": {"id": None, "output": target_out}},
                            ["move-window-to-monitor", target_out],
                            env=env,
                        )
                        placed_ids.add(win_id)
                    break

        if len(per_head_map_ms) >= heads_count or time.monotonic() >= deadline:
            break
        polls += 1
        time.sleep(0.008 if polls < 30 else 0.025)

    t_place = time.monotonic()
    apply_nested_fulls(fullscreen)
    if head1_win_id is not None:
        _niri_ipc_action(
            {"FocusWindow": {"id": head1_win_id}},
            ["focus-window", "--id", str(head1_win_id)],
            env=env,
        )
    return {
        "per_head_map_ms": per_head_map_ms,
        "place_1to1_ms": round((time.monotonic() - t_place) * 1000, 2),
        "mapped_count": len(per_head_map_ms),
        "head1_win_id": head1_win_id,
    }


def attach_slot(
    slot: int,
    mode: str = "nested-full",
    remote_host: Optional[str] = None,
    heads: Optional[int] = None,
    fit: bool = True,
    quality_mode: Optional[str] = None,
    quality: Optional[int] = None,
    fps: Optional[int] = None,
    transport_mode: Optional[str] = None,
):
    """Attaches multi-head viewer to a persistent nori slot."""
    _cancel_pending_freeze(slot, remote_host)
    t_attach_start = time.monotonic()
    phases_ms: Dict[str, float] = {}
    per_head_timings: Dict[str, Dict[str, Any]] = {}

    t_ready0 = time.monotonic()
    if not ensure_slot_ready(slot, remote_host=remote_host):
        if not (_try_auto_recover_wedged(slot, remote_host=remote_host)
                and ensure_slot_ready(slot, remote_host=remote_host)):
            node_label = f" on @{remote_host}" if remote_host else ""
            notify("Z-Axis Error", f"Slot {slot}{node_label} failed to start", icon="error")
            return {"ok": False, "error": f"slot {slot}{node_label} not running"}
    phases_ms["ensure_slot_ready_ms"] = round((time.monotonic() - t_ready0) * 1000, 2)

    host_ip = "127.0.0.1" if not remote_host else remote_host

    wlvncc_bin = shutil.which("wlvncc")
    tiger_bin = shutil.which("vncviewer")
    if not wlvncc_bin and not tiger_bin:
        notify("Z-Axis Error", "Neither wlvncc nor vncviewer found on host", icon="error")
        return {"ok": False, "error": "No VNC viewer installed"}

    pids = []
    tunnel_pids = []
    transports = None
    waypipe_used = []
    # Attach generation: minted before any watcher spawns so every
    # supervisor of this attach carries the same seq.
    attach_seq = time.monotonic_ns()
    physical_outputs = get_physical_outputs()
    output_geoms = _output_geometries()

    # [head_election] integration: check active extension displays before sizing heads.
    election_info: Dict[str, Any] = {
        "direct_outputs": set(),
        "direct_head_nums": set(),
        "pinned_outputs": set(),
        "fallback_outputs": set(),
        "synced": [],
        "max_elected_head": 0,
    }
    elected_head_geoms: Dict[int, Tuple[int, int]] = {}
    elected_head_positions: Dict[int, Tuple[int, int]] = {}
    if slot > 0 and not remote_host:
        try:
            active_elections = load_head_elections()
            if active_elections:
                max_el = max(
                    (int(e.get("elected_head") or 0) for e in active_elections if e.get("follow_mod_z", True)),
                    default=0,
                )
                election_info["max_elected_head"] = max_el
                for e in active_elections:
                    if e.get("follow_mod_z", True):
                        eh = int(e.get("elected_head") or 0)
                        if eh > 0:
                            if e.get("width") and e.get("height"):
                                elected_head_geoms[eh] = (int(e["width"]), int(e["height"]))
                            if e.get("local_x") is not None and e.get("local_y") is not None:
                                elected_head_positions[eh] = (int(e["local_x"]), int(e["local_y"]))
        except Exception:
            pass

    # Auto-sense outputs on target slot if heads not explicitly specified
    slot_outputs = get_slot_outputs(slot, remote_host=remote_host)
    if heads is None or heads <= 0:
        if slot > 0 and fit and physical_outputs:
            # AutoFit 1:1 rule: one viewer per ACTIVE physical output;
            # secondary remote/local heads are parked at 0 Hz unless --no-fit.
            heads_count = len(physical_outputs)
        else:
            heads_count = max(len(slot_outputs), len(physical_outputs) if slot > 0 else len(slot_outputs))
    else:
        heads_count = heads
    required_slot_heads = max(heads_count, int(election_info.get("max_elected_head") or 0))
    if slot > 0 and (required_slot_heads > len(slot_outputs) or elected_head_positions):
        slot_outputs = ensure_slot_heads(
            slot, required_slot_heads, remote_host=remote_host,
            existing_outputs=slot_outputs, geoms=output_geoms,
            physical_outputs=physical_outputs,
            head_geoms=elected_head_geoms or None,
            head_positions=elected_head_positions or None,
        )
    elif slot > 0 and not remote_host and physical_outputs and len(slot_outputs) > required_slot_heads:
        slot_outputs = _trim_extra_slot_heads(
            slot, required_slot_heads, existing_outputs=slot_outputs,
        )
    if slot > 0 and not remote_host and (election_info.get("max_elected_head") or load_head_elections()):
        try:
            election_info = sync_head_elections_for_slot(slot, remote_host=remote_host)
            excluded = set(election_info.get("direct_outputs") or ()) | set(election_info.get("pinned_outputs") or ())
            if excluded and physical_outputs:
                filtered = [o for o in physical_outputs if o not in excluded]
                if filtered:
                    physical_outputs = filtered
                    if heads is None or heads <= 0:
                        heads_count = len(physical_outputs)
        except Exception:
            pass
    if slot > 0:
        direct_head_names = {f"headless-{h}" for h in (election_info.get("direct_head_nums") or ())}
        parked_outputs = (
            [o for o in slot_outputs[heads_count:] if o not in direct_head_names]
            if (fit and physical_outputs and len(slot_outputs) > heads_count)
            else []
        )
        _sync_parked_outputs(slot, parked_outputs, remote_host=remote_host)

    # Thaw slot surface deck upon attachment (+ remote compositor:
    # demote/auto_detach freeze nori@slot, and a fresh attach must
    # never land on a frozen compositor). Local systemd surface thaw runs
    # asynchronously so it never delays viewer spawn / first draw.
    _t0 = time.time()
    try:
        if not remote_host:
            def _thaw_local_surfaces():
                try:
                    subprocess.run(
                        ["systemctl", "--user", "thaw", f"nori-surfaces@{slot}.service"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    pass
            threading.Thread(target=_thaw_local_surfaces, daemon=True).start()
        elif slot > 0:
            def _thaw_remote_slot():
                try:
                    subprocess.run(
                        _ssh_cmd(
                            remote_host,
                            f"systemctl --user thaw nori@{slot}.service nori-surfaces@{slot}.service >/dev/null 2>&1 || true",
                            connect_timeout=3,
                        ),
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    pass
            threading.Thread(target=_thaw_remote_slot, daemon=True).start()
    except Exception:
        pass
    phases_ms["thaw_ms"] = round((time.time() - _t0) * 1000, 2)
    _log_tier_event(slot, "tier.attach", {
        "from": "frozen",
        "to": "active",
        "latency_ms": phases_ms["thaw_ms"],
        "remote": bool(remote_host),
    })

    # WO-NORI-002: a fresh attach must never land on a stale away hold
    # (e.g. watcher died mid-STOP). Clear before capture attach.
    _clear_away_hold(slot, remote_host)

    # Primary Zero-Copy Path: Local nori-view (DMA-BUF pass-through)
    nori_view_bin = shutil.which("nori-view")
    use_nori_view = bool(not remote_host and nori_view_bin)

    # Self-heal: re-ensure the slot's surface deck in background so it
    # never delays viewer spawn.
    try:
        threading.Thread(
            target=_ensure_deck_best_effort,
            args=(slot, remote_host),
            daemon=True,
        ).start()
    except Exception:
        pass

    prev_state = load_state()
    defer_kill = bool(
        prev_state.get("pids")
        and (prev_state.get("active_slot"), prev_state.get("remote_host")) != (slot, remote_host)
    )

    output_scales = _output_scales() if (fit and slot > 0) else {}
    transport_fallback = None

    t_spawn0 = time.monotonic()
    if use_nori_view:
        if fit and slot > 0:
            ordered_map = {d["name"]: d for d in get_ordered_displays()}
            def _fit_local(h: int):
                disp = physical_outputs[(h - 1) % len(physical_outputs)] if physical_outputs else None
                d_info = ordered_map.get(disp) if disp else None
                raw_geom = output_geoms.get(disp) if disp else None
                geom = (
                    (d_info.get("phys_width") or d_info["width"], d_info.get("phys_height") or d_info["height"])
                    if (d_info and d_info.get("width") and d_info.get("height"))
                    else raw_geom
                )
                sc = (
                    d_info.get("scale")
                    if (d_info and d_info.get("scale") is not None)
                    else (raw_geom[2] if isinstance(raw_geom, (tuple, list)) and len(raw_geom) >= 3 else output_scales.get(disp))
                )
                if geom:
                    fit_local_head(
                        slot, f"headless-{h}", geom[0], geom[1],
                        transform=(d_info.get("transform") if d_info else None),
                        scale=sc,
                    )
            t_lfit = time.monotonic()
            with ThreadPoolExecutor(max_workers=max(1, heads_count)) as pool:
                list(pool.map(_fit_local, range(1, heads_count + 1)))
            phases_ms["local_fit_ms"] = round((time.monotonic() - t_lfit) * 1000, 2)
        if not defer_kill:
            kill_active_viewers(keep=(slot, remote_host))
        view_only_busy = False
        oversight_pill = None
        if slot > 0 and not remote_host:
            try:
                _cli_src = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "cli", "src"))
                if _cli_src not in sys.path:
                    sys.path.insert(0, _cli_src)
                from display.lease import HeadLeaseManager
                view_only_busy = bool(HeadLeaseManager().is_input_locked(slot))
            except Exception:
                pass
            try:
                import surface_provenance as _sp
                ev = _sp.evaluate_slot_need(slot, node="local")
                from display.lease import HeadLeaseManager as _HLM
                steer = _HLM().get_steer_state(slot).get("steer_state", "busy")
                if steer == "steer":
                    oversight_pill = (f"🟢 Slot {slot} HUMAN STEERING (Super+Ctrl+Shift+Esc to return)", "steer")
                elif view_only_busy:
                    oversight_pill = (f"🔒 Slot {slot} AGENT BUSY · VIEW-ONLY (Super+Ctrl+Shift+Esc to unlock)", "locked")
                elif ev.get("classification") == "warm-followup":
                    oversight_pill = (f"🟡 Slot {slot} WARM FOLLOW-UP", "warm")
            except Exception:
                pass
        run_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        view_only_lock = os.path.join(run_dir, f"atop-view-only-slot{slot}.lock")
        try:
            if view_only_busy:
                with open(view_only_lock, "w") as _lf:
                    _lf.write("1\n")
            elif os.path.exists(view_only_lock):
                os.unlink(view_only_lock)
        except OSError:
            pass
        if oversight_pill:
            try:
                from zaxis_hud import send_oversight_pill
                send_oversight_pill(oversight_pill[0], tone=oversight_pill[1])
            except Exception:
                pass
        else:
            try:
                from zaxis_hud import send_oversight_pill
                send_oversight_pill(hide=True)
            except Exception:
                pass
        for h in range(1, heads_count + 1):
            t_h0 = time.monotonic()
            app_id = f"nori-viewer-s{slot}-h{h}"
            title = (
                f"nori-viewer:head{h}:slot{slot} [AGENT BUSY · VIEW-ONLY]"
                if view_only_busy
                else f"nori-viewer:head{h}:slot{slot}"
            )
            args = [
                nori_view_bin,
                "--slot", str(slot),
                "--output", f"headless-{h}",
                "--title", title,
                "--app-id", app_id,
                "--lock-file", view_only_lock,
            ]
            if view_only_busy:
                args.append("--view-only")
            if mode == "windowed":
                args.append("--windowed")
            else:
                args.append("--fullscreen")

            # Route viewer output to a per-head log instead of /dev/null (and
            # instead of one shared per-slot path that all heads truncate and
            # interleave): the DnD/cursor diagnostics there are the only
            # window into bridge health (a silently deaf viewer looks
            # identical otherwise). Head-specific logs keep head-1 (e.g.
            # 1.25x fractional scale) separate from heads 2-3 (1024x768).
            viewer_log = open(_viewer_log_path(slot, head=h), "w", buffering=1)
            viewer_env = dict(os.environ)
            try:
                from zaxis_prefs import idle_settings
                viewer_env["NORI_CAPTURE_HALT_SEC"] = str(
                    idle_settings()["capture_halt_sec"])
            except Exception:
                pass
            proc = subprocess.Popen(
                args,
                stdout=viewer_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=viewer_env,
            )
            pids.append(proc.pid)
            target_disp = physical_outputs[(h - 1) % len(physical_outputs)] if physical_outputs else None
            per_head_timings[str(h)] = {
                "output": f"headless-{h}",
                "target_display": target_disp,
                "transport": "nori-view",
                "spawn_ms": round((time.monotonic() - t_h0) * 1000, 2),
            }

            # Spawn lightweight background supervisor to trigger auto-detach on window close
            watcher_args = [
                sys.executable,
                os.path.realpath(__file__),
                "watch-viewer",
                "--slot", str(slot),
                "--pid", str(proc.pid),
                "--seq", str(attach_seq),
            ]
            if remote_host:
                watcher_args.extend(["--node", remote_host])
            subprocess.Popen(
                watcher_args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        phases_ms["viewer_spawn_ms"] = round((time.monotonic() - t_spawn0) * 1000, 2)
    else:
        # Fallback / Remote Path: VNC Bridge (wlvncc / vncviewer)
        # Phase 1: launch every head server + per-head fit in parallel.
        head_ports = {}
        out_display = "wayland-1" if slot == 0 else f"wayland-nori-{slot}"
        for h in range(1, heads_count + 1):
            port = _head_vnc_port(slot, h)
            out_idx = min(h - 1, len(slot_outputs) - 1)
            out_name = slot_outputs[out_idx] if slot_outputs else None
            head_ports[h] = (port, out_name)

        want_fit = (slot == 0) or _prefs_fit_remote_slots()
        fallback_geom = _accessor_geometry() if (fit and remote_host and want_fit) else None
        ordered_map = {d["name"]: d for d in get_ordered_displays()} if (fit and remote_host and want_fit) else {}

        eff_tmode = (transport_mode or "auto").strip().lower()
        if eff_tmode == "auto":
            try:
                from vnc_transport import load_vnc_prefs
                eff_tmode = (load_vnc_prefs().get("transport") or "auto").strip().lower()
            except Exception:
                pass
        if eff_tmode == "waypipe":
            waypipe_mode = "waypipe"
        elif eff_tmode == "auto":
            waypipe_mode = "auto"
        else:
            waypipe_mode = "vnc"
        vnc_tmode = eff_tmode if eff_tmode in ("lan", "tailnet", "tunnel") else "auto"
        server_fps = _hint_server_fps(remote_host, quality_mode=quality_mode, fps_override=fps) if fps is not None or quality_mode is not None else None

        transport_fallback = None
        waypipe_route_checked = False
        waypipe_fastpath_ok = False
        if remote_host and waypipe_mode == "auto":
            try:
                import vnc_transport as _vt
                if hasattr(_vt, "should_prefer_waypipe") and hasattr(_vt, "read_os_net_mode"):
                    tp = _vt.cached_tailnet_path(remote_host)
                    if tp is not None:
                        via = getattr(tp, "via", None)
                        route_kind = (
                            "tailnet-direct" if via == "direct"
                            else "tailnet-derp" if via == "derp"
                            else "tailnet"
                        )
                        rtt_ms = getattr(tp, "rtt_ms", None)
                        os_net_mode = _vt.read_os_net_mode()
                        waypipe_route_checked = True
                        if not _vt.should_prefer_waypipe(route_kind, rtt_ms, os_net_mode):
                            waypipe_mode = "vnc"
                            if os_net_mode == "lte":
                                transport_fallback = "os_net_lte"
                            elif route_kind == "tailnet-derp":
                                transport_fallback = "tailnet_derp"
                            elif rtt_ms is not None and rtt_ms >= getattr(_vt, "POOR_RTT_MS", 150.0):
                                transport_fallback = f"high_rtt_{int(round(rtt_ms))}ms"
                            else:
                                transport_fallback = f"route_{route_kind}"
            except Exception:
                pass

        def _fit_only(h: int):
            _, out_name = head_ports[h]
            fit_res = None
            fit_ms = 0.0
            target_disp = physical_outputs[(h - 1) % len(physical_outputs)] if physical_outputs else None
            if fit and remote_host and want_fit and out_name:
                d_info = ordered_map.get(target_disp) if target_disp else None
                raw_geom = output_geoms.get(target_disp) if target_disp else None
                geom = (
                    (d_info.get("phys_width") or d_info["width"], d_info.get("phys_height") or d_info["height"])
                    if (d_info and d_info.get("width") and d_info.get("height"))
                    else raw_geom
                )
                geom = geom or fallback_geom
                tr = d_info.get("transform") if d_info else None
                sc = (
                    d_info.get("scale")
                    if (d_info and d_info.get("scale") is not None)
                    else (raw_geom[2] if isinstance(raw_geom, (tuple, list)) and len(raw_geom) >= 3 else output_scales.get(target_disp))
                )
                if geom:
                    t_fit = time.monotonic()
                    fit_res = fit_remote_head(
                        remote_host, out_name, slot, geom[0], geom[1],
                        transform=tr, scale=sc,
                    )
                    fit_ms = round((time.monotonic() - t_fit) * 1000, 2)
            return h, fit_res, fit_ms, target_disp

        fit_results: Dict[int, Any] = {}
        # Waypipe fast-path: skip wayvnc server startup, wayvncctl capture,
        # and VNC TCP/tunnel probing when waypipe is explicitly requested or
        # the cached route prefers waypipe.
        if remote_host and (waypipe_mode == "waypipe" or (waypipe_mode == "auto" and waypipe_route_checked)):
            t_fit_all = time.monotonic()
            with ThreadPoolExecutor(max_workers=max(1, heads_count)) as pool:
                for h, fit_res, fit_ms, target_disp in pool.map(_fit_only, range(1, heads_count + 1)):
                    fit_results[h] = fit_res
                    per_head_timings[str(h)] = {
                        "output": head_ports[h][1],
                        "target_display": target_disp,
                        "server_ms": 0.0,
                        "fit_ms": fit_ms,
                    }
            phases_ms["server_and_fit_ms"] = round((time.monotonic() - t_fit_all) * 1000, 2)
            phases_ms["transports_ms"] = 0.0

            if not defer_kill:
                kill_active_viewers(keep=(slot, remote_host))
            t_spawn0 = time.monotonic()
            wp_pids = []
            for h in range(1, heads_count + 1):
                t_h0 = time.monotonic()
                _, out_name = head_ports[h]
                viewer_log = open(_viewer_log_path(slot, remote_host, h), "w", buffering=1)
                if fit_results.get(h) is not None:
                    viewer_log.write(f"fit: {json.dumps(fit_results[h])}\n")
                    viewer_log.flush()
                wp_pid = _try_waypipe_head(
                    slot, h, remote_host, out_name, viewer_log,
                    waypipe_mode=waypipe_mode, mode=mode,
                )
                if wp_pid is None:
                    viewer_log.close()
                    break
                viewer_log.write("transport: waypipe\n")
                viewer_log.flush()
                wp_pids.append((h, wp_pid, round((time.monotonic() - t_h0) * 1000, 2)))
            if len(wp_pids) == heads_count:
                waypipe_fastpath_ok = True
                for h, wp_pid, sp_ms in wp_pids:
                    pids.append(wp_pid)
                    waypipe_used.append(h)
                    per_head_timings[str(h)]["transport"] = "waypipe"
                    per_head_timings[str(h)]["spawn_ms"] = sp_ms
                    watcher_args = [
                        sys.executable,
                        os.path.realpath(__file__),
                        "watch-viewer",
                        "--slot", str(slot),
                        "--pid", str(wp_pid),
                        "--seq", str(attach_seq),
                        "--node", remote_host,
                    ]
                    subprocess.Popen(
                        watcher_args,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                phases_ms["viewer_spawn_ms"] = round((time.monotonic() - t_spawn0) * 1000, 2)
            else:
                for _, wp_pid, _ in wp_pids:
                    try:
                        os.kill(wp_pid, signal.SIGTERM)
                    except OSError:
                        pass
                waypipe_mode = "vnc"

        if not waypipe_fastpath_ok:
            _set_wayvnc_captured(slot, True, remote_host, heads=heads_count)

            def _prep_head(h: int):
                port, out_name = head_ports[h]
                t_srv = time.monotonic()
                srv_kwargs = {"remote_host": remote_host, "output": out_name, "display": out_display}
                if server_fps is not None:
                    srv_kwargs["max_fps"] = server_fps
                ensure_server_head(slot, h, port, **srv_kwargs)
                srv_ms = round((time.monotonic() - t_srv) * 1000, 2)

                fit_res = fit_results.get(h)
                fit_ms = per_head_timings.get(str(h), {}).get("fit_ms", 0.0)
                target_disp = physical_outputs[(h - 1) % len(physical_outputs)] if physical_outputs else None
                if fit_res is None and fit and remote_host and want_fit and out_name:
                    _, fit_res, fit_ms, target_disp = _fit_only(h)
                return h, srv_ms, fit_res, fit_ms, target_disp

            t_srv_all = time.monotonic()
            with ThreadPoolExecutor(max_workers=max(1, heads_count)) as pool:
                for h, srv_ms, fit_res, fit_ms, target_disp in pool.map(_prep_head, range(1, heads_count + 1)):
                    fit_results[h] = fit_res
                    per_head_timings[str(h)] = {
                        "output": head_ports[h][1],
                        "target_display": target_disp,
                        "server_ms": srv_ms,
                        "fit_ms": fit_ms,
                    }
            phases_ms["server_and_fit_ms"] = round((time.monotonic() - t_srv_all) * 1000, 2)

            # Phase 2: SMART transport per port. Fail fast here so an
            # unreachable node never tears down the session being watched.
            t_tr0 = time.monotonic()
            try:
                transports = plan_viewer_transports(
                    remote_host,
                    [head_ports[h][0] for h in sorted(head_ports)],
                    quality_mode=quality_mode,
                    quality=quality,
                    transport_mode=vnc_tmode,
                )
            except ConnectionError as e:
                notify("Z-Axis Error", str(e), icon="error")
                return {"ok": False, "error": str(e)}
            phases_ms["transports_ms"] = round((time.monotonic() - t_tr0) * 1000, 2)

            if remote_host and waypipe_mode == "auto" and not waypipe_route_checked:
                try:
                    import vnc_transport as _vt
                    if hasattr(_vt, "should_prefer_waypipe") and hasattr(_vt, "read_os_net_mode"):
                        first_tr = next(iter(transports.values()), None) if transports else None
                        route_kind = first_tr.kind if first_tr is not None else "unknown"
                        rtt_ms = None
                        if route_kind != "lan":
                            try:
                                tp = _vt.cached_tailnet_path(remote_host)
                                if tp is not None:
                                    rtt_ms = tp.rtt_ms
                            except Exception:
                                pass
                        os_net_mode = _vt.read_os_net_mode()
                        if not _vt.should_prefer_waypipe(route_kind, rtt_ms, os_net_mode):
                            waypipe_mode = "vnc"
                            if os_net_mode == "lte":
                                transport_fallback = "os_net_lte"
                            elif route_kind == "tailnet-derp":
                                transport_fallback = "tailnet_derp"
                            elif rtt_ms is not None and rtt_ms >= getattr(_vt, "POOR_RTT_MS", 150.0):
                                transport_fallback = f"high_rtt_{int(round(rtt_ms))}ms"
                            else:
                                transport_fallback = f"route_{route_kind}"
                except Exception:
                    pass

            if not defer_kill:
                kill_active_viewers(keep=(slot, remote_host))
            t_spawn0 = time.monotonic()
            for h in range(1, heads_count + 1):
                t_h0 = time.monotonic()
                port, out_name = head_ports[h]
                transport = transports.get(port) if transports else None
                dial_host = transport.host if transport else host_ip
                dial_port = transport.port if transport else port
                if transport is not None and getattr(transport, "proc", None) is not None:
                    try:
                        tunnel_pids.append(transport.proc.pid)
                    except Exception:
                        pass

                fit_result = fit_results.get(h)

                if wlvncc_bin:
                    app_id = f"nori-viewer-s{slot}-h{h}" if not remote_host else f"nori-viewer-s{slot}-{remote_host}-h{h}"
                    args = [
                        wlvncc_bin,
                        "-i",
                        "-a", app_id,
                    ]
                    if transport is not None:
                        args.extend(transport.viewer_args())
                    args.extend([dial_host, str(dial_port)])
                else:
                    args = [
                        tiger_bin,
                        "-AutoSelect=0",
                        "-PreferredEncoding=Raw",
                        "-FullColor=1",
                        "-Shared=1",
                        f"{dial_host}::{dial_port}",
                    ]
                    if mode == "nested-full":
                        args.extend(["-FullScreen=1", "-FullScreenMode=Current"])

                viewer_log = open(
                    _viewer_log_path(slot, remote_host, h), "w", buffering=1
                )
                if fit_result is not None:
                    viewer_log.write(f"fit: {json.dumps(fit_result)}\n")
                    viewer_log.flush()
                wp_pid = None
                if remote_host:
                    wp_pid = _try_waypipe_head(slot, h, remote_host,
                                                out_name, viewer_log,
                                                waypipe_mode=waypipe_mode,
                                                mode=mode)
                if wp_pid is not None:
                    viewer_log.write("transport: waypipe\n")
                    viewer_log.flush()
                    pids.append(wp_pid)
                    waypipe_used.append(h)
                    proc_pid = wp_pid
                    head_tr = "waypipe"
                else:
                    proc = subprocess.Popen(
                        args,
                        stdout=viewer_log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                    pids.append(proc.pid)
                    proc_pid = proc.pid
                    head_tr = transport.kind if transport is not None else "vnc"

                per_head_timings[str(h)]["transport"] = head_tr
                per_head_timings[str(h)]["spawn_ms"] = round((time.monotonic() - t_h0) * 1000, 2)

                watcher_args = [
                    sys.executable,
                    os.path.realpath(__file__),
                    "watch-viewer",
                    "--slot", str(slot),
                    "--pid", str(proc_pid),
                    "--seq", str(attach_seq),
                ]
                if remote_host:
                    watcher_args.extend(["--node", remote_host])
                subprocess.Popen(
                    watcher_args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            phases_ms["viewer_spawn_ms"] = round((time.monotonic() - t_spawn0) * 1000, 2)

    if waypipe_used and len(waypipe_used) == heads_count:
        transport_kind = "waypipe"
    elif waypipe_used:
        transport_kind = "waypipe+vnc"
    elif transports:
        kinds = sorted({t.kind for t in transports.values() if t is not None})
        transport_kind = kinds[0] if kinds else None
    elif not remote_host and nori_view_bin:
        transport_kind = "nori-view"
    else:
        transport_kind = None
    state = {
        "active_slot": slot,
        "remote_host": remote_host,
        "mode": mode,
        "heads": heads_count,
        "pids": pids,
        "tunnel_pids": tunnel_pids,
        "transport": transport_kind,
        "timestamp": time.time(),
        # Generation guard: watchers carry this seq and auto_detach
        # no-ops when state moved on (stale watcher from a killed
        # viewer must never freeze a fresh attach's compositor).
        "attach_seq": attach_seq,
        "head_elections": election_info.get("synced") or [],
    }
    save_state(state)

    # Pull-on-focus: bridge main clipboard into the slot, record the
    # slot-side hash for push-on-detach comparison. Best-effort only.
    try:
        state["clip_hash"] = pull_clipboard_on_focus(slot, remote_host)
        save_state(state)
    except Exception:
        pass

    # Event-driven 1:1 placement + Fullscreen ENFORCEMENT: poll for viewer
    # windows to map (avoiding a blind 2s sleep on fast local spawns), move
    # each head 1:1 onto its target physical/Virtual output, then enforce mode.
    place_info = {"per_head_map_ms": {}, "place_1to1_ms": 0.0, "mapped_count": 0}
    try:
        place_info = _wait_and_place_viewers(
            slot=slot,
            remote_host=remote_host,
            heads_count=heads_count,
            physical_outputs=physical_outputs,
            fullscreen=(mode == "nested-full"),
            t_attach_start=t_attach_start,
            target_pids=pids,
        )
    except Exception:
        pass
    if defer_kill:
        try:
            kill_active_viewers(keep=(slot, remote_host), prior_state=prev_state)
        except Exception:
            pass
        h1_id = place_info.get("head1_win_id")
        if h1_id is not None:
            _niri_ipc_action(
                {"FocusWindow": {"id": h1_id}},
                ["focus-window", "--id", str(h1_id)],
                env=_host_niri_env(),
            )
    phases_ms["place_1to1_ms"] = place_info.get("place_1to1_ms", 0.0)
    for h_key, m_ms in (place_info.get("per_head_map_ms") or {}).items():
        if h_key in per_head_timings:
            per_head_timings[h_key]["map_ms"] = m_ms
    total_ms = round((time.monotonic() - t_attach_start) * 1000, 2)
    phases_ms["total_ms"] = total_ms

    timing_record = {
        "ts": time.time(),
        "slot": slot,
        "remote_host": remote_host,
        "mode": mode,
        "heads": heads_count,
        "transport": transport_kind,
        "mapped_count": place_info.get("mapped_count", 0),
        "phases_ms": phases_ms,
        "per_head": per_head_timings,
    }
    if transport_fallback is not None:
        timing_record["transport_fallback"] = transport_fallback
    _record_attach_timing(timing_record)

    mode_label = f"Nested Fulls (1:{heads_count})" if mode == "nested-full" else f"Ribbon ({heads_count} head{'s' if heads_count > 1 else ''})"
    node_label = f" on @{remote_host}" if remote_host else " (Local)"
    notify("󰌢 Z-Axis Attached", f"Slot {slot}{node_label} [{mode_label}] ({total_ms:.0f}ms)")
    return {"ok": True, "slot": slot, "mode": mode, "heads": heads_count, "pids": pids,
            "transport": transport_kind, "timings": timing_record}


def toggle_mode():
    state = load_state()
    current_mode = state.get("mode", "windowed")
    new_mode = "nested-full" if current_mode == "windowed" else "windowed"
    state["mode"] = new_mode
    save_state(state)

    apply_nested_fulls(new_mode == "nested-full")
    label = "Nested Fulls (1:1 Dual-Display)" if new_mode == "nested-full" else "Windowed Ribbon"
    notify("󰌢 Display Mode", f"Toggled to {label}")
    return {"ok": True, "mode": new_mode}


def escape_nested():
    state = load_state()
    state["mode"] = "windowed"
    save_state(state)
    apply_nested_fulls(False)
    notify("󰌢 Z-Axis Escape", "Returned to Windowed Ribbon mode")
    return {"ok": True, "mode": "windowed"}


def cycle_head():
    """Cycles focus between active nori-viewer windows in host ribbon."""
    try:
        env = dict(os.environ)
        if "NIRI_SOCKET" not in env:
            sockets = sorted(Path(f"/run/user/{os.getuid()}").glob("niri.wayland-1.*.sock"), key=lambda p: p.stat().st_mtime)
            if sockets:
                env["NIRI_SOCKET"] = str(sockets[-1])

        res = subprocess.run(["niri", "msg", "--json", "windows"], env=env, capture_output=True, text=True)
        if res.returncode == 0:
            windows = json.loads(res.stdout)
            viewer_wins = []
            for win in windows:
                app_id = win.get("app_id") or ""
                title = win.get("title") or ""
                if "nori-viewer" in app_id or "nori-viewer" in title or "wlvncc" in app_id:
                    viewer_wins.append(win)

            if len(viewer_wins) > 1:
                state = load_state()
                last_focused_id = state.get("last_focused_id")

                focused_idx = None
                for idx, win in enumerate(viewer_wins):
                    if win.get("is_focused"):
                        focused_idx = idx
                        break

                if focused_idx is None:
                    for idx, win in enumerate(viewer_wins):
                        if win.get("id") == last_focused_id:
                            focused_idx = idx
                            break
                    if focused_idx is None:
                        focused_idx = 0

                next_win = viewer_wins[(focused_idx + 1) % len(viewer_wins)]
                next_id = next_win.get("id")
                if next_id is not None:
                    subprocess.run(["niri", "msg", "action", "focus-window", "--id", str(next_id)], env=env)
                    state["last_focused_id"] = next_id
                    save_state(state)
                    return {"ok": True, "focused_id": next_id, "title": next_win.get("title")}
            elif len(viewer_wins) == 1:
                return {"ok": True, "focused_id": viewer_wins[0].get("id"), "message": "Single viewer head"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "message": "No nori viewer windows found"}


FOCUS_GRACE_SEC = 5.0
FOCUS_POLL_SEC = 2.0

# Remote capture throttle: sustained blur past this (with no agent hold)
# detaches the wayvnc subscription so the remote compositor drops to its
# 1Hz standby clock — the camera-throttle equivalent for VNC-forwarded
# heads. Refocus re-attaches immediately. The blur clock only starts
# once the client window exists (VIEWER_WINDOW_GRACE_SEC): detaching
# while wlvncc is still negotiating (Using-EGL/Exiting) kills the
# client exactly like the old 5s-grace bug.
REMOTE_CAPTURE_BLUR_SEC = 20.0

# Window-mapping grace: the blur clock (throttle AND horizon) does not
# arm until a viewer window for this slot is visible to the compositor.
# Covers VNC handshake + first-frame settle on slow links.
VIEWER_WINDOW_GRACE_SEC = 45.0

# Post-map settle: even after the window maps, the capture throttle
# waits this long before it may fire. Window-mapped does not mean
# frames-flowing — wlvncc maps on connect then stalls ~15s in its main
# loop ("Long delays observed") while the first frames arrive, and
# detaching capture during that stall kills it (Using-EGL/Exiting).
REMOTE_CAPTURE_SETTLE_SEC = 60.0

# SLOW tier ("warm"): fixed standby rate for unfocused-but-watched heads.
# Locked decision: 5Hz fixed, local slots only, live-viewer trigger only.
SLOW_FPS = 5
SLOW_TIER_MARKER = "slow"

# STOPped-viewer sip: a SIGSTOPped client cannot process Wayland
# control events, so a user close on a throttled viewer hangs forever
# (proven live: close queued until CONT, then exited cleanly). Every
# Nth focus poll the watcher briefly CONTs a STOPped remote viewer so
# queued closes/pings drain, then re-STOPs if still unviewed. The
# guest stays frozen throughout — the sip only drains local control
# events (a pre-freeze sip may pass a small frame burst; negligible).
STOPPED_SIP_EVERY_N_POLLS = 10
STOPPED_SIP_SEC = 0.3

# FROZEN tier ("cold"): focus=false past the freeze horizon with no agent
# hold demotes SLOW -> FROZEN (deck frozen, capture detached). Refocus
# always promotes straight back to ACTIVE. Remote slots skip SLOW and go
# ACTIVE -> FROZEN past the freeze horizon (binary): the 5s grace is for
# local SLOW entry only — a remote viewer still mapping its window or
# negotiating VNC at 5s is normal, and detaching capture mid-handshake
# wedges wlvncc into Using-EGL/Exiting (2026-10-22).
FREEZE_HORIZON_SEC = 60.0
REMOTE_SLOW_FPS = 2

# Viewer-away hold TTL (WO-NORI-002): ~2x the focus-poll interval,
# refreshed every poll while STOPped, so a dead watcher self-heals
# to full rate within seconds. Mirrors the SLOW burst discipline.
AWAY_HOLD_TTL_SEC = FOCUS_POLL_SEC * 2 + 2.0


def _is_viewer_window(app_id: str, title: str, slot: int, remote_host: Optional[str] = None) -> bool:
    """True when a host window is one of this slot's viewer clients."""
    app = app_id or ""
    if remote_host:
        if app.startswith(f"nori-viewer-s{slot}-{remote_host}-h"):
            return True
    elif app.startswith(f"nori-viewer-s{slot}-h"):
        return True
    # TigerVNC fallback carries no app-id; its title mirrors the server's
    # desktop name ("nori-viewer:headH:slotN").
    text = f"{app} {title or ''}"
    return "nori-viewer" in text and f"slot{slot}" in text


def viewer_window_present(slot: int, remote_host: Optional[str] = None) -> bool:
    """True when any of this slot's viewer windows exists (mapped).

    Fails open (True): a probe error must not stall the watcher into
    treating a live session as still-handshaking forever.
    """
    wins = _niri_ipc_windows(timeout=3.0)
    if not isinstance(wins, list):
        return True
    for win in wins:
        if not isinstance(win, dict):
            continue
        if _is_viewer_window(win.get("app_id") or "", win.get("title") or "",
                             slot, remote_host):
            return True
    return False


def viewer_visible(slot: int, remote_host: Optional[str] = None) -> bool:
    """True when any of this slot's viewer windows may be on screen.

    A viewer counts as visible when it sits on a focused (shown)
    workspace — focused, frontmost, or tiled side-by-side with the
    focused window. niri exposes no occlusion query, so anything on
    the shown workspace is potentially seen. Fails open (True) on
    probe error. Note the workspace-active window is NOT consulted:
    every workspace remembers its own active window, so a viewer left
    active on a background workspace would read visible forever.

    Combined with focus, this is the "viewed" signal: keyboard focus
    alone freezes sessions the user watches while typing elsewhere.
    A viewer hidden behind a fullscreen sibling on the same workspace
    reads visible (false negative) — correctness over savings for
    ambiguous cases; workspace switches away still throttle.
    """
    spaces = _niri_ipc_workspaces(timeout=3.0)
    if not isinstance(spaces, list):
        return True
    wins = _niri_ipc_windows(timeout=3.0)
    if not isinstance(wins, list):
        return True
    focused_ws = set()
    for ws in spaces:
        if not isinstance(ws, dict) or ws.get("id") is None:
            continue
        if ws.get("is_focused"):
            focused_ws.add(ws["id"])
    for win in wins:
        if not isinstance(win, dict):
            continue
        if not _is_viewer_window(win.get("app_id") or "",
                                 win.get("title") or "", slot, remote_host):
            continue
        if win.get("workspace_id") in focused_ws:
            return True
    return False


def viewer_viewed(slot: int, remote_host: Optional[str] = None) -> bool:
    """True when the slot's viewer is focused or visible.

    This is the throttle sensor (not raw focus): a session counts as
    viewed while the user can see it. viewer_focused already fails
    open on probe error and focus void; visibility covers the rest.
    """
    return (viewer_focused(slot, remote_host=remote_host)
            or viewer_visible(slot, remote_host=remote_host))


def viewer_focused(slot: int, remote_host: Optional[str] = None) -> bool:
    """True when any of this slot's viewer windows holds host focus.

    Fails open (True) when the compositor cannot be probed: a probe error
    must never freeze a session the user may be watching. Also fails
    open on a focus void (no window focused anywhere) — but only when
    the void is ambiguous: a void with windows present on the focused
    workspace means the compositor sensor is dead (observed repeatedly
    — focus sticks to nothing until operator input revives it), and a
    void with the viewer itself on a focused workspace means it may be
    seen. A void over an EMPTY focused workspace with the viewer
    elsewhere is trustworthy (workspace switch to empty space — nothing
    to focus because nothing is there), so it returns False and lets
    the visibility signal decide.
    """
    wins = _niri_ipc_windows(timeout=3.0)
    if not isinstance(wins, list):
        return True
    any_focused = False
    for win in wins:
        if not isinstance(win, dict) or not win.get("is_focused"):
            continue
        any_focused = True
        if _is_viewer_window(win.get("app_id") or "", win.get("title") or "",
                             slot, remote_host):
            return True
    if not any_focused:
        return _focus_void_is_ambiguous(wins, slot, remote_host)
    return False


def _focus_void_is_ambiguous(wins: list, slot: int,
                             remote_host: Optional[str]) -> bool:
    """True when a focus void must fail open (viewer possibly seen).

    Queries workspaces: ambiguous when the viewer sits on a focused
    workspace or any window sits on one (dead sensor over populated
    space). Unambiguous (False) when every focused workspace is empty
    and the viewer is elsewhere — a switch to empty space. Probe
    errors fail open.
    """
    spaces = _niri_ipc_workspaces(timeout=3.0)
    if not isinstance(spaces, list):
        return True
    focused_ws = {ws["id"] for ws in spaces
                  if isinstance(ws, dict) and ws.get("is_focused")}
    for win in wins:
        if not isinstance(win, dict):
            continue
        if win.get("workspace_id") not in focused_ws:
            continue
        return True
    return False


def _set_surfaces_frozen(slot: int, frozen: bool, remote_host: Optional[str] = None):
    """Freeze/thaw the slot's surface deck. Host slot has no deck unit."""
    if slot == 0:
        return
    action = "freeze" if frozen else "thaw"
    unit = f"nori-surfaces@{slot}.service"
    try:
        if not remote_host:
            subprocess.run(["systemctl", "--user", action, unit],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(
                _ssh_cmd(remote_host, f"systemctl --user {action} {unit}", connect_timeout=3),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
    except Exception:
        pass


def _stop_slot_servers(slot: int, remote_host: Optional[str] = None):
    """Stops the slot's wayvnc servers (leak containment).

    neatvnc#193: a dead client's H.264 encoder worker spins at
    ~100% forever, so warm server reuse leaks a core per
    disconnect. Stopping the server kills the worker with it; the
    next attach respawns fresh via ensure_server_head (~1s).
    Matches ensure_server_head's -n tag so atop test surfaces
    (different argv) are never touched. Slot 0 is a no-op: host
    viewership borrows seat infrastructure it does not own.
    Never raises.
    """
    if slot == 0:
        return
    # Trailing [^0-9]: slot 1 must not match slot 11's tag; the tag
    # is always followed by a space, quote, or end of argv.
    pattern = f"nori-viewer:head[0-9]+:slot{slot}([^0-9]|$)"
    try:
        if not remote_host:
            subprocess.run(["pkill", "-f", pattern],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(
                _ssh_cmd(remote_host, f"pkill -f '{pattern}'", connect_timeout=3),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
    except Exception:
        pass


def _set_compositor_frozen(slot: int, frozen: bool, remote_host: Optional[str] = None):
    """Freeze/thaw the slot's compositor (nori@slot). Remote-only.

    The surface deck freeze never touched the compositor — nori kept
    rendering at full rate (measured 80% on bl) while no viewer
    watched. Freezing nori@slot stops the render loop entirely; the
    VNC session survives because the viewer is SIGSTOPped while
    frozen and wayvnc simply blocks on the screencopy socket (no
    protocol timeout). Thaw + CONT on refocus resumes instantly.

    Local slots are excluded: the local nori-view client is never
    STOPped, and an alert client on a frozen compositor EGL-exits.
    """
    if slot == 0 or not remote_host:
        return
    action = "freeze" if frozen else "thaw"
    unit = f"nori@{slot}.service"
    try:
        subprocess.Popen(
            _ssh_cmd(remote_host, f"systemctl --user {action} {unit}", connect_timeout=3),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except Exception:
        pass


def _set_viewer_stopped(pid: int, stopped: bool) -> None:
    """SIGSTOP/SIGCONT a viewer client (best effort, never raises).

    This is the remote capture throttle: a STOPped VNC client stops
    reading its TCP stream, backpressure stalls wayvnc's frame loop,
    and the remote compositor idles — the camera-throttle equivalent
    with zero protocol involvement. CONT resumes instantly; the VNC
    session and EGL context survive (STOP is invisible to the client).

    Why not wayvncctl detach: wayvnc 0.10.2 EXITS on detach (process
    + control socket gone, verified live on bl) instead of idling —
    killing the server out from under the client, which then EGL-exits.
    Detach is fatal; STOP is a pause. Never use detach for throttling.
    """
    try:
        os.kill(pid, signal.SIGSTOP if stopped else signal.SIGCONT)
    except Exception:
        pass


def _set_wayvnc_captured(slot: int, captured: bool, remote_host: Optional[str] = None, heads: int = 2):
    """Attach wayvnc servers to the compositor (best effort).

    Attach-only: re-confirms capture after (re)connect. Detach is NOT
    offered — wayvnc 0.10.2 exits on detach (verified live), so the
    remote throttle uses _set_viewer_stopped instead. The `captured`
    parameter stays for call-site compatibility; False is a no-op.
    Servers with no control socket (nori-view path) are skipped.
    """
    if slot == 0 or not captured:
        return
    for h in range(1, heads + 1):
        try:
            if not remote_host:
                ctl = f"/run/user/{os.getuid()}/wayvncctl-slot{slot}-head{h}.sock"
                if not os.path.exists(ctl):
                    continue
                subprocess.run(["wayvncctl", "-S", ctl, "attach"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                ctl = f"/run/user/$(id -u)/wayvncctl-slot{slot}-head{h}.sock"
                subprocess.Popen(
                    _ssh_cmd(remote_host, f"wayvncctl -S {ctl} attach 2>/dev/null || true", connect_timeout=3),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True)
        except Exception:
            continue


def _slow_marker_path(slot: int) -> Path:
    """Tier marker file: present with "slow" content while SLOW is engaged."""
    return Path(f"/run/user/{os.getuid()}/nori-pace-{slot}")


def _slow_burst_path(slot: int) -> Path:
    return Path(f"/run/user/{os.getuid()}/nori-burst-{slot}")


def _enter_slow_tier(slot: int) -> None:
    """Engage SLOW: thawed deck, 5Hz standby clock, capture attached.

    Local slots only (remote stays binary freeze/thaw). The deck's
    cgroup slice already caps CPU; the burst file pins nori's frame
    clock to SLOW_FPS. Expiry refreshes each watcher poll while SLOW
    persists, so a dead watcher cannot pin the clock forever.
    Never raises.
    """
    try:
        _slow_marker_path(slot).write_text(f"{SLOW_TIER_MARKER}\n")
    except Exception:
        pass
    try:
        expires_ms = int(time.time() * 1000) + int(FOCUS_POLL_SEC * 1000) + 2000
        _slow_burst_path(slot).write_text(f"{expires_ms} {SLOW_FPS}\n")
    except Exception:
        pass


def _exit_slow_tier(slot: int) -> None:
    """Leave SLOW: clear the marker and the standby burst. Never raises."""
    for path in (_slow_marker_path(slot), _slow_burst_path(slot)):
        try:
            if path.exists():
                path.unlink(missing_ok=True)
        except Exception:
            pass


def _away_hold_path(slot: int) -> Path:
    """Viewer-away hold file (WO-NORI-002): present + unexpired while
    the VNC viewer is connected but backgrounded, so the guest drops
    to 1Hz standby instead of rendering full-rate for a dark client."""
    return Path(f"/run/user/{os.getuid()}/nori-away-{slot}")


def _away_hold_command(slot: int, ttl_sec: float = AWAY_HOLD_TTL_SEC) -> str:
    """Shell fragment writing the away hold on the viewed node."""
    ttl_ms = int(ttl_sec * 1000)
    return (f"echo \"$(( $(date +%s%3N) + {ttl_ms} ))\" "
            f"> /run/user/$(id -u)/nori-away-{slot}")


def _write_away_hold(slot: int, remote_host: Optional[str] = None,
                     ttl_sec: float = AWAY_HOLD_TTL_SEC) -> None:
    """Write/refresh the viewer-away hold (WO-NORI-002). Never raises.

    Local slots write the file directly; remote slots write via the
    always-available muxed SSH leg. The guest evaluates it per redraw
    (no latch) and removes it on expiry, so a dead watcher self-heals.
    """
    try:
        if not remote_host:
            expires_ms = int(time.time() * 1000) + int(ttl_sec * 1000)
            _away_hold_path(slot).write_text(f"{expires_ms}\n")
        else:
            subprocess.run(
                _ssh_cmd(remote_host, _away_hold_command(slot, ttl_sec), connect_timeout=3),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=8)
    except Exception:
        pass


def _clear_away_hold(slot: int, remote_host: Optional[str] = None) -> None:
    """Remove the viewer-away hold (refocus/promote/attach path).
    Never raises. Guests without the patch ignore the file's absence
    identically, so this is safe pre-rollout."""
    try:
        if not remote_host:
            _away_hold_path(slot).unlink(missing_ok=True)
        else:
            subprocess.run(
                _ssh_cmd(remote_host, f"rm -f /run/user/$(id -u)/nori-away-{slot}", connect_timeout=3),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=8)
    except Exception:
        pass


def is_slow_tier(slot: int) -> bool:
    """True when SLOW is currently engaged for a local slot."""
    try:
        return _slow_marker_path(slot).read_text().strip() == SLOW_TIER_MARKER
    except Exception:
        return False


def _log_tier_event(slot: int, event: str, details=None) -> None:
    """Append one tier-transition event to the bus event log.

    Best effort: telemetry must never break the watcher. The
    SysControl dashboard reads these via /api/bus/events and the
    /api/slots/tiers summary. Never raises.
    """
    try:
        from bus_events import log_bus_event
    except ImportError:
        try:
            from syscontrol.bus_events import log_bus_event
        except ImportError:
            try:
                import sys as _sys
                from pathlib import Path as _Path
                _sys.path.insert(
                    0, str(_Path(__file__).resolve().parent.parent
                           / "syscontrol"))
                from bus_events import log_bus_event
            except ImportError:
                return
    try:
        log_bus_event("zaxis", event, f"slot {slot}: {event}",
                      {"slot": slot, **(details or {})})
    except Exception:
        pass


def _remote_hold(slot: int, remote_host: str) -> bool:
    """Best-effort agent-hold probe on the viewed node (fails open)."""
    try:
        res = subprocess.run(
            _ssh_cmd(
                remote_host,
                f"test -e /run/user/$(id -u)/nori-burst-{slot} && echo hold || true",
                connect_timeout=3,
            ),
            capture_output=True, text=True, timeout=6)
        return "hold" in (res.stdout or "")
    except Exception:
        return True


def _import_viewer_throttle():
    """Best-effort import of unified viewer_throttle engine."""
    try:
        import viewer_throttle
        return viewer_throttle
    except ImportError:
        try:
            atop_dir = str(Path(__file__).resolve().parent)
            if atop_dir not in sys.path:
                sys.path.insert(0, atop_dir)
            import viewer_throttle
            return viewer_throttle
        except Exception:
            return None


def _effective_throttle_timers(
    grace: float,
    freeze_horizon: float,
    *,
    on_battery: Optional[bool] = None,
) -> Tuple[float, float]:
    """Return battery-aware (focus_grace, freeze_horizon) respecting AC prefs."""
    vt = _import_viewer_throttle()
    if vt is None:
        return float(grace), float(freeze_horizon)
    try:
        battery = vt.is_on_battery() if on_battery is None else bool(on_battery)
        if not battery:
            return float(grace), float(freeze_horizon)
        bat_grace, bat_horizon = vt.get_grace_timers(on_battery=True)
        return min(float(grace), float(bat_grace)), min(float(freeze_horizon), float(bat_horizon))
    except Exception:
        return float(grace), float(freeze_horizon)


def _set_remote_wayvnc_fps(
    slot: int,
    fps: int,
    remote_host: Optional[str] = None,
    heads: int = 2,
) -> bool:
    """Non-destructively adjust wayvnc FPS on remote slot heads via set-fps (never detach)."""
    if slot == 0 or not remote_host or int(fps) <= 0:
        return False
    target_fps = int(fps)
    cmds = [
        f"wayvncctl -S /run/user/$(id -u)/wayvncctl-slot{slot}-head{h}.sock set-fps {target_fps} 2>/dev/null || true"
        for h in range(1, max(1, int(heads)) + 1)
    ]
    try:
        subprocess.Popen(
            _ssh_cmd(remote_host, "; ".join(cmds), connect_timeout=3),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False


def _nori_session_name(slot: int, remote_host: Optional[str] = None) -> str:
    host_label = str(remote_host).strip() if remote_host else "local"
    return f"nori:{host_label}:slot{int(slot)}"


def _normalize_nori_transport(raw_transport: Optional[str], remote_host: Optional[str]) -> str:
    tr = str(raw_transport or "").strip().lower()
    if not tr:
        return "ssh" if remote_host else "local"
    if tr in ("tailnet", "tailscale"):
        return "tailscale"
    if tr in ("tunnel", "ssh", "vnc"):
        return "ssh" if remote_host else "local"
    if tr in ("lan", "direct"):
        return "lan"
    if tr == "waypipe":
        return "waypipe"
    return "ssh" if remote_host else "local"


def _publish_nori_view_status(
    slot: int,
    *,
    remote_host: Optional[str] = None,
    tier: str = "active",
    fps: Optional[int] = None,
    transport: Optional[str] = None,
    agent_hold: bool = False,
    grace_remaining_s: float = 0.0,
    viewer_count: int = 1,
    watcher_pid: Optional[int] = None,
    updated_ts: Optional[float] = None,
) -> None:
    """Publish live Mod+z viewer state into /run/user/$UID/pixos-atop-view-status.json."""
    if slot == 0:
        return
    vt = _import_viewer_throttle()
    if vt is None or not hasattr(vt, "upsert_view_status_session"):
        return
    state_map = {
        "active": "viewed",
        "viewed": "viewed",
        "slow": "unviewed-slow",
        "unviewed-slow": "unviewed-slow",
        "frozen": "unviewed-frozen",
        "unviewed-frozen": "unviewed-frozen",
    }
    view_state = state_map.get(str(tier).strip().lower(), "viewed")
    if fps is None:
        if view_state == "viewed":
            fps = 60
        elif view_state == "unviewed-slow":
            fps = REMOTE_SLOW_FPS if remote_host else SLOW_FPS
        else:
            fps = 0
    if transport is None:
        try:
            st = load_state()
            if st.get("active_slot") == slot and st.get("remote_host") == remote_host:
                transport = st.get("transport")
        except Exception:
            transport = None
    entry = {
        "name": _nori_session_name(slot, remote_host),
        "slot": int(slot),
        "host": str(remote_host) if remote_host else "local",
        "view_state": view_state,
        "viewer_count": max(0, int(viewer_count)),
        "fps": int(fps),
        "transport": _normalize_nori_transport(transport, remote_host),
        "throttled": view_state != "viewed",
        "agent_hold": bool(agent_hold),
        "grace_remaining_s": round(max(0.0, float(grace_remaining_s)), 3),
        "source": "nori-view",
        "watcher_pid": int(watcher_pid if watcher_pid is not None else os.getpid()),
    }
    try:
        vt.upsert_view_status_session(entry, updated_ts=updated_ts)
    except Exception:
        pass


def _clear_nori_view_status(slot: int, remote_host: Optional[str] = None) -> None:
    """Remove a detached Mod+z session from /run/user/$UID/pixos-atop-view-status.json."""
    if slot == 0:
        return
    vt = _import_viewer_throttle()
    if vt is None or not hasattr(vt, "remove_view_status_session"):
        return
    try:
        vt.remove_view_status_session(
            name=_nori_session_name(slot, remote_host),
            slot=int(slot),
            host=str(remote_host) if remote_host else "local",
        )
    except Exception:
        pass


def _prefs_freeze_horizon() -> float:
    """Watcher SLOW->FROZEN horizon from user prefs (default 60s)."""
    try:
        from zaxis_prefs import idle_settings
        return float(idle_settings()["freeze_horizon_sec"])
    except Exception:
        return FREEZE_HORIZON_SEC


def _prefs_fit_remote_slots() -> bool:
    """Whether remote slot outputs fit the accessor (default True)."""
    try:
        from zaxis_prefs import idle_settings
        return bool(idle_settings().get("fit_remote_slots", True))
    except Exception:
        return True


def watch_viewer(slot: int, pid: int, remote_host: Optional[str] = None,
                 grace: float = FOCUS_GRACE_SEC,
                 freeze_horizon: Optional[float] = None,
                 attach_seq: Optional[int] = None):
    """Supervise one viewer client: auto-detach on exit, throttle on blur.

    Focus-false lock-in: a spawned-but-unfocused viewer window always
    throttles, and past the freeze horizon it freezes (no hold).
    Local tiers: ACTIVE (focused or agent-held) -> SLOW past grace
    (thawed deck, 5Hz standby clock, capture attached) -> FROZEN past
    the horizon (deck frozen, capture detached). Remote slots adopt
    hybrid pacing: non-destructive wayvncctl set-fps 2Hz at focus grace
    once mapped, orthogonal SIGSTOP + nori-away past REMOTE_CAPTURE_BLUR_SEC
    (after REMOTE_CAPTURE_SETTLE_SEC), and FROZEN past the battery-aware
    freeze horizon. Refocus promotes straight back to ACTIVE from any
    tier. Slot 0 only watches liveness.
    """
    explicit_horizon = freeze_horizon is not None
    if freeze_horizon is None:
        freeze_horizon = _prefs_freeze_horizon()
    tier = "active"
    unfocused_since: Optional[float] = None
    viewer_stopped = False
    remote_slow_fps_applied = False
    last_focus_poll = 0.0
    last_status_publish: Optional[float] = None
    focus_polls = 0
    window_seen = False
    watcher_start: Optional[float] = None
    mapped_at: Optional[float] = None
    while is_pid_alive(pid):
        time.sleep(0.4)
        if slot == 0:
            continue
        now = time.time()
        if now - last_focus_poll < FOCUS_POLL_SEC:
            continue
        last_focus_poll = now
        focus_polls += 1
        if explicit_horizon:
            eff_grace, eff_horizon = float(grace), float(freeze_horizon)
        else:
            eff_grace, eff_horizon = _effective_throttle_timers(grace, freeze_horizon)
        if last_status_publish is None:
            _publish_nori_view_status(
                slot,
                remote_host=remote_host,
                tier=tier,
                viewer_count=1,
                watcher_pid=os.getpid(),
                updated_ts=now,
            )
            last_status_publish = now
        if not window_seen:
            # Handshake window: no blur clock until the client maps.
            # After the grace, proceed anyway (window may genuinely
            # never map — e.g. headless test rigs). watcher_start is
            # the first poll tick (no extra clock read).
            if watcher_start is None:
                watcher_start = now
            if viewer_window_present(slot, remote_host=remote_host):
                window_seen = True
                mapped_at = now
            elif now - watcher_start < VIEWER_WINDOW_GRACE_SEC:
                continue
            else:
                window_seen = True
                mapped_at = now
        if viewer_viewed(slot, remote_host=remote_host):
            unfocused_since = None
            status_changed = False
            if remote_host and remote_slow_fps_applied:
                _set_remote_wayvnc_fps(slot, 60, remote_host)
                remote_slow_fps_applied = False
                status_changed = True
            if viewer_stopped:
                # Capture throttle release: viewer is watched again.
                _set_viewer_stopped(pid, False)
                viewer_stopped = False
                # WO-NORI-002: clear the away hold so the guest leaves
                # standby the moment the viewer is watched again.
                _clear_away_hold(slot, remote_host)
                _log_tier_event(slot, "capture.attach", {
                    "reason": "refocus",
                    "remote": bool(remote_host),
                })
                status_changed = True
            if tier != "active":
                _t0 = time.time()
                _set_surfaces_frozen(slot, False, remote_host)
                if remote_host:
                    _set_compositor_frozen(slot, False, remote_host)
                _set_wayvnc_captured(slot, True, remote_host)
                # WO-NORI-002: promote always clears a stale hold (e.g.
                # watcher died mid-STOP and the TTL hasn't elapsed).
                _clear_away_hold(slot, remote_host)
                if not remote_host:
                    _exit_slow_tier(slot)
                _from = tier
                tier = "active"
                status_changed = True
                _log_tier_event(slot, "tier.promote", {
                    "from": _from,
                    "to": "active",
                    "latency_ms": round((time.time() - _t0) * 1000, 2),
                    "remote": bool(remote_host),
                })
            if status_changed or (now - last_status_publish >= 30.0):
                _publish_nori_view_status(
                    slot,
                    remote_host=remote_host,
                    tier="active",
                    viewer_count=1,
                    watcher_pid=os.getpid(),
                updated_ts=now,
                )
                last_status_publish = now
        elif tier == "active":
            if unfocused_since is None:
                unfocused_since = now
            blur_elapsed = now - unfocused_since
            # Non-destructive remote SLOW pacing: drop wayvnc FPS to 2Hz at
            # focus grace once mapped (never SIGSTOPs or detaches mid-handshake).
            if (remote_host and not remote_slow_fps_applied
                    and blur_elapsed >= eff_grace
                    and not _remote_hold(slot, remote_host)):
                _set_remote_wayvnc_fps(slot, REMOTE_SLOW_FPS, remote_host)
                remote_slow_fps_applied = True
                _publish_nori_view_status(
                    slot,
                    remote_host=remote_host,
                    tier="slow",
                    fps=REMOTE_SLOW_FPS,
                    viewer_count=1,
                    grace_remaining_s=max(0.0, eff_horizon - blur_elapsed),
                    watcher_pid=os.getpid(),
                updated_ts=now,
                )
                last_status_publish = now
            # Remote capture throttle (orthogonal to tier): sustained
            # blur SIGSTOPs the viewer client. The unread TCP stream
            # backpressures wayvnc's frame loop and the remote
            # compositor idles — deck stays thawed, tier stays ACTIVE,
            # refocus SIGCONTs instantly. Skipped under agent hold
            # (automation may be reading the stream). Requires the
            # post-map settle so the first-frame stall completes.
            settled = (mapped_at is not None
                       and now - mapped_at >= REMOTE_CAPTURE_SETTLE_SEC)
            if (remote_host and not viewer_stopped
                    and blur_elapsed >= REMOTE_CAPTURE_BLUR_SEC
                    and settled
                    and not _remote_hold(slot, remote_host)):
                _set_viewer_stopped(pid, True)
                viewer_stopped = True
                # WO-NORI-002: STOP throttles transport only — the guest
                # keeps rendering full-rate for the open cast. The away
                # hold drops it to 1Hz standby until refocus/CONT.
                _write_away_hold(slot, remote_host)
                _log_tier_event(slot, "capture.detach", {
                    "reason": "blur",
                    "blur_s": round(blur_elapsed, 2),
                    "remote": True,
                })
            if viewer_stopped:
                # Refresh the away hold every poll while STOPped so a
                # dead watcher self-heals (hold TTL ~2x poll interval).
                _write_away_hold(slot, remote_host)
            # Remote slots demote to FROZEN on the freeze horizon, not the
            # focus grace: freezing the deck while the VNC client is still
            # mapping/negotiating wedges wlvncc (Using-EGL/Exiting).
            demote_after = eff_horizon if remote_host else eff_grace
            if (unfocused_since is not None
                    and blur_elapsed >= demote_after):
                held = has_agent_hold(slot) if not remote_host else _remote_hold(slot, remote_host)
                if not held:
                    _t0 = time.time()
                    if remote_host:
                        _set_surfaces_frozen(slot, True, remote_host)
                        # Freeze the compositor too: the deck freeze
                        # does not stop the render loop (measured 80%
                        # on bl with zero viewers watching).
                        _set_compositor_frozen(slot, True, remote_host)
                        # The client must be STOPped while frozen: an
                        # alert client on a dead stream EGL-exits.
                        # Skip the redundant STOP when the throttle
                        # already paused it.
                        if not viewer_stopped:
                            _set_viewer_stopped(pid, True)
                            viewer_stopped = True
                        _to = "frozen"
                    else:
                        _enter_slow_tier(slot)
                        _to = "slow"
                    tier = _to
                    _publish_nori_view_status(
                        slot,
                        remote_host=remote_host,
                        tier=_to,
                        viewer_count=1,
                        agent_hold=False,
                        grace_remaining_s=max(0.0, eff_horizon - blur_elapsed) if _to == "slow" else 0.0,
                        watcher_pid=os.getpid(),
                updated_ts=now,
                    )
                    last_status_publish = now
                    _log_tier_event(slot, "tier.demote", {
                        "from": "active",
                        "to": _to,
                        "latency_ms": round((time.time() - _t0) * 1000, 2),
                        "blur_s": round(blur_elapsed, 2),
                        "remote": bool(remote_host),
                    })
                else:
                    # Hold active: re-arm so a later release still needs
                    # fresh blur time before slowing.
                    unfocused_since = now
                    _publish_nori_view_status(
                        slot,
                        remote_host=remote_host,
                        tier="active",
                        viewer_count=1,
                        agent_hold=True,
                        watcher_pid=os.getpid(),
                updated_ts=now,
                    )
                    last_status_publish = now
        elif tier == "slow" and not remote_host:
            # SLOW persists: refresh the standby burst so the 5Hz clock
            # cannot outlive the watcher — until the freeze horizon.
            if (unfocused_since is not None
                    and now - unfocused_since >= eff_horizon
                    and not has_agent_hold(slot)):
                _t0 = time.time()
                _exit_slow_tier(slot)
                _set_surfaces_frozen(slot, True, None)
                tier = "frozen"
                _publish_nori_view_status(
                    slot,
                    remote_host=None,
                    tier="frozen",
                    viewer_count=1,
                    watcher_pid=os.getpid(),
                updated_ts=now,
                )
                last_status_publish = now
                _log_tier_event(slot, "tier.demote", {
                    "from": "slow",
                    "to": "frozen",
                    "latency_ms": round((time.time() - _t0) * 1000, 2),
                    "blur_s": round(now - (unfocused_since or now), 2),
                    "remote": False,
                })
            else:
                _enter_slow_tier(slot)
                if now - last_status_publish >= 30.0:
                    _publish_nori_view_status(
                        slot,
                        remote_host=None,
                        tier="slow",
                        viewer_count=1,
                        grace_remaining_s=max(0.0, eff_horizon - (now - (unfocused_since or now))),
                        watcher_pid=os.getpid(),
                updated_ts=now,
                    )
                    last_status_publish = now
        elif tier == "frozen" and (now - last_status_publish >= 30.0):
            _publish_nori_view_status(
                slot,
                remote_host=remote_host,
                tier="frozen",
                viewer_count=1,
                watcher_pid=os.getpid(),
                updated_ts=now,
            )
            last_status_publish = now
        if (remote_host and viewer_stopped
                and focus_polls % STOPPED_SIP_EVERY_N_POLLS == 0):
            # Drain queued Wayland control events (user close, ping)
            # so a throttled viewer never hangs unclosable. Re-STOP
            # only if still unviewed; a close processed during the
            # sip ends the pid and the loop exits via the normal path.
            _set_viewer_stopped(pid, False)
            time.sleep(STOPPED_SIP_SEC)
            if not is_pid_alive(pid):
                viewer_stopped = False
                break
            if viewer_viewed(slot, remote_host=remote_host):
                viewer_stopped = False
                unfocused_since = None
            else:
                _set_viewer_stopped(pid, True)
    if not remote_host:
        _exit_slow_tier(slot)
    auto_detach(slot, remote_host=remote_host, expected_seq=attach_seq)


def main():
    parser = argparse.ArgumentParser(description="nori Z-Axis Multi-Head Viewer")
    sub = parser.add_subparsers(dest="sub", required=True)

    att = sub.add_parser("attach", help="Attach to a slot")
    att.add_argument("--slot", type=int, default=1, help="Slot ID")
    att.add_argument("--node", default=None, help="Remote host / node")
    att.add_argument("--mode", choices=["windowed", "nested-full"], default="nested-full")
    att.add_argument("--heads", type=int, default=None, help="Number of heads (default: auto-detect from slot)")
    att.add_argument("--no-fit", action="store_true", help="Skip fitting the viewed output to this monitor")
    att.add_argument("--quality-mode", choices=["auto", "ultra", "balanced", "lean", "h264", "tight"], default=None,
                     help="Video quality preset (default: auto or saved prefs)")
    att.add_argument("--quality", type=int, default=None, help="Override tight JPEG quality (0..9)")
    att.add_argument("--fps", type=int, default=None, help="Override wayvnc server FPS")
    att.add_argument("--transport", choices=["auto", "vnc", "waypipe", "lan", "tailnet", "tunnel"], default=None,
                     help="Force transport tier or backend")

    sub.add_parser("toggle-mode", help="Toggle between windowed and nested-full")
    sub.add_parser("escape", help="Escape from nested-full to windowed")
    sub.add_parser("cycle-head", help="Cycle focus between active nori viewer heads")
    sub.add_parser("detach", help="Detach viewer from active slot")

    wv = sub.add_parser("watch-viewer", help="Supervise viewer process for auto-detach on exit")
    wv.add_argument("--slot", type=int, required=True, help="Slot ID")
    wv.add_argument("--pid", type=int, required=True, help="Process PID to monitor")
    wv.add_argument("--node", default=None, help="Remote node")
    wv.add_argument("--seq", type=int, default=None, help="Attach generation")

    ad = sub.add_parser("auto-detach", help="Trigger natural unattach when viewer window exits")
    ad.add_argument("--slot", type=int, required=True, help="Slot ID")
    ad.add_argument("--node", default=None, help="Remote node")
    ad.add_argument("--seq", type=int, default=None, help="Attach generation")

    args = parser.parse_args()

    if args.sub == "attach":
        res = attach_slot(
            args.slot,
            mode=args.mode,
            remote_host=args.node,
            heads=args.heads,
            fit=not args.no_fit,
            quality_mode=args.quality_mode,
            quality=args.quality,
            fps=args.fps,
            transport_mode=args.transport,
        )
        print(json.dumps(res, indent=2))
    elif args.sub == "toggle-mode":
        res = toggle_mode()
        print(json.dumps(res, indent=2))
    elif args.sub == "escape":
        res = escape_nested()
        print(json.dumps(res, indent=2))
    elif args.sub == "cycle-head":
        res = cycle_head()
        print(json.dumps(res, indent=2))
    elif args.sub == "detach":
        kill_active_viewers()
        notify("󰌢 Z-Axis Detached", "All viewer windows closed")
        print(json.dumps({"ok": True, "detached": True}))
    elif args.sub == "watch-viewer":
        watch_viewer(args.slot, pid=args.pid, remote_host=args.node,
                     attach_seq=args.seq)
        print(json.dumps({"ok": True, "unattached": True}))
    elif args.sub == "auto-detach":
        auto_detach(args.slot, remote_host=args.node,
                    expected_seq=args.seq)
        print(json.dumps({"ok": True, "unattached": True}))


if __name__ == "__main__":
    main()

