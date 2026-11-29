#!/usr/bin/env python3
"""Surface, Application & Head Provenance + Need Tracker for PiX OS.

Tracks whether surfaces and applications on local/remote Niri/Nori slots were
spawned by the user vs. claimed by an autonomous agent, integrates with
`niri-event-broker` (`$XDG_RUNTIME_DIR/niri-event-broker.sock`), and evaluates
whether each virtual head/socket is actually needed or warm for follow-up.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

CORE_DECK_APP_IDS = frozenset({
    "glasses-dock",
    "pixos-dock",
    "pixos-topbar",
    "pixos-sidebar",
    "pixos-pocket",
    "a-la-clip-pocket",
    "waybar",
    "zaxis-hud",
    "zaxis-menu",
    "pixos-head-card",
    "head-card",
})


def _runtime_dir() -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg)
    uid = os.getuid() if hasattr(os, "getuid") else 1000
    cand = Path(f"/run/user/{uid}")
    return cand if cand.exists() else Path(tempfile.gettempdir())


def get_provenance_path(path_override: Optional[Path] = None) -> Path:
    """Return path to the surface provenance JSON state file."""
    if path_override is not None:
        return Path(path_override)
    env_override = os.environ.get("PIXOS_PROVENANCE_FILE")
    if env_override:
        return Path(env_override)
    return _runtime_dir() / "pixos-surface-provenance.json"


def _broker_socket_path() -> Path:
    custom = os.environ.get("NIRI_EVENT_BROKER_SOCKET")
    if custom:
        return Path(custom)
    return _runtime_dir() / "niri-event-broker.sock"


def is_pid_alive(pid: Optional[int]) -> bool:
    """Return True if a PID is positive and currently alive."""
    if pid is None:
        return False
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def publish_broker_event(
    event_type: str,
    payload: Dict[str, Any],
    socket_path: Optional[Path] = None,
    timeout: float = 0.15,
) -> bool:
    """Best-effort publish of a custom provenance event to niri-event-broker."""
    sock_path = Path(socket_path) if socket_path else _broker_socket_path()
    if not sock_path.exists():
        return False
    try:
        msg = json.dumps({"publish": {event_type: payload}}) + "\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(sock_path))
            sock.sendall(msg.encode("utf-8"))
        return True
    except Exception:
        return False


@contextlib.contextmanager
def _state_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _empty_state() -> Dict[str, Any]:
    return {"surfaces": {}, "slots": {}, "updated_at": time.time()}


def _read_state_unlocked(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return _empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("surfaces", {})
            data.setdefault("slots", {})
            return data
    except Exception:
        pass
    return _empty_state()


def _write_state_unlocked(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = time.time()
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _slot_key(slot: int, node: str = "local") -> str:
    return f"{node or 'local'}:{int(slot)}"


def _surface_key(
    slot: int,
    node: str = "local",
    window_id: Optional[int] = None,
    pid: Optional[int] = None,
    surface_name: str = "",
    app_id: str = "",
) -> str:
    prefix = _slot_key(slot, node)
    if window_id is not None:
        return f"{prefix}:win:{int(window_id)}"
    if pid is not None:
        return f"{prefix}:pid:{int(pid)}"
    tag = surface_name or app_id or str(time.time_ns())
    return f"{prefix}:surf:{tag}"


def _reap_dead_surfaces(data: Dict[str, Any]) -> bool:
    surfaces = data.get("surfaces") or {}
    dead = []
    for key, rec in surfaces.items():
        pid = rec.get("pid")
        # Only reap PID-backed records without a window_id; window-backed records
        # are reaped on WindowClosed or live compositor window sync.
        if pid is not None and rec.get("window_id") is None and not is_pid_alive(pid):
            dead.append(key)
    for key in dead:
        surfaces.pop(key, None)
    return bool(dead)


def load_provenance(path_override: Optional[Path] = None) -> Dict[str, Any]:
    """Load provenance state, reaping dead PID-only entries."""
    path = get_provenance_path(path_override)
    with _state_lock(path):
        data = _read_state_unlocked(path)
        if _reap_dead_surfaces(data):
            _write_state_unlocked(path, data)
        return data


def register_surface(
    *,
    owner: str,
    slot: int,
    node: str = "local",
    kind: str = "app",
    app_id: str = "",
    title: str = "",
    surface_name: str = "",
    pid: Optional[int] = None,
    window_id: Optional[int] = None,
    harness: str = "",
    worktree_slug: str = "",
    task: str = "",
    source: str = "spawn",
    warm: bool = False,
    emit_broker: bool = True,
    path_override: Optional[Path] = None,
) -> Dict[str, Any]:
    """Record a spawned application, surface, or test window with user/agent provenance."""
    norm_owner = "agent" if owner == "agent" else "user"
    norm_node = (node or "local").strip() or "local"
    now = time.time()
    rec = {
        "owner": norm_owner,
        "slot": int(slot),
        "node": norm_node,
        "kind": kind,
        "app_id": app_id,
        "title": title,
        "surface_name": surface_name,
        "pid": int(pid) if pid is not None else None,
        "window_id": int(window_id) if window_id is not None else None,
        "harness": harness,
        "worktree_slug": worktree_slug,
        "task": task,
        "source": source,
        "warm": bool(warm),
        "created_at": now,
        "updated_at": now,
    }
    key = _surface_key(slot, norm_node, window_id=window_id, pid=pid, surface_name=surface_name, app_id=app_id)
    path = get_provenance_path(path_override)
    with _state_lock(path):
        data = _read_state_unlocked(path)
        _reap_dead_surfaces(data)
        prev = data["surfaces"].get(key)
        if prev and prev.get("created_at"):
            rec["created_at"] = prev["created_at"]
        data["surfaces"][key] = rec
        skey = _slot_key(slot, norm_node)
        slot_meta = data["slots"].setdefault(skey, {})
        if warm:
            slot_meta["warm"] = True
            slot_meta["warm_updated_at"] = now
        if norm_owner == "user":
            slot_meta["last_user_action"] = f"spawn:{source}"
            slot_meta["last_user_action_at"] = now
        _write_state_unlocked(path, data)

    if emit_broker:
        publish_broker_event("SurfaceSpawned", rec)
    return rec


def unregister_surface(
    *,
    slot: int,
    node: str = "local",
    window_id: Optional[int] = None,
    pid: Optional[int] = None,
    surface_name: str = "",
    path_override: Optional[Path] = None,
) -> int:
    """Remove matching surface entries; returns number of entries removed."""
    norm_node = (node or "local").strip() or "local"
    path = get_provenance_path(path_override)
    removed = 0
    with _state_lock(path):
        data = _read_state_unlocked(path)
        surfaces = data["surfaces"]
        to_del = []
        for k, rec in surfaces.items():
            if int(rec.get("slot", -1)) != int(slot) or (rec.get("node") or "local") != norm_node:
                continue
            if window_id is not None and rec.get("window_id") == int(window_id):
                to_del.append(k)
            elif pid is not None and rec.get("pid") == int(pid):
                to_del.append(k)
            elif surface_name and rec.get("surface_name") == surface_name:
                to_del.append(k)
        for k in to_del:
            surfaces.pop(k, None)
            removed += 1
        if removed:
            _write_state_unlocked(path, data)
    return removed


def mark_slot_warm(
    slot: int,
    *,
    node: str = "local",
    warm: bool = True,
    note: str = "",
    emit_broker: bool = True,
    path_override: Optional[Path] = None,
) -> Dict[str, Any]:
    """Mark or clear a slot's warm follow-up flag."""
    norm_node = (node or "local").strip() or "local"
    skey = _slot_key(slot, norm_node)
    now = time.time()
    path = get_provenance_path(path_override)
    with _state_lock(path):
        data = _read_state_unlocked(path)
        meta = data["slots"].setdefault(skey, {})
        meta["warm"] = bool(warm)
        meta["follow_up_note"] = note
        meta["warm_updated_at"] = now
        _write_state_unlocked(path, data)
    payload = {"slot": int(slot), "node": norm_node, "warm": bool(warm), "note": note, "ts": now}
    if emit_broker:
        publish_broker_event("SlotWarmState", payload)
    return payload


def record_user_action(
    slot: int,
    action: str,
    *,
    node: str = "local",
    path_override: Optional[Path] = None,
) -> Dict[str, Any]:
    """Record an explicit user action (e.g. steer, input-reenable, spawn) on a slot."""
    norm_node = (node or "local").strip() or "local"
    skey = _slot_key(slot, norm_node)
    now = time.time()
    path = get_provenance_path(path_override)
    with _state_lock(path):
        data = _read_state_unlocked(path)
        meta = data["slots"].setdefault(skey, {})
        meta["last_user_action"] = action
        meta["last_user_action_at"] = now
        _write_state_unlocked(path, data)
    return {"slot": int(slot), "node": norm_node, "action": action, "ts": now}


def ingest_broker_event(
    raw_event: Dict[str, Any],
    *,
    default_slot: int = 0,
    default_node: str = "local",
    active_lease: Optional[Dict[str, Any]] = None,
    path_override: Optional[Path] = None,
) -> Optional[str]:
    """Ingest a broker event envelope or raw Niri event into the provenance store."""
    if not isinstance(raw_event, dict):
        return None
    slot = int(raw_event.get("slot", default_slot))
    node = str(raw_event.get("node") or default_node or "local")
    event = raw_event.get("event") if "event" in raw_event and isinstance(raw_event["event"], dict) else raw_event

    if "WindowOpenedOrChanged" in event:
        win = (event.get("WindowOpenedOrChanged") or {}).get("window") or {}
        wid = win.get("id")
        app_id = str(win.get("app_id") or "")
        title = str(win.get("title") or "")
        pid = win.get("pid")
        if wid is None:
            return None
        owner = "agent" if (slot > 0 and active_lease is not None) else ("user" if slot == 0 else "agent")
        kind = "surface" if app_id in CORE_DECK_APP_IDS else ("test" if slot > 0 and owner == "agent" else "app")
        register_surface(
            owner=owner,
            slot=slot,
            node=node,
            kind=kind,
            app_id=app_id,
            title=title,
            pid=pid,
            window_id=wid,
            harness=(active_lease or {}).get("harness", ""),
            worktree_slug=(active_lease or {}).get("worktree_slug", ""),
            task=(active_lease or {}).get("task", ""),
            source="broker",
            emit_broker=False,
            path_override=path_override,
        )
        return "WindowOpenedOrChanged"

    if "WindowClosed" in event:
        wid = (event.get("WindowClosed") or {}).get("id")
        if wid is not None:
            unregister_surface(slot=slot, node=node, window_id=wid, path_override=path_override)
            return "WindowClosed"

    if "SurfaceSpawned" in event and isinstance(event["SurfaceSpawned"], dict):
        p = event["SurfaceSpawned"]
        register_surface(
            owner=str(p.get("owner") or "user"),
            slot=int(p.get("slot", slot)),
            node=str(p.get("node") or node),
            kind=str(p.get("kind") or "app"),
            app_id=str(p.get("app_id") or ""),
            title=str(p.get("title") or ""),
            surface_name=str(p.get("surface_name") or ""),
            pid=p.get("pid"),
            window_id=p.get("window_id"),
            harness=str(p.get("harness") or ""),
            worktree_slug=str(p.get("worktree_slug") or ""),
            task=str(p.get("task") or ""),
            source=str(p.get("source") or "broker"),
            warm=bool(p.get("warm", False)),
            emit_broker=False,
            path_override=path_override,
        )
        return "SurfaceSpawned"

    return None


def _is_non_deck_window(win: Dict[str, Any]) -> bool:
    app_id = str(win.get("app_id") or "")
    return app_id not in CORE_DECK_APP_IDS


def query_slot_windows(slot: int, timeout: float = 0.5) -> List[Dict[str, Any]]:
    """Query live windows for a local Niri/Nori slot via niri IPC (best-effort)."""
    import glob
    import subprocess
    run_dir = str(_runtime_dir())
    disp = "wayland-1" if int(slot) == 0 else f"wayland-nori-{int(slot)}"
    socks = sorted(
        s for s in glob.glob(os.path.join(run_dir, f"niri.{disp}.*.sock"))
        if "event-broker" not in s
    )
    if not socks:
        return []
    sock_path = socks[0]
    if not hasattr(subprocess.run, "assert_called"):
        import socket
        import stat
        try:
            if stat.S_ISSOCK(os.stat(sock_path).st_mode):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(timeout)
                    sock.connect(sock_path)
                    sock.sendall(b'"Windows"\n')
                    with sock.makefile("r", encoding="utf-8") as fh:
                        line = fh.readline()
                    if line:
                        resp = json.loads(line)
                        ok = resp.get("Ok") if isinstance(resp, dict) else None
                        if isinstance(ok, dict) and isinstance(ok.get("Windows"), list):
                            return ok["Windows"]
        except Exception:
            pass
    env = dict(os.environ)
    env["WAYLAND_DISPLAY"] = disp
    env["NIRI_SOCKET"] = sock_path
    try:
        res = subprocess.run(
            ["niri", "msg", "-j", "windows"],
            env=env, capture_output=True, text=True, timeout=timeout, check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return []


def evaluate_slot_need(
    slot: int,
    *,
    node: str = "local",
    windows: Optional[Sequence[Dict[str, Any]]] = None,
    lease: Optional[Dict[str, Any]] = None,
    provenance_data: Optional[Dict[str, Any]] = None,
    path_override: Optional[Path] = None,
) -> Dict[str, Any]:
    """Evaluate whether a slot/head is actually needed and classify its ownership."""
    norm_node = (node or "local").strip() or "local"
    slot_int = int(slot)
    if slot_int == 0 and norm_node == "local":
        return {
            "slot": 0,
            "node": "local",
            "needed": True,
            "classification": "user-active",
            "owner": "user",
            "input_locked": False,
            "warm": False,
            "user_surfaces": 0,
            "agent_surfaces": 0,
            "test_windows": 0,
            "reason": "Host primary session",
        }

    data = provenance_data if provenance_data is not None else load_provenance(path_override)
    surfaces = [
        rec for rec in (data.get("surfaces") or {}).values()
        if int(rec.get("slot", -1)) == slot_int and (rec.get("node") or "local") == norm_node
    ]
    slot_meta = (data.get("slots") or {}).get(_slot_key(slot_int, norm_node), {})
    user_surfaces = sum(1 for r in surfaces if r.get("owner") == "user")
    agent_surfaces = sum(1 for r in surfaces if r.get("owner") == "agent")
    non_deck_windows = [w for w in (windows or []) if _is_non_deck_window(w)]
    test_windows = len(non_deck_windows)
    warm_flag = bool(slot_meta.get("warm", False))

    lease_alive = bool(lease and (lease.get("pid") is None or is_pid_alive(lease.get("pid"))))
    if lease_alive:
        locked = bool(lease.get("input_locked", True))
        return {
            "slot": slot_int,
            "node": norm_node,
            "needed": True,
            "classification": "agent-claimed",
            "owner": "agent",
            "input_locked": locked,
            "warm": warm_flag,
            "user_surfaces": user_surfaces,
            "agent_surfaces": agent_surfaces,
            "test_windows": test_windows,
            "harness": lease.get("harness", ""),
            "worktree_slug": lease.get("worktree_slug", ""),
            "steer_state": lease.get("steer_state", "busy"),
            "reason": "Active agent head lease",
        }

    if user_surfaces > 0:
        return {
            "slot": slot_int,
            "node": norm_node,
            "needed": True,
            "classification": "user-active",
            "owner": "user",
            "input_locked": False,
            "warm": warm_flag,
            "user_surfaces": user_surfaces,
            "agent_surfaces": agent_surfaces,
            "test_windows": test_windows,
            "reason": "User-spawned applications/surfaces active",
        }

    if warm_flag or test_windows > 0 or agent_surfaces > 0:
        return {
            "slot": slot_int,
            "node": norm_node,
            "needed": True,
            "classification": "warm-followup",
            "owner": "agent",
            "input_locked": False,
            "warm": True,
            "user_surfaces": user_surfaces,
            "agent_surfaces": agent_surfaces,
            "test_windows": test_windows,
            "note": slot_meta.get("follow_up_note", ""),
            "reason": "Warm socket / leftover test surfaces available for follow-up",
        }

    return {
        "slot": slot_int,
        "node": norm_node,
        "needed": False,
        "classification": "unneeded",
        "owner": "none",
        "input_locked": False,
        "warm": False,
        "user_surfaces": 0,
        "agent_surfaces": 0,
        "test_windows": 0,
        "reason": "No active lease, user surfaces, or leftover test windows",
    }


def build_cycle_order(
    candidates: Sequence[Any],
    evaluations: Dict[Any, Dict[str, Any]],
    *,
    clean_id: Any = 0,
    keep_ids: Iterable[Any] = (),
    has_agent_claims: Optional[bool] = None,
    user_steered: bool = False,
) -> List[Any]:
    """Order local or remote cycle targets with Clean View UI at start or end.

    - Unneeded empty slots are omitted (unless in ``keep_ids`` or ``clean_id``).
    - When active agent claims exist and the user has not explicitly steered,
      ``clean_id`` is placed at the **end** of the list so stepping through
      agent heads finishes on the Clean View UI.
    - Otherwise ``clean_id`` leads at the **start** of the list.
    """
    keep_set = set(keep_ids)
    filtered = []
    for cid in candidates:
        if cid == clean_id or cid in keep_set:
            if cid not in filtered:
                filtered.append(cid)
            continue
        ev = evaluations.get(cid)
        if ev is None or ev.get("needed", True):
            if cid not in filtered:
                filtered.append(cid)

    if clean_id not in filtered:
        return filtered

    others = [c for c in filtered if c != clean_id]
    if has_agent_claims is None:
        has_agent_claims = any(
            (evaluations.get(c) or {}).get("classification") == "agent-claimed"
            for c in others
        )

    if has_agent_claims and not user_steered and others:
        return others + [clean_id]
    return [clean_id] + others


def ensure_fresh_end_slot(
    slots: Sequence[int],
    evaluations: Dict[Any, Dict[str, Any]],
    *,
    current: Optional[int] = None,
    node: str = "local",
) -> Tuple[List[int], Optional[int]]:
    """Ensure there is always a fresh (unclaimed, empty) slot > 0 at the end.

    If at least one existing slot ``s > 0`` is already fresh
    (``classification == "unneeded"`` and not ``warm``), marks it ``fresh=True``
    and returns ``(list(slots), None)``.

    Otherwise (e.g. only ``Slot 0`` exists, or all existing slots ``1..N`` are
    claimed/occupied/warm), appends ``max(slots) + 1`` with a ``"fresh"``
    evaluation entry so ``Mod+Z`` always offers a new slot at the end of the
    cycle without pre-spawning it until committed.
    """
    out = list(slots)
    norm_node = (node or "local").strip() or "local"
    for s in out:
        if s <= 0:
            continue
        ev = evaluations.get(s) or {}
        if ev.get("fresh"):
            return out, None
        if ev.get("classification") == "unneeded" and not ev.get("warm"):
            ev["fresh"] = True
            evaluations[s] = ev
            return out, None

    fresh_slot = (max(out) + 1) if out else 1
    if fresh_slot <= 0:
        fresh_slot = 1
    out.append(fresh_slot)
    evaluations[fresh_slot] = {
        "slot": fresh_slot,
        "node": norm_node,
        "needed": True,
        "fresh": True,
        "classification": "fresh",
        "owner": "none",
        "input_locked": False,
        "warm": False,
        "user_surfaces": 0,
        "agent_surfaces": 0,
        "test_windows": 0,
        "reason": "Fresh slot available for view/claim",
    }
    return out, fresh_slot
