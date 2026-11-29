"""Unified Viewer Presence & 3-State Throttling Engine for PiX OS atop.

States:
  - ``viewed``: ``viewer_count > 0`` and visible (or within focus grace) -> 60fps, unthrottled.
  - ``unviewed-slow``: ``viewer_count == 0`` or unfocused past focus grace ->
    5fps local / 2fps remote via ``wayvncctl -S <ctl> set-fps``, throttled deck surfaces.
    NEVER calls ``wayvncctl detach`` (wayvnc 0.10.2 exits on detach).
  - ``unviewed-frozen``: past freeze horizon with no active ``HeadLeaseManager``
    agent lease -> best-effort thumbnail refresh, park outputs, freeze/stop idle wayvnc.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import glob
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

VIEWED_FPS = 60
LOCAL_SLOW_FPS = 5
REMOTE_SLOW_FPS = 2
FROZEN_FPS = 0

AC_FOCUS_GRACE_S = 5.0
AC_FREEZE_HORIZON_S = 60.0
BATTERY_FOCUS_GRACE_S = 2.0
BATTERY_FREEZE_HORIZON_S = 20.0

VALID_VIEW_STATES = ("viewed", "unviewed-slow", "unviewed-frozen")
VALID_TRANSPORTS = ("lan", "tailscale", "ssh", "local", "waypipe")


def _ssh_mux_opts() -> List[str]:
    ctrl_dir = Path("~/.cache").expanduser()
    try:
        ctrl_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    except OSError:
        pass
    return [
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath={ctrl_dir / 'pixos-ssh-%C'}",
        "-o", "ControlPersist=300",
    ]


def _is_remote_host(host: Optional[str]) -> bool:
    if not host:
        return False
    return str(host).strip().lower() not in ("", "local", "localhost", "127.0.0.1", "::1")


def get_status_file_path() -> Path:
    """Return the path to the atomic viewer status JSON file."""
    override = os.environ.get("PIXOS_ATOP_VIEW_STATUS_FILE")
    if override:
        return Path(override)
    return Path(f"/run/user/{os.getuid()}/pixos-atop-view-status.json")


def is_on_battery(power_supply_dir: str = "/sys/class/power_supply") -> bool:
    """Return True if the host is currently running on battery power.

    Checks ``AC*/online`` first (``0`` => battery, ``1`` => AC), then falls back
    to ``BAT*/status`` (``Discharging`` => battery). Fails open to False (AC).
    """
    base = Path(power_supply_dir)
    try:
        ac_files = sorted(glob.glob(str(base / "AC*" / "online")))
        for ac_path in ac_files:
            try:
                val = Path(ac_path).read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if val == "0":
                return True
            if val == "1":
                return False

        bat_files = sorted(glob.glob(str(base / "BAT*" / "status")))
        for bat_path in bat_files:
            try:
                status = Path(bat_path).read_text(encoding="utf-8").strip().lower()
            except OSError:
                continue
            if status == "discharging":
                return True
            if status in ("charging", "full", "not charging"):
                return False
    except Exception:
        pass
    return False


def get_grace_timers(on_battery: Optional[bool] = None) -> Tuple[float, float]:
    """Return ``(focus_grace_s, freeze_horizon_s)`` for AC or battery."""
    battery = is_on_battery() if on_battery is None else bool(on_battery)
    if battery:
        return BATTERY_FOCUS_GRACE_S, BATTERY_FREEZE_HORIZON_S
    return AC_FOCUS_GRACE_S, AC_FREEZE_HORIZON_S


def has_agent_hold(slot: Optional[int]) -> bool:
    """Return True if ``HeadLeaseManager`` holds an active lease on ``slot``.

    Fails open to False if ``HeadLeaseManager`` is unavailable or raises.
    """
    if slot is None:
        return False
    try:
        slot_num = int(slot)
    except (TypeError, ValueError):
        return False
    if slot_num <= 0:
        return False

    try:
        try:
            from display.lease import HeadLeaseManager
        except ImportError:
            cli_src = str(Path(__file__).resolve().parents[2] / "cli" / "src")
            if cli_src not in sys.path:
                sys.path.insert(0, cli_src)
            from display.lease import HeadLeaseManager
        lease = HeadLeaseManager().get_lease(slot_num)
        return lease is not None
    except Exception:
        return False


def _parse_wayvnc_client_list(output: str) -> Optional[int]:
    """Parse ``wayvncctl client-list`` stdout (JSON or plain text)."""
    text = (output or "").strip()
    if not text:
        return 0
    low = text.lower()
    if "no clients" in low or low == "0 clients":
        return 0

    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return len(parsed)
        if isinstance(parsed, dict):
            clients = parsed.get("clients")
            if isinstance(clients, list):
                return len(clients)
            return len(parsed)
    except (ValueError, TypeError):
        pass

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    id_lines = [ln for ln in lines if ln.lower().startswith("id:")]
    if id_lines:
        return len(id_lines)

    client_lines = [
        ln for ln in lines
        if not ln.lower().startswith("clients") and not set(ln) <= {"-", "="}
    ]
    return len(client_lines)


def _count_established_tcp_from_proc(proc_tcp_text: str, port: int) -> int:
    """Count ESTABLISHED (state ``01``) sockets on ``port`` in ``/proc/net/tcp``."""
    target_hex = f"{int(port):04X}"
    count = 0
    for line in (proc_tcp_text or "").splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0] == "sl":
            continue
        local_addr = parts[1]
        state = parts[3].upper()
        if ":" not in local_addr:
            continue
        _, hex_port = local_addr.rsplit(":", 1)
        if hex_port.upper() == target_hex and state == "01":
            count += 1
    return count


def _count_tcp_clients(
    port: Optional[int],
    remote_host: Optional[str] = None,
    timeout: float = 1.5,
) -> int:
    """Fallback viewer count via ``/proc/net/tcp`` (local or over SSH)."""
    if port is None:
        return 0
    try:
        port_num = int(port)
    except (TypeError, ValueError):
        return 0
    if port_num <= 0:
        return 0

    if _is_remote_host(remote_host):
        try:
            cmd = [
                "ssh",
                "-o", f"ConnectTimeout={max(1, int(timeout))}",
                "-o", "BatchMode=yes",
                *_ssh_mux_opts(),
                str(remote_host),
                "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null || true",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if res.returncode == 0 and res.stdout:
                return _count_established_tcp_from_proc(res.stdout, port_num)
        except Exception:
            return 0
        return 0

    total = 0
    for proc_path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            content = Path(proc_path).read_text(encoding="utf-8")
            total += _count_established_tcp_from_proc(content, port_num)
        except OSError:
            continue
    return total


def count_wayvnc_clients(
    ctl_sock: Optional[str] = None,
    port: Optional[int] = None,
    remote_host: Optional[str] = None,
    timeout: float = 1.5,
) -> int:
    """Query live connected VNC clients via ``wayvncctl client-list`` with ``/proc/net/tcp`` fallback."""
    remote = str(remote_host) if _is_remote_host(remote_host) else None
    if ctl_sock:
        try:
            if remote:
                remote_cmd = f"wayvncctl -S {shlex.quote(str(ctl_sock))} client-list"
                cmd = [
                    "ssh",
                    "-o", f"ConnectTimeout={max(1, int(timeout))}",
                    "-o", "BatchMode=yes",
                    *_ssh_mux_opts(),
                    remote,
                    remote_cmd,
                ]
            else:
                cmd = ["wayvncctl", "-S", str(ctl_sock), "client-list"]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if res.returncode == 0:
                parsed = _parse_wayvnc_client_list(res.stdout)
                if parsed is not None:
                    return parsed
        except Exception:
            pass

    return _count_tcp_clients(port=port, remote_host=remote, timeout=timeout)


def set_wayvnc_fps(
    ctl_sock: Optional[str],
    fps: int,
    remote_host: Optional[str] = None,
    timeout: float = 1.5,
) -> bool:
    """Apply FPS cap via ``wayvncctl -S <ctl> set-fps <fps>``.

    Never calls ``wayvncctl detach`` (wayvnc 0.10.2 exits on detach).
    """
    if not ctl_sock or int(fps) <= 0:
        return False
    target_fps = str(int(fps))
    remote = str(remote_host) if _is_remote_host(remote_host) else None
    try:
        if remote:
            remote_cmd = f"wayvncctl -S {shlex.quote(str(ctl_sock))} set-fps {target_fps}"
            cmd = [
                "ssh",
                "-o", f"ConnectTimeout={max(1, int(timeout))}",
                "-o", "BatchMode=yes",
                *_ssh_mux_opts(),
                remote,
                remote_cmd,
            ]
        else:
            cmd = ["wayvncctl", "-S", str(ctl_sock), "set-fps", target_fps]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode == 0
    except Exception:
        return False


def _throttle_surfaces(
    slot: Optional[int],
    throttled: bool,
    remote_host: Optional[str] = None,
) -> bool:
    """Best-effort deck surface throttling via ``surface_manager.throttle_slot``."""
    if slot is None:
        return False
    try:
        import surface_manager
    except ImportError:
        try:
            atop_dir = str(Path(__file__).resolve().parent)
            if atop_dir not in sys.path:
                sys.path.insert(0, atop_dir)
            import surface_manager
        except ImportError:
            return False

    try:
        fn = surface_manager.throttle_slot
        if _is_remote_host(remote_host):
            try:
                return bool(fn(slot=slot, throttled=throttled, remote_host=remote_host))
            except TypeError:
                return False
        return bool(fn(slot=slot, throttled=throttled))
    except Exception:
        return False


def _refresh_thumbnail(
    slot: Optional[int],
    niri_socket: Optional[str] = None,
    remote_host: Optional[str] = None,
) -> bool:
    """Best-effort thumbnail refresh before freezing an unviewed slot."""
    if slot is None or _is_remote_host(remote_host):
        return False
    try:
        import head_card_surface
        fn = getattr(head_card_surface, "refresh_slot_thumbnail", None)
        if callable(fn):
            return bool(fn(slot, niri_socket=niri_socket))
    except Exception:
        pass
    return False


def _park_outputs(
    niri_socket: Optional[str],
    slot: Optional[int],
    park: bool,
    remote_host: Optional[str] = None,
) -> bool:
    """Best-effort output power-off/on via ``niri msg`` when freezing/unfreezing."""
    if not niri_socket:
        return False
    action = "power-off-monitors" if park else "power-on-monitors"
    try:
        if _is_remote_host(remote_host):
            remote_cmd = f"NIRI_SOCKET={shlex.quote(str(niri_socket))} niri msg action {action}"
            cmd = [
                "ssh",
                "-o", "ConnectTimeout=3",
                "-o", "BatchMode=yes",
                *_ssh_mux_opts(),
                str(remote_host),
                remote_cmd,
            ]
        else:
            env = dict(os.environ)
            env["NIRI_SOCKET"] = str(niri_socket)
            res = subprocess.run(
                ["niri", "msg", "action", action],
                env=env,
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            return res.returncode == 0
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0)
        return res.returncode == 0
    except Exception:
        return False


def _freeze_or_stop_wayvnc(
    pid: Optional[int] = None,
    remote_host: Optional[str] = None,
) -> bool:
    """Stop idle wayvnc process cleanly via SIGTERM (never ``wayvncctl detach``)."""
    if pid is None:
        return False
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False

    if _is_remote_host(remote_host):
        try:
            cmd = [
                "ssh",
                "-o", "ConnectTimeout=3",
                "-o", "BatchMode=yes",
                *_ssh_mux_opts(),
                str(remote_host),
                f"kill -TERM {pid_int} 2>/dev/null || true",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0)
            return res.returncode == 0
        except Exception:
            return False

    try:
        os.kill(pid_int, signal.SIGTERM)
        return True
    except OSError:
        return False


def reconcile_session(
    name: str,
    slot: Optional[int] = None,
    host: str = "local",
    ctl_sock: Optional[str] = None,
    port: Optional[int] = None,
    transport: Optional[str] = None,
    visible: bool = True,
    viewer_count: Optional[int] = None,
    unviewed_since: Optional[float] = None,
    now: Optional[float] = None,
    on_battery: Optional[bool] = None,
    prev_state: Optional[str] = None,
    pid: Optional[int] = None,
    niri_socket: Optional[str] = None,
    apply_actions: bool = True,
) -> Dict[str, Any]:
    """Evaluate and optionally apply the 3-state throttling machine for one session.

    Returns a session status dict matching the ``pixos-atop-view-status.json`` schema.
    """
    cur_ts = time.time() if now is None else float(now)
    remote_host = host if _is_remote_host(host) else None
    resolved_transport = transport or ("local" if remote_host is None else "ssh")
    if resolved_transport not in VALID_TRANSPORTS:
        resolved_transport = "ssh" if remote_host else "local"

    viewers = (
        count_wayvnc_clients(ctl_sock=ctl_sock, port=port, remote_host=remote_host)
        if viewer_count is None
        else max(0, int(viewer_count))
    )
    agent_hold = has_agent_hold(slot)
    focus_grace, freeze_horizon = get_grace_timers(on_battery=on_battery)

    if viewers > 0 and visible:
        view_state = "viewed"
        fps = VIEWED_FPS
        throttled = False
        grace_remaining_s = 0.0
    else:
        since = cur_ts if unviewed_since is None else float(unviewed_since)
        elapsed = max(0.0, cur_ts - since)
        if elapsed < focus_grace:
            view_state = "viewed"
            fps = VIEWED_FPS
            throttled = False
            grace_remaining_s = round(focus_grace - elapsed, 3)
        elif elapsed >= freeze_horizon and not agent_hold:
            view_state = "unviewed-frozen"
            fps = FROZEN_FPS
            throttled = True
            grace_remaining_s = 0.0
        else:
            view_state = "unviewed-slow"
            fps = LOCAL_SLOW_FPS if remote_host is None else REMOTE_SLOW_FPS
            throttled = True
            grace_remaining_s = round(max(0.0, freeze_horizon - elapsed), 3)

    if apply_actions:
        if view_state == "viewed":
            if prev_state == "unviewed-frozen":
                _park_outputs(niri_socket, slot, park=False, remote_host=remote_host)
            if prev_state != "viewed":
                _throttle_surfaces(slot, throttled=False, remote_host=remote_host)
                if ctl_sock:
                    set_wayvnc_fps(ctl_sock, VIEWED_FPS, remote_host=remote_host)
        elif view_state == "unviewed-slow":
            if prev_state == "unviewed-frozen":
                _park_outputs(niri_socket, slot, park=False, remote_host=remote_host)
            if prev_state != "unviewed-slow":
                if ctl_sock:
                    set_wayvnc_fps(ctl_sock, fps, remote_host=remote_host)
                _throttle_surfaces(slot, throttled=True, remote_host=remote_host)
        elif view_state == "unviewed-frozen":
            if prev_state != "unviewed-frozen":
                _refresh_thumbnail(slot, niri_socket=niri_socket, remote_host=remote_host)
                _park_outputs(niri_socket, slot, park=True, remote_host=remote_host)
                _throttle_surfaces(slot, throttled=True, remote_host=remote_host)
                _freeze_or_stop_wayvnc(pid=pid, remote_host=remote_host)

    return {
        "name": str(name),
        "slot": int(slot) if slot is not None else None,
        "host": str(host or "local"),
        "view_state": view_state,
        "viewer_count": int(viewers),
        "fps": int(fps),
        "transport": resolved_transport,
        "throttled": bool(throttled),
        "agent_hold": bool(agent_hold),
        "grace_remaining_s": float(grace_remaining_s),
    }


def _scan_local_wayvnc_procs() -> List[Dict[str, Any]]:
    """Scan ``/proc`` for local ``wayvnc`` processes and their zombie/cmdline state."""
    found: List[Dict[str, Any]] = []
    my_pid = os.getpid()
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return found

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            cmdline_raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            if not cmdline_raw:
                continue
            argv = [arg for arg in cmdline_raw.decode("utf-8", errors="ignore").split("\x00") if arg]
            if not argv or Path(argv[0]).name != "wayvnc":
                continue

            ctl_sock = None
            port = None
            for idx, arg in enumerate(argv):
                if arg in ("-S", "--socket") and idx + 1 < len(argv):
                    ctl_sock = argv[idx + 1]
                elif arg.startswith("--socket="):
                    ctl_sock = arg.split("=", 1)[1]
                elif arg.isdigit():
                    port = int(arg)

            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            proc_state = stat_text[rparen + 2 : rparen + 3] if rparen != -1 else "?"

            found.append({
                "pid": pid,
                "ctl_sock": ctl_sock,
                "port": port,
                "slot": None,
                "host": "local",
                "is_zombie": proc_state == "Z",
            })
        except OSError:
            continue
    return found


def reap_idle_wayvnc(
    candidates: Optional[Sequence[Dict[str, Any]]] = None,
    max_idle_s: Optional[float] = None,
    on_battery: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """Reap zombie or unviewed idle wayvnc processes without active agent leases.

    Returns a list of dicts describing reaped processes: ``{"pid": int, "reason": str, "slot": int|None}``.
    """
    _, freeze_horizon = get_grace_timers(on_battery=on_battery)
    threshold = freeze_horizon if max_idle_s is None else float(max_idle_s)
    items = list(candidates) if candidates is not None else _scan_local_wayvnc_procs()
    reaped: List[Dict[str, Any]] = []

    for item in items:
        pid = item.get("pid")
        if pid is None:
            continue
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            continue
        if pid_int <= 0:
            continue

        slot = item.get("slot")
        host = item.get("host") or "local"
        remote_host = host if _is_remote_host(host) else None
        is_zombie = bool(item.get("is_zombie", False))

        if is_zombie:
            try:
                os.waitpid(pid_int, os.WNOHANG)
            except OSError:
                pass
            reaped.append({"pid": pid_int, "reason": "zombie", "slot": slot})
            continue

        if has_agent_hold(slot):
            continue

        viewers = item.get("viewer_count")
        if viewers is None:
            viewers = count_wayvnc_clients(
                ctl_sock=item.get("ctl_sock"),
                port=item.get("port"),
                remote_host=remote_host,
            )
        if int(viewers) > 0:
            continue

        idle_s = item.get("idle_s")
        if idle_s is not None and float(idle_s) < threshold:
            continue

        if _freeze_or_stop_wayvnc(pid=pid_int, remote_host=remote_host):
            reaped.append({"pid": pid_int, "reason": "idle", "slot": slot})

    return reaped


def _normalize_session_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    view_state = str(entry.get("view_state") or "viewed")
    if view_state not in VALID_VIEW_STATES:
        view_state = "viewed"
    transport = str(entry.get("transport") or "local").strip().lower()
    if transport == "tailnet":
        transport = "tailscale"
    elif transport == "tunnel":
        transport = "ssh"
    if transport not in VALID_TRANSPORTS:
        transport = "local"
    slot_val = entry.get("slot")
    out: Dict[str, Any] = {
        "name": str(entry.get("name") or ""),
        "slot": int(slot_val) if slot_val is not None else None,
        "host": str(entry.get("host") or "local"),
        "view_state": view_state,
        "viewer_count": int(entry.get("viewer_count") or 0),
        "fps": int(entry.get("fps") or 0),
        "transport": transport,
        "throttled": bool(entry.get("throttled", False)),
        "agent_hold": bool(entry.get("agent_hold", False)),
        "grace_remaining_s": float(entry.get("grace_remaining_s") or 0.0),
    }
    if entry.get("source"):
        out["source"] = str(entry["source"])
    if entry.get("watcher_pid") is not None:
        try:
            wpid = int(entry["watcher_pid"])
            if wpid > 0:
                out["watcher_pid"] = wpid
        except (TypeError, ValueError):
            pass
    return out


@contextmanager
def _status_file_lock(target: Path) -> Iterator[None]:
    """Acquire an advisory flock on ``<target>.lock`` for safe multi-writer updates."""
    lock_path = target.parent / f".{target.name}.lock"
    fh = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+", encoding="utf-8")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    except OSError:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
            fh = None
    try:
        yield
    finally:
        if fh is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass


def _is_pid_live(pid: Optional[int]) -> bool:
    if pid is None:
        return True
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    try:
        os.kill(pid_int, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _session_matches(
    entry: Dict[str, Any],
    *,
    name: Optional[str] = None,
    slot: Optional[int] = None,
    host: Optional[str] = None,
) -> bool:
    e_name = str(entry.get("name") or "")
    e_slot = entry.get("slot")
    e_host = str(entry.get("host") or "local")
    if name and e_name and e_name == str(name):
        return True
    if slot is not None and e_slot is not None:
        try:
            if int(e_slot) == int(slot) and e_host == str(host or "local"):
                return True
        except (TypeError, ValueError):
            pass
    return False


def _write_view_status_unlocked(
    sessions: Sequence[Dict[str, Any]],
    updated_ts: Optional[float] = None,
    path: Optional[Path] = None,
) -> Tuple[Path, Dict[str, Any]]:
    target = Path(path) if path is not None else get_status_file_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_ts": float(time.time() if updated_ts is None else updated_ts),
        "sessions": [_normalize_session_entry(s) for s in sessions],
    }
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=".pixos-atop-view-status-",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh, indent=2, sort_keys=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    return target, payload


def write_view_status(
    sessions: Sequence[Dict[str, Any]],
    updated_ts: Optional[float] = None,
    path: Optional[Path] = None,
) -> Path:
    """Atomically write ``pixos-atop-view-status.json`` with the exact schema."""
    target = Path(path) if path is not None else get_status_file_path()
    with _status_file_lock(target):
        written, _ = _write_view_status_unlocked(sessions, updated_ts=updated_ts, path=target)
        return written


def read_view_status(path: Optional[Path] = None) -> Dict[str, Any]:
    """Read ``pixos-atop-view-status.json``, returning empty defaults if missing/corrupt."""
    target = Path(path) if path is not None else get_status_file_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"updated_ts": 0.0, "sessions": []}
        raw_sessions = data.get("sessions")
        if not isinstance(raw_sessions, list):
            raw_sessions = []
        return {
            "updated_ts": float(data.get("updated_ts") or 0.0),
            "sessions": [_normalize_session_entry(s) for s in raw_sessions if isinstance(s, dict)],
        }
    except (OSError, ValueError, TypeError):
        return {"updated_ts": 0.0, "sessions": []}


def upsert_view_status_session(
    entry: Dict[str, Any],
    *,
    updated_ts: Optional[float] = None,
    path: Optional[Path] = None,
) -> Path:
    """Flock-guarded upsert of one session entry without clobbering peer writers."""
    target = Path(path) if path is not None else get_status_file_path()
    norm = _normalize_session_entry(entry)
    with _status_file_lock(target):
        existing = read_view_status(path=target)
        kept: List[Dict[str, Any]] = []
        replaced = False
        for item in existing.get("sessions", []):
            wpid = item.get("watcher_pid")
            if wpid is not None and not _is_pid_live(wpid):
                continue
            if _session_matches(item, name=norm["name"], slot=norm["slot"], host=norm["host"]):
                if not replaced:
                    kept.append(norm)
                    replaced = True
                continue
            kept.append(item)
        if not replaced:
            kept.append(norm)
        written, _ = _write_view_status_unlocked(kept, updated_ts=updated_ts, path=target)
        return written


def remove_view_status_session(
    *,
    name: Optional[str] = None,
    slot: Optional[int] = None,
    host: Optional[str] = None,
    updated_ts: Optional[float] = None,
    path: Optional[Path] = None,
) -> Path:
    """Flock-guarded removal of one session entry without clobbering peer writers."""
    target = Path(path) if path is not None else get_status_file_path()
    with _status_file_lock(target):
        existing = read_view_status(path=target)
        kept: List[Dict[str, Any]] = []
        for item in existing.get("sessions", []):
            wpid = item.get("watcher_pid")
            if wpid is not None and not _is_pid_live(wpid):
                continue
            if _session_matches(item, name=name, slot=slot, host=host):
                continue
            kept.append(item)
        written, _ = _write_view_status_unlocked(kept, updated_ts=updated_ts, path=target)
        return written


def merge_view_status_sessions(
    sessions: Sequence[Dict[str, Any]],
    *,
    preserve_sources: Sequence[str] = ("nori-view",),
    updated_ts: Optional[float] = None,
    path: Optional[Path] = None,
    prune_stale_s: float = 120.0,
) -> Dict[str, Any]:
    """Flock-guarded merge of registry sessions while preserving live peer-source sessions."""
    target = Path(path) if path is not None else get_status_file_path()
    now_ts = float(time.time() if updated_ts is None else updated_ts)
    preserve_set = set(preserve_sources)
    incoming = [_normalize_session_entry(s) for s in sessions]
    with _status_file_lock(target):
        existing = read_view_status(path=target)
        existing_age = max(0.0, now_ts - float(existing.get("updated_ts") or 0.0))
        merged: List[Dict[str, Any]] = list(incoming)
        for item in existing.get("sessions", []):
            src = item.get("source")
            if src not in preserve_set:
                continue
            wpid = item.get("watcher_pid")
            if wpid is not None:
                if not _is_pid_live(wpid):
                    continue
            elif existing_age > prune_stale_s:
                continue
            if any(
                _session_matches(inc, name=item.get("name"), slot=item.get("slot"), host=item.get("host"))
                for inc in incoming
            ):
                continue
            merged.append(item)
        _, payload = _write_view_status_unlocked(merged, updated_ts=now_ts, path=target)
        return payload
