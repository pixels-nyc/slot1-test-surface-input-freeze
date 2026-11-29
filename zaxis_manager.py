#!/usr/bin/env python3
"""
zaxis_manager.py — PiX OS Z-Axis Multi-Socket & Headless nori Orchestrator

Provides unified management of the Z-Axis across all nodes in the fleet:
- Slot 0: Physical Host Compositor
- Slot 1..N: Persistent Headless nori instances (wayland-nori-1, wayland-nori-2, ...)
- Multi-socket client spawning across local and remote nodes
- Dynamic multi-head viewing, attach/detach, and snapshot capture
"""

import sys
import os
import json
import time
import shutil
import socket
import struct
import argparse
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
STATE_DIR = Path(os.path.expanduser("~/.local/state/atop/zaxis"))
STATE_FILE = STATE_DIR / "active_view.json"
THUMBS_DIR = Path(os.path.expanduser("~/.cache/nori-thumbs"))
THUMBS_DIR.mkdir(parents=True, exist_ok=True)
FLEET_CONFIG = Path(os.path.expanduser("~/.config/pixos/fleet"))

DEFAULT_FLEET_NODES: List[str] = []

_REMOTE_MOD = None
_REMOTE_MOD_LOADED = False


def _get_remote_mod():
    """Lazy-load centralized /pixos/cli/src/remote/remote.py without polluting sys.path."""
    global _REMOTE_MOD, _REMOTE_MOD_LOADED
    if _REMOTE_MOD_LOADED:
        return _REMOTE_MOD
    _REMOTE_MOD_LOADED = True
    try:
        import importlib.util
        remote_py = REPO_ROOT / "cli" / "src" / "remote" / "remote.py"
        if remote_py.is_file():
            spec = importlib.util.spec_from_file_location("pixos_remote_mod", str(remote_py))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                _REMOTE_MOD = mod
    except Exception:
        _REMOTE_MOD = None
    return _REMOTE_MOD


def _is_self_node(node: Optional[str]) -> bool:
    """Return True if *node* refers to the local host."""
    if not node:
        return True
    n = str(node).strip().split(".")[0].lower()
    if not n or n in ("local", "localhost", "127.0.0.1", "::1", get_local_node_name().lower()):
        return True
    rmod = _get_remote_mod()
    if rmod and hasattr(rmod, "is_self_host"):
        try:
            return bool(rmod.is_self_host(node))
        except Exception:
            pass
    return False


def discover_fleet_nodes() -> List[str]:
    """Discover remote fleet nodes from centralized remote discovery, ~/.config/pixos/fleet, and Tailscale."""
    local_name = get_local_node_name().lower()
    seen = set()
    nodes: List[str] = []
    offline_peers = set()

    def _add(name: str):
        n = (name or "").strip().split(".")[0]
        if not n or any(ch.isspace() for ch in n) or n.lower() in (local_name, "local", "localhost"):
            return
        if _is_self_node(n):
            return
        if n not in seen:
            seen.add(n)
            nodes.append(n)

    # 1. Explicit fleet config (~/.config/pixos/fleet)
    if FLEET_CONFIG.is_file():
        try:
            for line in FLEET_CONFIG.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    _add(line.split()[0])
        except Exception:
            pass

    # 2. Centralized /pixos/cli/src/remote/remote.py discovery
    rmod = _get_remote_mod()
    if rmod and hasattr(rmod, "discover_hosts"):
        try:
            for rec in (rmod.discover_hosts() or []):
                if not isinstance(rec, dict):
                    continue
                host = (rec.get("host") or rec.get("name") or "").strip().split(".")[0]
                if not host:
                    continue
                if rec.get("is_self"):
                    continue
                if rec.get("online") is False:
                    offline_peers.add(host.lower())
                    continue
                peer_os = rec.get("os")
                if peer_os and str(peer_os).lower() != "linux":
                    continue
                _add(host)
        except Exception:
            pass

    # 3. Live Tailscale peers (fast local socket query)
    ts_bin = shutil.which("tailscale")
    if ts_bin:
        try:
            res = subprocess.run([ts_bin, "status", "--json"], capture_output=True, text=True, timeout=1.5)
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout)
                for peer in (data.get("Peer") or {}).values():
                    if not isinstance(peer, dict):
                        continue
                    dns = (peer.get("DNSName") or "").split(".")[0]
                    host = dns or (peer.get("HostName") or "")
                    if not peer.get("Online", False):
                        if host:
                            offline_peers.add(host.strip().split(".")[0].lower())
                        continue
                    peer_os = peer.get("OS")
                    if peer_os and str(peer_os).lower() != "linux":
                        continue
                    _add(host)
        except Exception:
            pass

    for fn in DEFAULT_FLEET_NODES:
        if fn.lower() not in offline_peers:
            _add(fn)
    return nodes


def _ssh_bin() -> str:
    """Real OpenSSH client, never the ~/.local/bin/ssh multiplexer shim.

    The shim re-evals the remote command through a wrapper that mangles
    multi-line quoted scripts (parens/quotes); single-word probes survive
    but embedded python breaks. Absolute /usr/bin/ssh bypasses it.
    """
    for cand in ("/usr/bin/ssh", "/bin/ssh", "ssh"):
        if "/" in cand:
            if Path(cand).exists():
                return cand
        elif shutil.which(cand):
            return cand
    return "ssh"


def _ssh_args(node: str, timeout: int = 5) -> List[str]:
    """SSH argv prefix with fail-fast fleet options.

    BatchMode keeps a missing key from hanging on a password prompt
    (this module drives the interactive mod+z menu); ConnectTimeout
    bounds dead-node waits. Mirrors common.remote_exec semantics.
    """
    return [_ssh_bin(), "-o", f"ConnectTimeout={int(max(1, timeout))}",
            "-o", "BatchMode=yes", node]


def get_local_node_name() -> str:
    """Returns local node hostname/alias."""
    return socket.gethostname().split(".")[0]


def is_port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((host, port))
        s.close()
        return True
    except Exception:
        return False


def get_vnc_ports(slot: int, heads: int = 2) -> Dict[str, int]:
    base_port = 5910 + (slot * 2)
    ports: Dict[str, int] = {}
    for h in range(1, max(1, heads) + 1):
        if h <= 2:
            ports[f"headless-{h}"] = base_port + (h - 1)
        else:
            ports[f"headless-{h}"] = 5950 + (slot * 8) + (h - 3)
    return ports


# -----------------------------------------------------------------------------
# Slot Discovery
# -----------------------------------------------------------------------------

def slot_build(ipc_sock: Optional[str], display: Optional[str] = None) -> str:
    """Short build tag for a compositor (e.g. 'g75527e9e'), '-' when unknown.

    Queries `niri msg version` against the slot's IPC socket and extracts
    the git hash. Answers 'which binary is this slot actually running' --
    the question behind every deploy-drift investigation.
    """
    if not ipc_sock:
        return "-"
    try:
        env = dict(os.environ)
        env["NIRI_SOCKET"] = ipc_sock
        if display:
            env["WAYLAND_DISPLAY"] = display
        res = subprocess.run(
            ["niri", "msg", "version"], env=env,
            capture_output=True, text=True, timeout=2)
        if res.returncode != 0:
            return "-"
        # 'Compositor version: 26.04 (v26.04-199-gf59664a1)' -> 'gf59664a1'
        for line in res.stdout.splitlines():
            if "Compositor version" in line and "-g" in line:
                h = line.rsplit("-g", 1)[1].rstrip(") \n")
                return f"g{h[:8]}" if h else "-"
        return "-"
    except Exception:
        return "-"


def _is_unit_wedged(
    freezer: Optional[str],
    active: Optional[str],
    main_pid: Any = None,
    pid_alive: Optional[bool] = None,
) -> bool:
    """Return True if a unit's cgroup is frozen while inactive or its main PID is dead."""
    if freezer != "frozen":
        return False
    if active is not None and active != "active":
        return True
    if pid_alive is False:
        return True
    if main_pid is not None:
        try:
            if int(main_pid) <= 0:
                return True
        except (TypeError, ValueError):
            return True
    return False


def detect_wedged_slot(slot_tel: Optional[Dict[str, Any]]) -> bool:
    """Flag a slot as wedged if any unit has FreezerState=='frozen' while inactive or main PID is dead."""
    if not isinstance(slot_tel, dict) or not slot_tel:
        return False
    tel = slot_tel.get("telemetry") if isinstance(slot_tel.get("telemetry"), dict) else slot_tel
    if _is_unit_wedged(
        tel.get("FreezerState"),
        tel.get("ActiveState"),
        tel.get("MainPID"),
        tel.get("main_pid_alive"),
    ):
        return True
    if _is_unit_wedged(
        tel.get("surfaces_freezer"),
        tel.get("surfaces_active"),
        tel.get("surfaces_main_pid"),
        tel.get("surfaces_pid_alive"),
    ):
        return True
    if _is_unit_wedged(
        tel.get("nori_freezer"),
        tel.get("nori_active"),
        tel.get("nori_main_pid"),
        tel.get("nori_pid_alive"),
    ):
        return True
    units = tel.get("units")
    if isinstance(units, dict):
        for u in units.values():
            if isinstance(u, dict) and _is_unit_wedged(
                u.get("FreezerState"), u.get("ActiveState"), u.get("MainPID"), u.get("main_pid_alive")
            ):
                return True
    elif isinstance(units, list):
        for u in units:
            if isinstance(u, dict) and _is_unit_wedged(
                u.get("FreezerState"), u.get("ActiveState"), u.get("MainPID"), u.get("main_pid_alive")
            ):
                return True
    return False


def _query_local_unit_state(unit: str) -> Dict[str, Any]:
    """Query FreezerState, ActiveState, and MainPID for a local systemd --user unit."""
    info: Dict[str, Any] = {"FreezerState": "n/a", "ActiveState": None, "MainPID": None, "main_pid_alive": None}
    try:
        res = subprocess.run(
            ["systemctl", "--user", "show", "-p", "FreezerState,ActiveState,MainPID", unit],
            capture_output=True, text=True, timeout=0.8
        )
        if res.returncode == 0 and res.stdout:
            for line in res.stdout.splitlines():
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if k == "FreezerState" and v:
                    info["FreezerState"] = v
                elif k == "ActiveState" and v:
                    info["ActiveState"] = v
                elif k == "MainPID" and v:
                    try:
                        pid = int(v)
                        info["MainPID"] = pid
                        info["main_pid_alive"] = pid > 0 and Path(f"/proc/{pid}").exists()
                    except ValueError:
                        pass
    except Exception:
        pass
    return info


def _local_slot_telemetry(slot_id: int) -> Dict[str, Any]:
    """Collect lightweight burst/throttle/freezer telemetry for a local slot."""
    uid = os.getuid()
    run_dir = Path(f"/run/user/{uid}")
    now_ms = int(time.time() * 1000)

    burst_active = False
    burst_ttl_ms = 0
    burst_file = run_dir / f"nori-burst-{slot_id}"
    if burst_file.exists():
        try:
            parts = burst_file.read_text(encoding="utf-8", errors="ignore").strip().split()
            if parts:
                exp_ms = int(parts[0])
                if exp_ms > now_ms:
                    burst_active = True
                    burst_ttl_ms = exp_ms - now_ms
        except Exception:
            pass

    display = "wayland-1" if slot_id == 0 else f"wayland-nori-{slot_id}"
    throttled = any((run_dir / f"{surf}-{display}.throttle").exists()
                    for surf in ("niri-pocket", "glasses-dock", "sidebar"))

    freezer = "n/a"
    surfaces_active = None
    surfaces_pid_alive = None
    nori_freezer = "n/a"
    nori_active = None
    nori_pid_alive = None
    if slot_id > 0:
        surf_info = _query_local_unit_state(f"nori-surfaces@{slot_id}.service")
        freezer = surf_info["FreezerState"]
        surfaces_active = surf_info["ActiveState"]
        surfaces_pid_alive = surf_info["main_pid_alive"]

        nori_info = _query_local_unit_state(f"nori@{slot_id}.service")
        nori_freezer = nori_info["FreezerState"]
        nori_active = nori_info["ActiveState"]
        nori_pid_alive = nori_info["main_pid_alive"]

    tel = {
        "burst_active": burst_active,
        "burst_ttl_ms": burst_ttl_ms,
        "throttled": throttled,
        "surfaces_freezer": freezer,
        "surfaces_active": surfaces_active,
        "surfaces_pid_alive": surfaces_pid_alive,
        "nori_freezer": nori_freezer,
        "nori_active": nori_active,
        "nori_pid_alive": nori_pid_alive,
    }
    tel["wedged"] = detect_wedged_slot(tel)
    return tel


def discover_local_slots() -> List[Dict[str, Any]]:
    uid = os.getuid()
    slots = []

    # 1. Slot 0 (Host physical compositor)
    canon_head0 = Path(f"/run/user/{uid}/wayland-head0")
    canon_ipc0 = Path(f"/run/user/{uid}/ipc-head0.sock")

    host_display = os.environ.get("WAYLAND_DISPLAY")
    if not host_display:
        if canon_head0.is_symlink():
            try: host_display = canon_head0.resolve().name
            except Exception: pass
        if not host_display:
            host_display = "wayland-1"

    if canon_ipc0.is_symlink() and canon_ipc0.exists():
        host_sock = str(canon_ipc0)
    else:
        host_socks = sorted(Path(f"/run/user/{uid}").glob("niri.wayland-1.*.sock") or Path(f"/run/user/{uid}").glob("niri.wayland-0.*.sock"), key=lambda p: p.stat().st_mtime)
        host_sock = str(host_socks[-1]) if host_socks else None
    host_wins = []
    if host_sock:
        try:
            res = subprocess.run(["niri", "msg", "--json", "windows"], env={**os.environ, "NIRI_SOCKET": host_sock}, capture_output=True, text=True, timeout=1.5)
            if res.returncode == 0:
                host_wins = json.loads(res.stdout)
        except Exception:
            pass

    host_tel = _local_slot_telemetry(0)
    slots.append({
        "slot": 0,
        "node": get_local_node_name(),
        "type": "host",
        "display": host_display,
        "socket": host_sock,
        "status": "ACTIVE",
        "build": slot_build(host_sock),
        "windows_count": len(host_wins),
        "windows": [{"id": w.get("id"), "app_id": w.get("app_id"), "title": w.get("title")} for w in host_wins[:5]],
        "vnc_ports": None,
        "telemetry": host_tel,
        "wedged": bool(host_tel.get("wedged", False)),
    })

    # 2. Local headless nori slots
    local_socks = sorted(Path(f"/run/user/{uid}").glob("wayland-nori-*"))
    for s in local_socks:
        if not s.is_socket():
            continue
        try:
            slot_id = int(s.name.replace("wayland-nori-", ""))
            canon_slot_ipc = Path(f"/run/user/{uid}/ipc-head{slot_id}.sock")
            if canon_slot_ipc.is_symlink() and canon_slot_ipc.exists():
                ipc_sock = str(canon_slot_ipc)
            else:
                ipc_socks = sorted(Path(f"/run/user/{uid}").glob(f"niri.wayland-nori-{slot_id}.*.sock"), key=lambda p: p.stat().st_mtime)
                ipc_sock = str(ipc_socks[-1]) if ipc_socks else None
            wins = []
            if ipc_sock:
                try:
                    res = subprocess.run(["niri", "msg", "--json", "windows"], env={**os.environ, "NIRI_SOCKET": ipc_sock, "WAYLAND_DISPLAY": s.name}, capture_output=True, text=True, timeout=1.5)
                    if res.returncode == 0:
                        wins = json.loads(res.stdout)
                except Exception:
                    pass
            tel = _local_slot_telemetry(slot_id)
            slots.append({
                "slot": slot_id,
                "node": get_local_node_name(),
                "type": "headless",
                "display": s.name,
                "socket": ipc_sock,
                "status": "ACTIVE",
                "build": slot_build(ipc_sock, s.name),
                "windows_count": len(wins),
                "windows": [{"id": w.get("id"), "app_id": w.get("app_id"), "title": w.get("title")} for w in wins[:5]],
                "vnc_ports": get_vnc_ports(slot_id),
                "telemetry": tel,
                "wedged": bool(tel.get("wedged", False)),
            })
        except ValueError:
            continue

    return slots


_FLEET_SLOTS_CACHE_TTL_SEC = 10.0


def _fleet_slots_cache_path() -> Path:
    run_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(run_dir) / "atop-cache" / "fleet-slots.json"


def _read_fleet_slots_cache() -> Optional[List[Dict[str, Any]]]:
    p = _fleet_slots_cache_path()
    try:
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        ts = float(data.get("ts") or 0.0)
        if time.time() - ts >= _FLEET_SLOTS_CACHE_TTL_SEC:
            return None
        slots = data.get("slots")
        if isinstance(slots, list):
            return slots
    except Exception:
        return None
    return None


def _write_fleet_slots_cache(slots: List[Dict[str, Any]]) -> None:
    p = _fleet_slots_cache_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"ts": time.time(), "slots": slots}), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def discover_remote_slots(node: Optional[str] = None, fresh: bool = False) -> List[Dict[str, Any]]:
    if node is None:
        if not fresh:
            cached = _read_fleet_slots_cache()
            if cached is not None:
                return cached
        peers = discover_fleet_nodes()
        all_remote: List[Dict[str, Any]] = []
        if peers:
            with ThreadPoolExecutor(max_workers=6) as pool:
                for remote_slots in pool.map(discover_remote_slots, peers):
                    all_remote.extend(remote_slots)
        _write_fleet_slots_cache(all_remote)
        return all_remote
    slots = []
    if _is_cached_non_pixos_peer(node):
        return slots
    # Probe remote node via fast SSH
    probe_script = """
import os, sys, json, subprocess, socket, time
from pathlib import Path

uid = os.getuid()
run_dir = Path(f"/run/user/{uid}")
now_ms = int(time.time() * 1000)
out = []

def slot_tel(sid):
    b_active, b_ttl = False, 0
    bf = run_dir / f"nori-burst-{sid}"
    if bf.exists():
        try:
            parts = bf.read_text().strip().split()
            if parts and int(parts[0]) > now_ms:
                b_active = True
                b_ttl = int(parts[0]) - now_ms
        except Exception:
            pass
    disp = "wayland-1" if sid == 0 else f"wayland-nori-{sid}"
    throt = any((run_dir / f"{sf}-{disp}.throttle").exists() for sf in ("niri-pocket", "glasses-dock", "sidebar"))
    def _u_state(unit):
        info = {"FreezerState": "n/a", "ActiveState": None, "MainPID": None, "alive": None}
        try:
            fr = subprocess.run(["systemctl", "--user", "show", "-p", "FreezerState,ActiveState,MainPID", unit], capture_output=True, text=True, timeout=0.8)
            if fr.returncode == 0 and fr.stdout:
                for line in fr.stdout.splitlines():
                    if "=" not in line: continue
                    k, v = line.split("=", 1)
                    v = v.strip()
                    if k == "FreezerState" and v: info["FreezerState"] = v
                    elif k == "ActiveState" and v: info["ActiveState"] = v
                    elif k == "MainPID" and v:
                        try:
                            pid = int(v)
                            info["MainPID"] = pid
                            info["alive"] = pid > 0 and Path(f"/proc/{pid}").exists()
                        except ValueError: pass
        except Exception:
            pass
        return info

    frz, s_act, s_alive = "n/a", None, None
    n_frz, n_act, n_alive = "n/a", None, None
    if sid > 0:
        su = _u_state(f"nori-surfaces@{sid}.service")
        frz, s_act, s_alive = su["FreezerState"], su["ActiveState"], su["alive"]
        nu = _u_state(f"nori@{sid}.service")
        n_frz, n_act, n_alive = nu["FreezerState"], nu["ActiveState"], nu["alive"]
    wedged = (
        (frz == "frozen" and ((s_act is not None and s_act != "active") or s_alive is False))
        or (n_frz == "frozen" and ((n_act is not None and n_act != "active") or n_alive is False))
    )
    return {
        "burst_active": b_active, "burst_ttl_ms": b_ttl, "throttled": throt,
        "surfaces_freezer": frz, "surfaces_active": s_act, "surfaces_pid_alive": s_alive,
        "nori_freezer": n_frz, "nori_active": n_act, "nori_pid_alive": n_alive,
        "wedged": wedged,
    }

# Slot 0 Host
host_socks = sorted(run_dir.glob("niri.wayland-1.*.sock") or run_dir.glob("niri.wayland-0.*.sock"), key=lambda p: p.stat().st_mtime)
h_sock = str(host_socks[-1]) if host_socks else None
h_wins = []
if h_sock:
    try:
        r = subprocess.run(["niri", "msg", "--json", "windows"], env=dict(os.environ, NIRI_SOCKET=h_sock), capture_output=True, text=True, timeout=1.5)
        if r.returncode == 0:
            h_wins = json.loads(r.stdout)
    except: pass
out.append({
    "slot": 0, "type": "host", "display": "wayland-1", "socket": h_sock,
    "status": "ACTIVE" if h_sock else "STOPPED", "windows_count": len(h_wins),
    "windows": [{"id": w.get("id"), "app_id": w.get("app_id"), "title": w.get("title")} for w in h_wins[:5]],
    "vnc_ports": None, "telemetry": slot_tel(0)
})

# Headless nori slots
for s in sorted(run_dir.glob("wayland-nori-*")):
    if not s.is_socket(): continue
    try:
        _c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        _c.settimeout(0.5)
        _c.connect(str(s))
        _c.close()
    except Exception:
        continue
    try:
        sid = int(s.name.replace("wayland-nori-", ""))
        ipc_socks = sorted(run_dir.glob(f"niri.wayland-nori-{sid}.*.sock"), key=lambda p: p.stat().st_mtime)
        ipc = str(ipc_socks[-1]) if ipc_socks else None
        wins = []
        if ipc:
            try:
                r = subprocess.run(["niri", "msg", "--json", "windows"], env=dict(os.environ, NIRI_SOCKET=ipc, WAYLAND_DISPLAY=s.name), capture_output=True, text=True, timeout=1.5)
                if r.returncode == 0: wins = json.loads(r.stdout)
            except: pass
        base_port = 5910 + (sid * 2)
        out.append({
            "slot": sid, "type": "headless", "display": s.name, "socket": ipc,
            "status": "ACTIVE", "windows_count": len(wins),
            "windows": [{"id": w.get("id"), "app_id": w.get("app_id"), "title": w.get("title")} for w in wins[:5]],
            "vnc_ports": {"headless-1": base_port, "headless-2": base_port + 1},
            "telemetry": slot_tel(sid)
        })
    except: pass

print(json.dumps(out))
"""
    try:
        t0 = time.monotonic()
        # PATH export: bootstrapped nodes keep user binaries in ~/.local/bin,
        # which non-interactive SSH sessions omit (probe needs niri there).
        res = subprocess.run(
            _ssh_args(node, 2) + [f"PATH=$HOME/.local/bin:$PATH python3 -c '{probe_script}'"],
            capture_output=True,
            text=True,
            timeout=4.0
        )
        rtt_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if res.returncode == 0 and res.stdout.strip():
            node_slots = json.loads(res.stdout)
            _mark_non_pixos_peer(node, False)
            for s in node_slots:
                s["node"] = node
                if "telemetry" in s:
                    s["latency_ms"] = rtt_ms
                    tel = s["telemetry"]
                    wedged = bool(tel.get("wedged")) or detect_wedged_slot(tel)
                    tel["wedged"] = wedged
                    s["wedged"] = wedged
            return node_slots
        _mark_non_pixos_peer(node, True)
    except Exception:
        _mark_non_pixos_peer(node, True)
    return slots


_NON_PIXOS_CACHE = Path(os.path.expanduser("~/.cache/atop/non_pixos_peers.json"))
_NON_PIXOS_TTL_SEC = 900.0


def _explicit_fleet_hosts() -> set:
    """Hosts explicitly declared in ~/.config/pixos/fleet or ~/.pixos/devices.json."""
    hosts = set()
    if FLEET_CONFIG.is_file():
        try:
            for line in FLEET_CONFIG.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    hosts.add(line.split()[0].split(".")[0].lower())
        except Exception:
            pass
    devices_json = Path(os.path.expanduser("~/.pixos/devices.json"))
    if devices_json.is_file():
        try:
            data = json.loads(devices_json.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict):
                for k in data:
                    hosts.add(str(k).strip().split(".")[0].lower())
            elif isinstance(data, list):
                for item in data:
                    h = item.get("host") or item.get("name") if isinstance(item, dict) else item
                    if h:
                        hosts.add(str(h).strip().split(".")[0].lower())
        except Exception:
            pass
    return hosts


def _is_cached_non_pixos_peer(node: str) -> bool:
    key = (node or "").strip().split(".")[0].lower()
    if not key or key in _explicit_fleet_hosts() or not _NON_PIXOS_CACHE.is_file():
        return False
    try:
        data = json.loads(_NON_PIXOS_CACHE.read_text(encoding="utf-8"))
        ts = float(data.get(key, 0))
        return (time.time() - ts) < _NON_PIXOS_TTL_SEC
    except Exception:
        return False


def _mark_non_pixos_peer(node: str, negative: bool) -> None:
    key = (node or "").strip().split(".")[0].lower()
    if not key:
        return
    try:
        data = {}
        if _NON_PIXOS_CACHE.is_file():
            data = json.loads(_NON_PIXOS_CACHE.read_text(encoding="utf-8")) or {}
        if negative:
            if key in _explicit_fleet_hosts():
                return
            data[key] = time.time()
        else:
            if key not in data:
                return
            data.pop(key, None)
        _NON_PIXOS_CACHE.parent.mkdir(parents=True, exist_ok=True)
        _NON_PIXOS_CACHE.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


# ----------------------------------------------------------------------------
# Remote head resource usage (CPU%/RSS per slot compositor)
# ----------------------------------------------------------------------------

REMOTE_USAGE_SCRIPT = r"""
import json, os, re
from pathlib import Path

uid = os.getuid()
try:
    hz = os.sysconf('SC_CLK_TCK')
except Exception:
    hz = 100
try:
    page = os.sysconf('SC_PAGE_SIZE')
except Exception:
    page = 4096

def sample(pid):
    try:
        with open(f'/proc/{pid}/stat') as f:
            rest = f.read()
        rest = rest[rest.rindex(')') + 1:].split()
        if len(rest) < 20:
            return None
        jiffies = int(rest[11]) + int(rest[12])
        starttime = int(rest[19])
        with open(f'/proc/{pid}/statm') as f:
            rss = int(f.read().split()[1]) * page
        return {'jiffies': jiffies, 'starttime': starttime, 'rss': rss}
    except Exception:
        return None

out = []
# slot -> wayland socket glob: slot 0 is the host compositor
cands = [('0', sorted(Path(f'/run/user/{uid}').glob('niri.wayland-1.*.sock'), key=lambda p: p.stat().st_mtime))]
for s in sorted(Path(f'/run/user/{uid}').glob('wayland-nori-*')):
    if not s.is_socket():
        continue
    try:
        sid = int(s.name.replace('wayland-nori-', ''))
    except Exception:
        continue
    socks = sorted(Path(f'/run/user/{uid}').glob(f'niri.wayland-nori-{sid}.*.sock'), key=lambda p: p.stat().st_mtime)
    cands.append((str(sid), socks))

for sid, socks in cands:
    if not socks:
        out.append({'slot': int(sid), 'pid': None, 'sample': None, 'hz': hz})
        continue
    m = re.search(r'\.(\d+)\.sock$', socks[-1].name)
    pid = int(m.group(1)) if m else None
    out.append({'slot': int(sid), 'pid': pid,
                'sample': sample(pid) if pid else None, 'hz': hz})
print(json.dumps({'node': os.uname().nodename, 'heads': out}))
"""

REMOTE_USAGE_TIMEOUT_SEC = 8.0


def _b64_remote_cmd(script: str) -> str:
    """Wrap a python script for the forced-command ssh wrapper.

    Fleet authorized_keys force every SSH command through
    ~/.ssh/ssh_wrapper, which bare-`eval`s SSH_ORIGINAL_COMMAND — any
    paren/quote inside a `python3 -c '...'` breaks the eval. Base64
    keeps the remote command to [A-Za-z0-9+/=] plus pipes.
    """
    import base64

    blob = base64.b64encode(script.encode()).decode()
    return f"echo {blob} | base64 -d | python3"


def fetch_remote_usage(node: str) -> Dict[str, Any]:
    """One raw /proc sample per head compositor on a remote node.

    Returns {"node": str, "heads": [{slot, pid, sample, hz}]} or
    {"node": node, "error": str}. Single SSH round-trip, ~1s.
    CPU% needs two samples: call remote_head_usage() for rates.
    """
    try:
        res = subprocess.run(
            _ssh_args(node, 4) + [_b64_remote_cmd(REMOTE_USAGE_SCRIPT)],
            capture_output=True, text=True, timeout=REMOTE_USAGE_TIMEOUT_SEC)
    except Exception as e:
        return {"node": node, "error": f"ssh failed: {e}"}
    if res.returncode != 0 or not res.stdout.strip():
        err = (res.stderr or "").strip()[:120] or "empty reply"
        return {"node": node, "error": err}
    try:
        data = json.loads(res.stdout.strip().splitlines()[-1])
    except Exception:
        return {"node": node, "error": "unparseable reply"}
    if not isinstance(data, dict) or "heads" not in data:
        return {"node": node, "error": "bad reply shape"}
    data.setdefault("node", node)
    return data


def remote_head_usage(node: str, interval: float = 0.5) -> Dict[str, Any]:
    """Per-head {cpu, rss} on a remote node (two samples, interval apart).

    Returns {"node": str, "heads": [{slot, pid, cpu, rss}]}. cpu is None
    on dead PID or unusable window; rss is bytes or None. On transport
    failure returns {"node": node, "error": str}.
    """
    from overhead import cpu_percent as _cpu_pct

    first = fetch_remote_usage(node)
    if "error" in first:
        return first
    time.sleep(max(0.2, min(5.0, interval)))
    second = fetch_remote_usage(node)
    if "error" in second:
        return second
    by_slot = {h.get("slot"): h for h in second.get("heads", [])}
    heads = []
    for h in first.get("heads", []):
        sid = h.get("slot")
        cur = by_slot.get(sid, {})
        prev_s, cur_s = h.get("sample"), cur.get("sample")
        cpu, rss = None, None
        if isinstance(cur_s, dict):
            rss = cur_s.get("rss")
            if isinstance(prev_s, dict):
                try:
                    hz = int(cur.get("hz") or h.get("hz") or 100)
                    cpu = _cpu_pct(int(prev_s["jiffies"]),
                                   int(prev_s["starttime"]),
                                   int(cur_s["jiffies"]),
                                   int(cur_s["starttime"]),
                                   float(max(0.2, min(5.0, interval))), hz)
                except Exception:
                    cpu = None
        heads.append({"slot": sid, "pid": cur.get("pid") or h.get("pid"),
                      "cpu": cpu, "rss": rss})
    return {"node": second.get("node", node), "heads": heads}


def list_fleet_slots(node: Optional[str] = None, fresh: bool = False) -> List[Dict[str, Any]]:
    """Lists slots across the fleet or for a specific node (parallelized across peers)."""
    local_name = get_local_node_name()
    if node:
        if _is_self_node(node):
            return discover_local_slots()
        return discover_remote_slots(node)

    all_slots: List[Dict[str, Any]] = []
    all_slots.extend(discover_local_slots())
    peers = discover_fleet_nodes()
    if peers:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for remote_slots in pool.map(discover_remote_slots, peers):
                all_slots.extend(remote_slots)
    return all_slots


# -----------------------------------------------------------------------------
# Slot Operations
# -----------------------------------------------------------------------------

def ensure_slot_running(slot: int, node: Optional[str] = None, bare: bool = False) -> bool:
    """Ensures nori@<slot>.service is active on the local or remote node."""
    if slot == 0:
        return True
    local_name = get_local_node_name()
    if not node or node in ("local", local_name):
        res = subprocess.run(["systemctl", "--user", "is-active", f"nori@{slot}.service"], capture_output=True, text=True)
        is_active = res.stdout.strip() == "active"
        if not is_active:
            print(f"⚡ Starting local nori@{slot}.service...")
            subprocess.run(["systemctl", "--user", "start", f"nori@{slot}.service"], check=True)
            time.sleep(0.5)
        if bare:
            print(f"🧹 Ensuring bare mode (0 surfaces) for Slot {slot}...")
            subprocess.run(["systemctl", "--user", "stop", f"nori-surfaces@{slot}.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                from surface_manager import kill_deck
                kill_deck(slot)
            except Exception:
                pass
        return True
    else:
        cmd = f"systemctl --user is-active nori@{slot}.service || systemctl --user start nori@{slot}.service"
        if bare:
            cmd += f" && systemctl --user stop nori-surfaces@{slot}.service"
        res = subprocess.run(_ssh_args(node) + [cmd], capture_output=True, text=True)
        return res.returncode == 0


def stop_slot(slot: int, node: Optional[str] = None) -> bool:
    if slot == 0:
        print("Error: Cannot stop physical host compositor (Slot 0).", file=sys.stderr)
        return False
    local_name = get_local_node_name()
    if not node or node in ("local", local_name):
        print(f"🛑 Stopping local nori@{slot}.service...")
        subprocess.run(["systemctl", "--user", "thaw", f"nori@{slot}.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["systemctl", "--user", "stop", f"nori@{slot}.service"])
        return True
    else:
        print(f"🛑 Stopping nori@{slot}.service on @{node}...")
        subprocess.run(_ssh_args(node) + [f"systemctl --user thaw nori@{slot}.service >/dev/null 2>&1 || true; systemctl --user stop nori@{slot}.service"])
        return True


def restart_slot(slot: int, node: Optional[str] = None) -> bool:
    """Restart nori@<slot>.service on local or remote node (thawing first if frozen)."""
    if slot == 0:
        print("Error: Cannot restart physical host compositor (Slot 0).", file=sys.stderr)
        return False
    local_name = get_local_node_name()
    if not node or node in ("local", local_name):
        print(f"🔄 Restarting local nori@{slot}.service...")
        subprocess.run(["systemctl", "--user", "thaw", f"nori@{slot}.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        res = subprocess.run(["systemctl", "--user", "restart", f"nori@{slot}.service"])
        return res.returncode == 0
    print(f"🔄 Restarting nori@{slot}.service on @{node}...")
    res = subprocess.run(_ssh_args(node) + [f"systemctl --user thaw nori@{slot}.service >/dev/null 2>&1 || true; systemctl --user restart nori@{slot}.service"])
    return res.returncode == 0


def freeze_slot_surfaces(slot: int, freeze: bool = True, node: Optional[str] = None) -> bool:
    """Freeze or thaw nori-surfaces@<slot>.service on local or remote node."""
    if slot == 0:
        return False
    action = "freeze" if freeze else "thaw"
    local_name = get_local_node_name()
    if not node or node in ("local", local_name):
        res = subprocess.run(["systemctl", "--user", action, f"nori-surfaces@{slot}.service"],
                             capture_output=True, text=True)
        return res.returncode == 0
    res = subprocess.run(_ssh_args(node) + [f"systemctl --user {action} nori-surfaces@{slot}.service"],
                         capture_output=True, text=True)
    return res.returncode == 0


def throttle_slot_surfaces(slot: int, throttled: bool = True, node: Optional[str] = None) -> bool:
    """Throttle or unthrottle slot surfaces locally or on a remote node."""
    local_name = get_local_node_name()
    if not node or node in ("local", local_name):
        try:
            from surface_manager import throttle_slot
            return throttle_slot(slot=slot, throttled=throttled)
        except Exception:
            return False
    subcmd = "throttle" if throttled else "unthrottle"
    res = subprocess.run(_ssh_args(node) + [f"PATH=$HOME/.local/bin:$PATH surface {subcmd} --slot {int(slot)}"],
                         capture_output=True, text=True)
    return res.returncode == 0


def reset_slot(slot: int, node: Optional[str] = None) -> bool:
    """Force a headless slot back to 0-5Hz standby: thaw wedged units, clear burst hold, throttle & freeze surfaces."""
    if slot == 0:
        return True
    local_name = get_local_node_name()
    if not node or node in ("local", local_name):
        tel = _local_slot_telemetry(slot)
        if detect_wedged_slot(tel):
            for unit in (f"nori@{slot}.service", f"nori-surfaces@{slot}.service"):
                subprocess.run(["systemctl", "--user", "thaw", unit],
                               capture_output=True, text=True)
        burst_file = Path(f"/run/user/{os.getuid()}/nori-burst-{slot}")
        try:
            burst_file.unlink(missing_ok=True)
        except Exception:
            pass
        throttle_slot_surfaces(slot, throttled=True)
        res = subprocess.run(["systemctl", "--user", "is-active", f"nori-surfaces@{slot}.service"],
                             capture_output=True, text=True)
        if res.stdout.strip() == "active":
            freeze_slot_surfaces(slot, freeze=True)
        return True
    cmd = (
        f"(systemctl --user thaw nori@{int(slot)}.service nori-surfaces@{int(slot)}.service >/dev/null 2>&1 || true) && "
        f"rm -f /run/user/$(id -u)/nori-burst-{int(slot)} && "
        f"(PATH=$HOME/.local/bin:$PATH surface throttle --slot {int(slot)} >/dev/null 2>&1 || true) && "
        f"(systemctl --user is-active -q nori-surfaces@{int(slot)}.service && "
        f"systemctl --user freeze nori-surfaces@{int(slot)}.service || true)"
    )
    res = subprocess.run(_ssh_args(node) + [cmd], capture_output=True, text=True)
    return res.returncode == 0


def nori_binary_version(binary_path: Path) -> str:
    """Return short version/commit string for a local nori binary."""
    try:
        res = subprocess.run([str(binary_path), "--version"], capture_output=True, text=True, timeout=2)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip().splitlines()[0]
    except Exception:
        pass
    return "unknown"


def resolve_nori_binary(binary_path: Optional[str] = None) -> Optional[Path]:
    """Resolve the local nori binary from explicit arg, repo target, or PATH."""
    if binary_path:
        p = Path(os.path.expanduser(binary_path))
        return p if p.is_file() else None
    candidates = [
        REPO_ROOT / "desktop" / "nori" / "target" / "release" / "niri",
        REPO_ROOT / "desktop" / "nori" / "target" / "release" / "nori",
        Path(os.path.expanduser("~/.local/bin/nori")),
        REPO_ROOT / "desktop" / "nori" / "target" / "debug" / "niri",
    ]
    which_nori = shutil.which("nori")
    if which_nori:
        candidates.append(Path(which_nori))
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def deploy_nori(
    binary_path: Optional[str] = None,
    nodes: Optional[List[str]] = None,
    restart_slots: bool = True,
) -> Dict[str, Any]:
    """Atomically install nori binary to ~/.local/bin/nori on local/peer nodes and restart active headless slots."""
    src_bin = resolve_nori_binary(binary_path)
    if not src_bin:
        expected = binary_path or str(REPO_ROOT / "desktop" / "nori" / "target" / "release" / "niri")
        return {"ok": False, "error": f"nori binary not found: {expected}"}

    version = nori_binary_version(src_bin)
    local_name = get_local_node_name()
    if nodes and any(n in ("all", "@all") for n in nodes):
        target_nodes = [local_name] + discover_fleet_nodes()
    else:
        target_nodes = list(nodes) if nodes else [local_name]
    results: List[Dict[str, Any]] = []

    def _deploy_one(node: str) -> Dict[str, Any]:
        is_local = _is_self_node(node)
        if is_local:
            dst_dir = Path(os.path.expanduser("~/.local/bin"))
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst_bin = dst_dir / "nori"
            tmp_bin = dst_dir / "nori.new"
            try:
                if src_bin.resolve() != dst_bin.resolve():
                    shutil.copy2(src_bin, tmp_bin)
                    os.chmod(tmp_bin, 0o755)
                    os.replace(tmp_bin, dst_bin)
            except Exception as e:
                return {"node": local_name, "ok": False, "error": str(e), "version": version, "restarted_slots": []}

            restarted: List[int] = []
            if restart_slots:
                for s in discover_local_slots():
                    sid = int(s.get("slot", 0))
                    if sid > 0 and restart_slot(sid):
                        restarted.append(sid)
            return {
                "node": local_name,
                "ok": True,
                "version": nori_binary_version(dst_bin),
                "restarted_slots": restarted,
            }

        # Remote peer deploy via scp + atomic mv + headless slot restart
        scp_bin = shutil.which("/usr/bin/scp") or shutil.which("scp") or "scp"
        try:
            subprocess.run(
                _ssh_args(node, 3) + ["mkdir -p ~/.local/bin"],
                capture_output=True, text=True, timeout=5, check=True,
            )
            subprocess.run(
                [scp_bin, "-q", "-o", "ConnectTimeout=3", "-o", "BatchMode=yes",
                 str(src_bin), f"{node}:~/.local/bin/nori.new"],
                capture_output=True, text=True, timeout=180, check=True,
            )
            remote_cmd = (
                "chmod 755 ~/.local/bin/nori.new && "
                "mv -f ~/.local/bin/nori.new ~/.local/bin/nori && "
                "~/.local/bin/nori --version | head -n 1"
            )
            r_inst = subprocess.run(
                _ssh_args(node, 3) + [remote_cmd],
                capture_output=True, text=True, timeout=8, check=True,
            )
            remote_ver = r_inst.stdout.strip() or version
            restarted = []
            if restart_slots:
                for s in discover_remote_slots(node):
                    sid = int(s.get("slot", 0))
                    if sid > 0 and restart_slot(sid, node=node):
                        restarted.append(sid)
            return {
                "node": node,
                "ok": True,
                "version": remote_ver,
                "restarted_slots": restarted,
            }
        except Exception as e:
            return {"node": node, "ok": False, "error": str(e), "version": version, "restarted_slots": []}

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(target_nodes)))) as pool:
        results = list(pool.map(_deploy_one, target_nodes))

    return {
        "ok": all(r.get("ok") for r in results),
        "source": str(src_bin),
        "version": version,
        "results": results,
    }


def fetch_slot_logs(slot: int, node: Optional[str] = None, lines: int = 25) -> str:
    """Fetch recent journalctl user logs for a local or remote slot's compositor service."""
    unit = "niri.service" if int(slot) == 0 else f"nori@{int(slot)}.service"
    cmd_str = f"journalctl --user -u {unit} -n {int(lines)} --no-pager -o short"
    local_name = get_local_node_name()
    try:
        if not node or node in ("local", local_name):
            res = subprocess.run(cmd_str.split(), capture_output=True, text=True, timeout=3)
        else:
            res = subprocess.run(_ssh_args(node, 3) + [cmd_str], capture_output=True, text=True, timeout=5)
        out = (res.stdout or "").strip()
        if out:
            return out
        err = (res.stderr or "").strip()
        return err or f"(no journal entries for {unit} on {node or local_name})"
    except Exception as e:
        return f"Error fetching logs for {unit}: {e}"


def spawn_in_slot(slot: int, cmd_args: List[str], node: Optional[str] = None, bare: bool = False) -> bool:
    """Spawns an application command into target slot on local or remote node."""
    cmd_args = list(cmd_args)
    if not node and "--node" in cmd_args:
        idx = cmd_args.index("--node")
        if idx + 1 < len(cmd_args):
            node = cmd_args[idx + 1]
            cmd_args = cmd_args[:idx] + cmd_args[idx + 2:]

    if "--bare" in cmd_args:
        cmd_args.remove("--bare")
        bare = True
    if "--no-surfaces" in cmd_args:
        cmd_args.remove("--no-surfaces")
        bare = True

    ensure_slot_running(slot, node, bare=bare)
    display = f"wayland-nori-{slot}" if slot > 0 else "wayland-1"

    local_name = get_local_node_name()
    if not node or node in ("local", local_name):
        env = dict(os.environ)
        env["WAYLAND_DISPLAY"] = display
        if slot > 0:
            uid = os.getuid()
            socks = sorted(Path(f"/run/user/{uid}").glob(f"niri.{display}.*.sock"), key=lambda p: p.stat().st_mtime)
            if socks:
                env["NIRI_SOCKET"] = str(socks[-1])
        print(f"🚀 Spawning client into local Slot {slot} ({display}): {' '.join(cmd_args)}")
        subprocess.Popen(cmd_args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    else:
        cmd_str = " ".join(cmd_args)
        remote_exec = (
            f"NIRI_SOCKET=$(ls -t /run/user/$(id -u)/niri.{display}.*.sock 2>/dev/null | head -n1) "
            f"WAYLAND_DISPLAY={display} nohup {cmd_str} >/dev/null 2>&1 &"
        )
        print(f"🚀 Spawning client on @{node} Slot {slot} ({display}): {cmd_str}")
        subprocess.Popen(_ssh_args(node) + [remote_exec])
        return True


def copy_path_to_main_clipboard(path: str) -> bool:
    """Best-effort: put a screenshot path on the host (slot 0) clipboard."""
    try:
        import shutil as _shutil
        if not _shutil.which("wl-copy"):
            return False
        rd = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        env = dict(os.environ, WAYLAND_DISPLAY="wayland-1")
        for sock in sorted(Path(rd).glob("niri.wayland-1.*.sock"),
                           key=lambda p: p.stat().st_mtime if p.exists() else 0):
            env["NIRI_SOCKET"] = str(sock)
            break
        res = subprocess.run(["wl-copy", "--no-newline"], input=path.encode(),
                             env=env, capture_output=True, timeout=3.0)
        return res.returncode == 0
    except Exception:
        return False


def snapshot_slot(slot: int, head: int = 1, node: Optional[str] = None, out_file: Optional[str] = None) -> Optional[str]:
    """Captures a screenshot of a slot output and returns saved path."""
    display = f"wayland-nori-{slot}" if slot > 0 else "wayland-1"
    output_name = f"headless-{head}" if slot > 0 else f"head-{head}"
    local_name = get_local_node_name()
    node_tag = node or local_name

    if not out_file:
        out_file = str(THUMBS_DIR / f"slot_{node_tag}_{slot}_h{head}.png")

    if not node or node in ("local", local_name):
        env = dict(os.environ)
        env["WAYLAND_DISPLAY"] = display
        cmd = ["grim"]
        if slot > 0:
            cmd.extend(["-o", output_name])
        cmd.append(out_file)
        res = subprocess.run(cmd, env=env, capture_output=True)
        if res.returncode == 0:
            copy_path_to_main_clipboard(out_file)
            return out_file
    else:
        remote_tmp = f"/tmp/shot_{slot}_{head}.png"
        ssh_cmd = f"WAYLAND_DISPLAY={display} grim -o {output_name} {remote_tmp} && cat {remote_tmp}"
        res = subprocess.run(_ssh_args(node, 3) + [ssh_cmd], capture_output=True)
        if res.returncode == 0 and res.stdout:
            with open(out_file, "wb") as f:
                f.write(res.stdout)
            copy_path_to_main_clipboard(out_file)
            return out_file
    return None


# -----------------------------------------------------------------------------
# Keystroke Injection & Modifiers
# -----------------------------------------------------------------------------

KEYSYMS: Dict[str, int] = {
    "super": 0xFFEB, "super_l": 0xFFEB, "super_r": 0xFFEC, "mod4": 0xFFEB,
    "alt": 0xFFE9, "alt_l": 0xFFE9, "alt_r": 0xFFEA, "mod1": 0xFFE9,
    "ctrl": 0xFFE3, "ctrl_l": 0xFFE3, "ctrl_r": 0xFFE4, "control": 0xFFE3,
    "shift": 0xFFE1, "shift_l": 0xFFE1, "shift_r": 0xFFE2,
    "ret": 0xFF0D, "return": 0xFF0D, "enter": 0xFF0D,
    "esc": 0xFF1B, "escape": 0xFF1B, "tab": 0xFF09,
    "space": 0x20, "backspace": 0xFF08, "delete": 0xFFFF,
    "up": 0xFF52, "down": 0xFF54, "left": 0xFF51, "right": 0xFF53,
    "home": 0xFF50, "end": 0xFF57,
    **{f"f{i}": 0xFFBE + i for i in range(1, 13)},
}


def keysym_for(token: str) -> int:
    key = token.lower()
    if key in KEYSYMS:
        return KEYSYMS[key]
    if len(token) == 1 and 0x20 <= ord(token) <= 0x7E:
        return ord(token)
    raise ValueError(f"Unknown key {token!r} (a-z, 0-9, super/ctrl/alt/shift, F1-F12, return/escape/tab/space)")


def parse_keys(spec: str) -> List[tuple]:
    """'Super+Q' -> [(keysym, down), ...]; all-but-last held as modifiers,
    last key tapped, modifiers released in reverse."""
    tokens = [t for t in spec.split("+") if t]
    if not tokens:
        raise ValueError("empty --keys spec")
    syms = [keysym_for(t) for t in tokens]
    events = [(s, True) for s in syms[:-1]]
    events += [(syms[-1], True), (syms[-1], False)]
    events += [(s, False) for s in reversed(syms[:-1])]
    return events


def rfb_send_keys(host: str, port: int, events: List[tuple], hold_ms: int = 50, timeout: float = 5.0):
    """Injects key events directly over RFB protocol handshake."""
    s = socket.create_connection((host, port), timeout=timeout)
    s.settimeout(timeout)
    try:
        def rx(n):
            buf = b""
            while len(buf) < n:
                chunk = s.recv(n - len(buf))
                if not chunk:
                    raise RuntimeError("VNC closed mid-handshake")
                buf += chunk
            return buf
        ver = rx(12)
        s.sendall(ver)
        nsec = struct.unpack("B", rx(1))[0]
        if nsec:
            rx(nsec)
        s.sendall(struct.pack("B", 1))  # None auth
        res = struct.unpack("!I", rx(4))[0]
        if res != 0:
            raise RuntimeError(f"VNC auth refused ({res})")
        s.sendall(struct.pack("B", 1))  # ClientInit shared
        head = rx(24)
        namelen = struct.unpack("!I", head[20:24])[0]
        if namelen:
            rx(namelen)

        hold_after = len(events) // 2 - 1
        for i, (keysym, down) in enumerate(events):
            s.sendall(struct.pack("!BBHI", 4, 1 if down else 0, 0, keysym))
            if i == hold_after and hold_ms:
                time.sleep(hold_ms / 1000)
        time.sleep(0.2)
    finally:
        s.close()


def press_slot(slot: int, keys: str, head: int = 1, node: Optional[str] = None, hold_ms: int = 50) -> bool:
    """Injects key combo into target slot via RFB."""
    events = parse_keys(keys)
    ports = get_vnc_ports(slot)
    head_key = f"headless-{head}"
    port = ports.get(head_key, 5910 + (slot * 2))

    local_name = get_local_node_name()
    target_host = "127.0.0.1" if not node or node in ("local", local_name) else node

    # Ensure wayvnc server is up
    if not is_port_open(target_host, port):
        viewer_py = Path(__file__).resolve().parent / "nori_viewer.py"
        subprocess.run([sys.executable, str(viewer_py), "attach", "--slot", str(slot), "--heads", str(head)] + (["--node", node] if node else []), capture_output=True)
        time.sleep(0.5)

    try:
        rfb_send_keys(target_host, port, events, hold_ms=hold_ms)
        return True
    except Exception as e:
        print(f"Error injecting keys to slot {slot} on {target_host}:{port}: {e}", file=sys.stderr)
def action_slot(slot: int, action_name: str, node: Optional[str] = None) -> bool:
    """Executes a niri IPC action in target slot."""
    local_name = get_local_node_name()
    if not node or node in ("local", local_name):
        sockets = sorted(
            Path(f"/run/user/{os.getuid()}").glob(f"niri.wayland-nori-{slot}.*.sock"),
            key=lambda p: p.stat().st_mtime,
        )
        if not sockets:
            print(f"Error: No socket found for slot {slot}", file=sys.stderr)
            return False
        env = dict(os.environ)
        env["NIRI_SOCKET"] = str(sockets[-1])
        res = subprocess.run(["niri", "msg", "action", action_name], env=env)
        return res.returncode == 0
    else:
        cmd = f"NIRI_SOCKET=$(ls -t /run/user/$(id -u)/niri.wayland-nori-{slot}.*.sock 2>/dev/null | head -1) niri msg action {action_name}"
        res = subprocess.run(_ssh_args(node, 3) + [cmd])
        return res.returncode == 0


def set_slot_target(slot: int, node: Optional[str] = None) -> bool:
    """Sets the active session target context for keybindings and desktop surfaces."""
    state = {}
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r") as f:
                state = json.load(f)
        except Exception:
            state = {}

    state["active_slot"] = slot if slot > 0 else None
    state["remote_host"] = node if slot > 0 else None
    state["timestamp"] = time.time()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

    target_str = f"Slot {slot}" if slot > 0 else "Host (Slot 0)"
    if node and slot > 0:
        target_str += f" on @{node}"
    print(f"󰌢 Desktop session target context set to: {target_str}")
    return True


# -----------------------------------------------------------------------------
# CLI Interface
# -----------------------------------------------------------------------------

def print_slots_table(slots: List[Dict[str, Any]]):
    print(f"\n{'SLOT':<6} {'NODE':<12} {'TYPE':<10} {'STATUS':<8} {'BUILD':<11} {'WINDOWS':<9} {'PORTS':<12} {'DISPLAY':<18} {'TOP APPS'}")
    print("-" * 107)
    for s in slots:
        slot_str = str(s.get("slot"))
        node_str = f"@{s.get('node', 'local')}"
        type_str = s.get("type", "headless")
        status_str = s.get("status", "UNKNOWN")
        if s.get("wedged") or detect_wedged_slot(s.get("telemetry")):
            status_str = f"{status_str} [WEDGED]"
        build_str = s.get("build", "-")
        win_count = str(s.get("windows_count", 0))
        ports_dict = s.get("vnc_ports")
        if isinstance(ports_dict, dict) and ports_dict:
            ports_str = ",".join(str(ports_dict[k]) for k in sorted(ports_dict.keys()))
        else:
            ports_str = "-"
        disp_str = s.get("display", "-")
        app_list = [w.get("app_id") or w.get("title", "")[:12] for w in s.get("windows", [])]
        apps_str = ", ".join(filter(None, app_list)) or "—"
        print(f"{slot_str:<6} {node_str:<12} {type_str:<10} {status_str:<8} {build_str:<11} {win_count:<9} {ports_str:<12} {disp_str:<18} {apps_str}")
    print()


def main():
    parser = argparse.ArgumentParser(description="PiX OS Z-Axis & Multi-Socket nori Orchestrator")
    sub = parser.add_subparsers(dest="sub", required=True)

    lp = sub.add_parser("list", help="List all slots across the fleet or specific node")
    lp.add_argument("--node", default=None, help="Target node alias (e.g. inspiron)")
    lp.add_argument("--json", action="store_true", help="Output JSON format")
    lp.add_argument("--fresh", action="store_true", help="Bypass 10s fleet slot cache")

    st = sub.add_parser("start", help="Start a nori headless persistent slot")
    st.add_argument("slot", type=int, help="Slot ID (1..N)")
    st.add_argument("--node", default=None, help="Target node alias")
    st.add_argument("--bare", "--no-surfaces", dest="bare", action="store_true", help="Start nori in bare compositor mode (0 surfaces)")

    sp_stop = sub.add_parser("stop", help="Stop a nori headless slot")
    sp_stop.add_argument("slot", type=int, help="Slot ID (1..N)")
    sp_stop.add_argument("--node", default=None, help="Target node alias")

    sp_restart = sub.add_parser("restart", help="Restart a nori headless slot")
    sp_restart.add_argument("slot", type=int, help="Slot ID (1..N)")
    sp_restart.add_argument("--node", default=None, help="Target node alias")

    sp_reset = sub.add_parser("reset", help="Reset a slot to 0-5Hz standby (clear burst, throttle & freeze surfaces)")
    sp_reset.add_argument("slot", type=int, help="Slot ID (1..N)")
    sp_reset.add_argument("--node", default=None, help="Target node alias")

    rp = sub.add_parser("run", help="Spawn an application command into target slot")
    rp.add_argument("slot", type=int, help="Slot ID (0=host, 1..N=nori headless)")
    rp.add_argument("--node", default=None, help="Target node alias")
    rp.add_argument("cmd", nargs=argparse.REMAINDER, help="Command and arguments to execute")

    at = sub.add_parser("attach", help="Attach multi-head viewer to slot")
    at.add_argument("slot", type=int, help="Slot ID (1..N)")
    at.add_argument("--node", default=None, help="Target node alias")
    at.add_argument("--mode", default="windowed", choices=["windowed", "nested-full"])
    at.add_argument("--heads", type=int, default=None, help="Number of virtual heads to stream (default: auto-detect)")

    sub.add_parser("detach", help="Detach viewer and return to host session (Slot 0)")

    sh = sub.add_parser("shot", help="Capture screenshot of a slot output")
    sh.add_argument("slot", type=int, help="Slot ID (0=host, 1..N=nori headless)")
    sh.add_argument("--head", type=int, default=1, help="Head index (1 or 2)")
    sh.add_argument("--node", default=None, help="Target node alias")
    sh.add_argument("--out", default=None, help="Output image file path")

    pr = sub.add_parser("press", help="Inject key combo into a slot over RFB")
    pr.add_argument("slot", type=int, help="Slot ID (1..N=nori headless)")
    pr.add_argument("--keys", required=True, help="Key combo e.g. Super+Shift+Q, Super+Return, Alt+Tab")
    pr.add_argument("--head", type=int, default=1, help="Head index (1 or 2)")
    pr.add_argument("--node", default=None, help="Target node alias")
    pr.add_argument("--hold", type=int, default=50, help="Hold duration in ms")

    act = sub.add_parser("action", help="Send niri IPC action directly to target slot")
    act.add_argument("slot", type=int, help="Slot ID (1..N)")
    act.add_argument("action", help="Action name e.g. focus-column-right, toggle-overview")
    act.add_argument("--node", default=None, help="Target node alias")

    tgt = sub.add_parser("target", help="Set active session target context for keybindings and surfaces")
    tgt.add_argument("slot", type=int, help="Slot ID (0=host, 1..N=nori)")
    tgt.add_argument("--node", default=None, help="Target node alias")

    args = parser.parse_args()

    if args.sub == "list":
        slots = list_fleet_slots(args.node, fresh=getattr(args, "fresh", False))
        if args.json:
            print(json.dumps(slots, indent=2))
        else:
            print_slots_table(slots)
        return 0

    elif args.sub == "start":
        ok = ensure_slot_running(args.slot, args.node, bare=getattr(args, "bare", False))
        return 0 if ok else 1

    elif args.sub == "stop":
        ok = stop_slot(args.slot, args.node)
        return 0 if ok else 1

    elif args.sub == "restart":
        ok = restart_slot(args.slot, args.node)
        return 0 if ok else 1

    elif args.sub == "reset":
        ok = reset_slot(args.slot, args.node)
        return 0 if ok else 1

    elif args.sub == "run":
        if not args.cmd:
            print("Error: Specify a command to run in slot.", file=sys.stderr)
            return 1
        ok = spawn_in_slot(args.slot, args.cmd, args.node)
        return 0 if ok else 1

    elif args.sub == "attach":
        viewer_py = Path(__file__).resolve().parent / "nori_viewer.py"
        vargs = [sys.executable, str(viewer_py), "attach", "--slot", str(args.slot), "--mode", args.mode]
        if args.heads is not None:
            vargs.extend(["--heads", str(args.heads)])
        if args.node:
            vargs.extend(["--node", args.node])
        res = subprocess.run(vargs)
        return res.returncode

    elif args.sub == "detach":
        viewer_py = Path(__file__).resolve().parent / "nori_viewer.py"
        res = subprocess.run([sys.executable, str(viewer_py), "detach"])
        return res.returncode

    elif args.sub == "shot":
        saved = snapshot_slot(args.slot, head=args.head, node=args.node, out_file=args.out)
        if saved:
            print(f"📸 Snapshot saved to: {saved}")
            return 0
        else:
            print("Error capturing snapshot.", file=sys.stderr)
            return 1

    elif args.sub == "press":
        ok = press_slot(args.slot, args.keys, head=args.head, node=args.node, hold_ms=args.hold)
        if ok:
            print(f"🎹 Key combo {args.keys} injected into slot {args.slot}")
            return 0
        else:
            print(f"Error injecting keys into slot {args.slot}", file=sys.stderr)
            return 1

    elif args.sub == "action":
        ok = action_slot(args.slot, args.action, node=args.node)
        return 0 if ok else 1

    elif args.sub == "target":
        ok = set_slot_target(args.slot, node=args.node)
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
