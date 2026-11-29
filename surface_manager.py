#!/usr/bin/env python3
"""
surface_manager.py — PiX OS Surface Provider Interface (SPI) Manager
Validates, syncs, and orchestrates modular desktop surfaces across nori sockets and nodes.
"""

import sys
import os
import time
import json
import argparse
import subprocess
import glob
import shlex
import signal
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple

try:
    import yaml
except ImportError:
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SURFACES_DIR = REPO_ROOT / "desktop" / "surfaces"
SCHEMA_FILE = SURFACES_DIR / "schema.json"
NIRI_CONFIG_DIR = REPO_ROOT / "system" / "configuration" / "config" / "niri"
SURFACES_KDL = NIRI_CONFIG_DIR / "surfaces.kdl"

_CLI_SRC = REPO_ROOT / "cli" / "src"
if str(_CLI_SRC) not in sys.path:
    sys.path.insert(0, str(_CLI_SRC))
try:
    from common.remote_exec import SSH_CONNECT_TIMEOUT, build_proxy_cmd
except ImportError:
    SSH_CONNECT_TIMEOUT = 8
    build_proxy_cmd = None  # type: ignore[assignment]

try:
    from overhead import fmt_cpu, fmt_rss, sample_overhead
except ImportError:
    try:
        from atop.overhead import fmt_cpu, fmt_rss, sample_overhead  # type: ignore
    except ImportError:
        fmt_cpu = fmt_rss = sample_overhead = None  # type: ignore[assignment]

SSH_BASE_OPTS = ["-o", "BatchMode=yes"]


def _canonical_display(disp: str, runtime_dir: Optional[Path] = None) -> str:
    """Resolve PiX head aliases (e.g. wayland-head0 -> wayland-1) via runtime_dir symlinks."""
    if not disp or not disp.startswith("wayland-head"):
        return disp
    try:
        rt = runtime_dir if runtime_dir else Path(
            os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
        link = rt / disp
        if link.is_symlink():
            target = os.path.basename(os.readlink(link).rstrip("/"))
            if target:
                return target
    except Exception:
        pass
    if disp == "wayland-head0":
        return "wayland-1"
    return disp


def _environ_wayland_display(raw_env: bytes) -> Optional[str]:
    """Extract WAYLAND_DISPLAY value from NUL-delimited /proc/<pid>/environ bytes."""
    prefix = b"WAYLAND_DISPLAY="
    for entry in raw_env.split(b"\0"):
        if entry.startswith(prefix):
            return entry[len(prefix):].decode(errors="ignore")
    return None


def _host_display() -> str:
    """Wayland display of the local host head (ambient or wayland-1)."""
    return _canonical_display(os.environ.get("WAYLAND_DISPLAY", "wayland-1")) or "wayland-1"


def _ssh_control_path() -> str:
    """Return ControlPath under ~/.ssh if it exists, else /tmp fallback."""
    ssh_dir = Path.home() / ".ssh"
    if ssh_dir.is_dir():
        return str(ssh_dir / "cm-%r@%h:%p")
    return "/tmp/pixos-ssh-cm-%r@%h:%p"


def _ssh_control_opts() -> List[str]:
    """SSH ControlMaster multiplexing options for Tailnet connection reuse."""
    return [
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=120",
        "-o", f"ControlPath={_ssh_control_path()}",
    ]


def _ssh_run(node: str, remote_cmd: str, timeout: int = 30) -> subprocess.CompletedProcess:
    """Run a shell command on a remote node with fail-fast SSH options."""
    return subprocess.run(
        ["ssh", "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT}",
         *_ssh_control_opts(), *SSH_BASE_OPTS, node, remote_cmd],
        capture_output=True, text=True, timeout=timeout,
    )


def _proxy_cmd(node: str, argv: List[str], timeout: int = 30) -> List[str]:
    """SSH argv that re-runs the `surface` CLI on a remote node."""
    ctrl_opts = _ssh_control_opts()
    if build_proxy_cmd is not None:
        cmd = build_proxy_cmd("surface", node, argv, timeout=timeout)
        if cmd and cmd[0] == "ssh":
            return ["ssh", *ctrl_opts, *cmd[1:]]
        return cmd
    return [
        "ssh", "-o", f"ConnectTimeout={timeout}", *ctrl_opts, *SSH_BASE_OPTS, node,
        f"~/pixos/cli/bin/surface {shlex.join(argv)}" if argv else "~/pixos/cli/bin/surface",
    ]


# Per-process cache of remote status snapshots: (node, slot) -> {name: row}
_snapshot_cache: Dict[Tuple[str, int], Dict[str, Dict[str, Any]]] = {}


def remote_status_snapshot(node: str, slot: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """Query one remote node's surface table via its own `surface` CLI.

    A single SSH call per (node, slot); cached for the process lifetime so
    status loops and toggle check-then-act stay cheap.
    """
    key = (node, slot or 0)
    if key in _snapshot_cache:
        return _snapshot_cache[key]
    argv = ["status", "--json"]
    if slot:
        argv += ["--slot", str(slot)]
    snap: Dict[str, Dict[str, Any]] = {}
    try:
        res = subprocess.run(_proxy_cmd(node, argv), capture_output=True, text=True, timeout=30)
        if res.returncode == 0 and res.stdout.strip():
            rows = json.loads(res.stdout)
            if isinstance(rows, list):
                snap = {r.get("name"): r for r in rows if isinstance(r, dict) and r.get("name")}
    except Exception as e:
        print(f"Warning: remote surface query on @{node} failed: {e}", file=sys.stderr)
    _snapshot_cache[key] = snap
    return snap


def load_yaml_simple(path: Path) -> Dict[str, Any]:
    """Fallback simple YAML parser if PyYAML is not installed."""
    if yaml:
        with open(path, "r") as f:
            return yaml.safe_load(f)
    # Basic key-value parser for simple manifests
    data = {}
    with open(path, "r") as f:
        import re
        curr_section = None
        for line in f:
            line_str = line.strip()
            if not line_str or line_str.startswith("#"):
                continue
            if line_str.endswith(":") and not ":" in line_str[:-1]:
                curr_section = line_str[:-1].strip()
                data[curr_section] = {}
                continue
            if ":" in line_str:
                k, v = line_str.split(":", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if v == "true":
                    v = True
                elif v == "false":
                    v = False
                elif v.isdigit():
                    v = int(v)
                elif v.startswith("[") and v.endswith("]"):
                    v = [item.strip().strip('"').strip("'") for item in v[1:-1].split(",") if item.strip()]
                
                if curr_section and line.startswith("  "):
                    data[curr_section][k] = v
                else:
                    curr_section = None
                    data[k] = v
    return data


_manifest_cache: Optional[Tuple[Tuple[str, int, int], List[Dict[str, Any]]]] = None


def discover_manifests() -> List[Dict[str, Any]]:
    global _manifest_cache
    if not SURFACES_DIR.exists():
        return []
    ymls = sorted(SURFACES_DIR.glob("**/surface.yaml"))
    max_mtime_ns = 0
    for yml in ymls:
        try:
            st = yml.stat()
            if st.st_mtime_ns > max_mtime_ns:
                max_mtime_ns = st.st_mtime_ns
        except OSError:
            pass
    cache_key = (str(SURFACES_DIR), len(ymls), max_mtime_ns)
    if _manifest_cache is not None and _manifest_cache[0] == cache_key:
        return [dict(m) for m in _manifest_cache[1]]

    manifests = []
    for yml in ymls:
        try:
            doc = load_yaml_simple(yml)
            if isinstance(doc, dict):
                doc["_path"] = str(yml)
                doc["_dir"] = str(yml.parent)
                manifests.append(doc)
        except Exception as e:
            print(f"Error loading {yml}: {e}", file=sys.stderr)
    _manifest_cache = (cache_key, manifests)
    return [dict(m) for m in manifests]


def validate_manifests() -> bool:
    manifests = discover_manifests()
    print(f"Auditing {len(manifests)} SPI surface manifest(s)...")
    all_ok = True

    # Simple schema verification
    required_keys = ["schema_version", "name", "domain", "layer_shell", "runtime"]
    for m in manifests:
        path = m.get("_path")
        name = m.get("name", "unknown")
        for k in required_keys:
            if k not in m:
                print(f"❌ {name} ({path}): missing required key '{k}'", file=sys.stderr)
                all_ok = False
        
        runtime = m.get("runtime", {})
        if "exec" not in runtime or not isinstance(runtime["exec"], list):
            print(f"❌ {name}: runtime.exec must be a list of command arguments", file=sys.stderr)
            all_ok = False
        else:
            exe_cand = runtime["exec"][0]
            # If second arg is a file inside _dir
            if len(runtime["exec"]) > 1 and runtime["exec"][0] == "python3":
                py_file = Path(m["_dir"]) / runtime["exec"][1]
                if not py_file.exists() and not Path(runtime["exec"][1]).exists():
                    print(f"⚠️  {name}: Python script {runtime['exec'][1]} does not exist yet", file=sys.stderr)

        print(f"✅ {name} [{m.get('domain')}] — valid SPI manifest")

    return all_ok


def sync_surfaces():
    """Generates surfaces.kdl for nori and synchronizes layer rules."""
    manifests = discover_manifests()
    print(f"Generating declarative nori rules for {len(manifests)} surfaces -> {SURFACES_KDL}...")

    lines = [
        "// ============================================================================",
        "// PiX OS Surface Provider Interface (SPI) — Declarative Layer Rules",
        "// Auto-generated by `atop surface sync`. Do not edit manually.",
        "// ============================================================================\n"
    ]

    seen_rules = {}
    for m in manifests:
        name = m.get("name")
        layer_shell = m.get("layer_shell", {})
        ns = layer_shell.get("namespace", f"pixos-{name}")
        backdrop = layer_shell.get("backdrop_routing", False)
        formatted_ns = ns
        if not formatted_ns.startswith("^") and not formatted_ns.startswith(".*"):
            formatted_ns = f"^{formatted_ns}"
        if not formatted_ns.endswith("$") and not formatted_ns.endswith(".*"):
            formatted_ns = f"{formatted_ns}$"
        key = (formatted_ns, backdrop)
        seen_rules.setdefault(key, []).append(f"{name} ({m.get('domain')})")

    for (formatted_ns, backdrop), surface_names in seen_rules.items():
        lines.append(f"// Surface(s): {', '.join(surface_names)}")
        lines.append("layer-rule {")
        lines.append(f'    match namespace="{formatted_ns}"')
        if backdrop:
            lines.append("    place-within-backdrop true")
        lines.append("}\n")

    SURFACES_KDL.parent.mkdir(parents=True, exist_ok=True)
    with open(SURFACES_KDL, "w") as f:
        f.write("\n".join(lines))

    print(f"✅ Wrote {len(manifests)} surface layer-rules to {SURFACES_KDL}")


def spawn_surface(name: str, slot: Optional[int] = None, node: Optional[str] = None):
    """Spawns an SPI surface into a specific nori Wayland socket or remote node."""
    manifests = {m.get("name"): m for m in discover_manifests()}
    if name not in manifests:
        print(f"Error: Surface '{name}' not found. Available: {list(manifests.keys())}", file=sys.stderr)
        return False

    manifest = manifests[name]
    runtime = manifest.get("runtime", {})
    exec_args = list(runtime.get("exec", []))
    if not exec_args:
        print(f"Error: Surface '{name}' has no runtime.exec definition.", file=sys.stderr)
        return False

    disp = f"wayland-nori-{slot}" if slot else _host_display()
    target_disp = _canonical_display(disp)
    patterns = SURFACE_PATTERNS.get(name, [])
    script_match = Path(exec_args[0]).name if len(exec_args) == 1 else Path(exec_args[1]).name
    if script_match not in patterns:
        patterns.append(script_match)
    if node:
        running, pids = is_surface_running(name, slot=slot, node=node)
        if running:
            print(f"Surface '{name}' already running on @{node} [{disp}] (PID {pids}), skipping duplicate spawn.")
            return True
    # Remote targets were checked above; only scan local /proc for local ones.
    if not node:
        for pid, cmdline in _scan_wayland_procs(disp).items():
            if any(pat in cmdline for pat in patterns) and not cmdline.startswith("nori"):
                print(f"󰍹 Surface '{name}' already running on {disp} (PID {pid}), skipping duplicate spawn.")
                return True
    if name == "glasses-dock" and not node:
        # The environ scan above never matches the dock (sibling
        # /proc environ is unreadable under Yama ptrace scope), so
        # attribute via its per-display pidfiles instead. Without
        # this every ensure cycle respawns a doomed duplicate.
        dock_pids = _dock_pidfile_pids(patterns, slot)
        if dock_pids:
            print(f"󰍹 Surface '{name}' already running on {disp} (PID {dock_pids[0]}), skipping duplicate spawn.")
            return True

    # Resolve relative script path to absolute
    if len(exec_args) > 1 and exec_args[0] == "python3":
        cand = Path(manifest["_dir"]) / exec_args[1]
        if cand.exists():
            exec_args[1] = str(cand)

    env = dict(os.environ)
    if slot is not None and slot > 0:
        env["WAYLAND_DISPLAY"] = f"wayland-nori-{slot}"
        env["NORI_HEADLESS_SLOT"] = str(slot)
        env["PIXOS_HEAD"] = str(slot)
        env["DISPLAY"] = f":{slot + 1}"
        env["GDK_BACKEND"] = "wayland"
        env["QT_QPA_PLATFORM"] = "wayland"
        # Set NIRI_SOCKET if local socket exists
        uid = os.getuid()
        socks = sorted(Path(f"/run/user/{uid}").glob(f"niri.wayland-nori-{slot}.*.sock"), key=lambda p: p.stat().st_mtime)
        if socks:
            env["NIRI_SOCKET"] = str(socks[-1])
    else:
        env["NORI_HEADLESS_SLOT"] = "0"
        env["PIXOS_HEAD"] = "0"
        env["DISPLAY"] = ":1"
        # Same NIRI_SOCKET treatment slots get: prefer the head-link socket.
        uid = os.getuid()
        host_ipc = Path(f"/run/user/{uid}/ipc-head0.sock")
        if host_ipc.exists():
            env["NIRI_SOCKET"] = str(host_ipc)

    target_desc = f"Slot {slot}" if slot else "Host Compositor"
    if node:
        target_desc += f" on @{node}"
        cmd_str = shlex.join(exec_args)
        if slot:
            # Remote-side NIRI_SOCKET resolution so niri-aware surfaces
            # (waybar modules, pockets) bind the right slot compositor.
            niri_sock = "$(ls -t /run/user/$(id -u)/niri.wayland-nori-" + str(slot) + ".*.sock 2>/dev/null | head -1)"
            cmd_str = (
                f"WAYLAND_DISPLAY=wayland-nori-{slot} NORI_HEADLESS_SLOT={slot} "
                f"PIXOS_HEAD={slot} DISPLAY=:{slot+1} GDK_BACKEND=wayland "
                f"QT_QPA_PLATFORM=wayland NIRI_SOCKET={niri_sock} {cmd_str}"
            )
        print(f"󰌢 Spawning SPI surface '{name}' on remote node @{node} [{target_desc}]...")
        try:
            res = _ssh_run(node, f"nohup {cmd_str} >/dev/null 2>&1 &")
        except Exception as e:
            print(f"Error spawning surface '{name}' on @{node}: {e}", file=sys.stderr)
            return False
        if res.returncode != 0:
            print(f"Error spawning surface '{name}' on @{node}: {res.stderr.strip()}", file=sys.stderr)
            return False
    else:
        print(f"󰌢 Spawning SPI surface '{name}' on local {target_desc} (WAYLAND_DISPLAY={env.get('WAYLAND_DISPLAY', 'default')})...")
        logf = _surface_log_handle(name, slot)
        try:
            subprocess.Popen(exec_args, env=env, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
        finally:
            close = getattr(logf, "close", None)
            if callable(close):
                close()

    return True


def surface_log_path(name: str, slot: Optional[int] = None) -> Path:
    """Per-spawn log file for a surface. Truncated on each spawn so output
    stays bounded; remote spawns keep DEVNULL."""
    uid = os.getuid()
    rundir = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")) / "atop-surfaces"
    tag = f"{name}-{slot}" if slot else f"{name}-host"
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in tag)
    return rundir / f"{safe}.log"


def _surface_log_handle(name: str, slot: Optional[int] = None):
    try:
        path = surface_log_path(name, slot)
        path.parent.mkdir(parents=True, exist_ok=True)
        return open(path, "wb")
    except Exception as e:
        print(f"(surface log unavailable: {e})", file=sys.stderr)
        return subprocess.DEVNULL


def spawn_deck(slot: Optional[int] = None, node: Optional[str] = None) -> bool:
    """Spawns the core PiX OS surface deck (or interim test-surfaces) into target nori slot or node."""
    if slot is not None and slot > 0 and os.environ.get("PIXOS_FULL_SURFACES") != "1":
        if node:
            try:
                res = subprocess.run(
                    _proxy_cmd(node, ["test-surface", "start", "--slot", str(slot),
                                      "--ttl", "300.0", "--no-restore"]))
                return res.returncode == 0
            except Exception as e:
                print(f"test-surface spawn on @{node} failed: {e}", file=sys.stderr)
                return False
        return test_surface_start(slot, ttl=300.0, keep_deck=True, auto_restore=False)
    deck = ["topbar", "glasses-dock", "pocket", "sidebar"]
    print(f"🎨 Spawning full PiX OS surface deck into Slot {slot or 0}...")
    success = True
    for surf in deck:
        if not spawn_surface(surf, slot=slot, node=node):
            success = False
        time.sleep(0.15)
    if slot and not node:
        ensure_slot_menu_daemon(slot)
        ensure_slot_search_daemon(slot)
    if success and slot and not node:
        # The deck unit freezes ~1.5s after we return. Don't return
        # until every surface's real process exists, or the freeze
        # lands mid-spawn and the slot sits with a partial deck until
        # its next attach-thaw (ensure-deck skips frozen units).
        # Topbar needs the exact check: the spawn chain's python stages
        # (topbar_surface, waybar_manager) substring-match "waybar" but
        # are not the bar yet.
        disp = f"wayland-nori-{slot}"

        def _deck_ready(surf: str) -> bool:
            if surf == "topbar":
                return _waybar_on_display(disp)
            return is_surface_running(surf, slot=slot)[0]

        deadline = time.time() + 25.0
        pending = list(deck)
        while pending and time.time() < deadline:
            time.sleep(0.5)
            pending = [s for s in pending if not _deck_ready(s)]
        if pending:
            print(f"Deck on Slot {slot}: still missing after spawn: "
                  f"{pending} (freezer will race them).", file=sys.stderr)
            success = False
    return success


def kill_deck(slot: int, node: Optional[str] = None) -> bool:
    """Cleans up surfaces tied to a specific nori slot (0 = host deck)."""
    disp = f"wayland-nori-{slot}" if slot > 0 else _host_display()
    print(f"🧹 Cleaning up surface deck for {disp}...")
    # Companion bus/portal processes come from the topbar's private
    # dbus-run-session (each slot bar owns an isolated bus so frozen
    # slot bars can never wedge host D-Bus registration). They inherit
    # the slot WAYLAND_DISPLAY, so the env gate below still confines
    # every pattern to this slot; without them the unit stop hangs to
    # the SIGKILL timeout waiting out portal/gvfs stragglers.
    surface_patterns = ["waybar", "glasses-dock", "niri-pocket-overlay", "sidebar.py", "waybar-clock", "waybar-active-workspace"]
    if slot > 0:
        # Slot-only companions (host keeps the session bus and must
        # never have its portals/gvfs reaped by a deck cleanup).
        surface_patterns += ["dbus-run-session", "dbus-daemon", "dbus-broker",
                             "xdg-desktop-portal", "xdg-permission-store",
                             "gvfsd", "at-spi-bus-launcher", "at-spi2-registryd"]
    if node:
        filter_expr = " or ".join([f"\"{pat}\" in cmd" for pat in surface_patterns])
        cmd = f"python3 -c 'import os, glob, signal; target=\"WAYLAND_DISPLAY={disp}\".encode(); [os.kill(int(os.path.basename(p)), signal.SIGTERM) for p in glob.glob(\"/proc/[0-9]*\") if os.path.exists(p + \"/environ\") and target in open(p + \"/environ\", \"rb\").read() and os.path.exists(p + \"/cmdline\") and ({filter_expr}) and not \"nori\" in open(p + \"/cmdline\", \"r\").read().split(\"\\0\")[0]]'"
        try:
            _ssh_run(node, cmd)
        except Exception as e:
            print(f"kill-deck on @{node} failed: {e}", file=sys.stderr)
            return False
    else:
        target_env = f"WAYLAND_DISPLAY={disp}".encode()
        for p in glob.glob("/proc/[0-9]*"):
            try:
                with open(f"{p}/environ", "rb") as ef:
                    if target_env in ef.read():
                        cmdline_path = f"{p}/cmdline"
                        if os.path.exists(cmdline_path):
                            cmdline = open(cmdline_path, "r", errors="ignore").read()
                            # Never kill nori compositor or non-surface apps
                            if any(pat in cmdline for pat in surface_patterns) and not cmdline.startswith("nori"):
                                pid = int(os.path.basename(p))
                                try:
                                    os.kill(pid, signal.SIGTERM)
                                except OSError:
                                    pass
            except Exception:
                continue
    if not node and slot and slot > 0:
        stop_slot_menu_daemon(slot)
    stop_slot_search_daemon(slot)
    return True


CORE_DECK = ["topbar", "glasses-dock", "pocket", "sidebar"]


def unit_freezer_state(unit: str) -> str:
    """FreezerState of a user unit ('frozen'/'running'/'' when unknown)."""
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", "-p", "FreezerState", "--value", unit],
            capture_output=True, text=True, timeout=10,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


GTK_MENU_DAEMON_SRC = Path(__file__).resolve().parent.parent.parent / "desktop" / "gtk" / "gtk-menu-daemon.py"


def _slot_menu_env(slot: int) -> dict:
    """Environment for a per-slot gtk-menu-daemon: pinned to the slot display."""
    disp = f"wayland-nori-{slot}"
    env = dict(os.environ, WAYLAND_DISPLAY=disp, NORI_HEADLESS_SLOT=str(slot))
    rd = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    for sock in sorted(Path(rd).glob(f"niri.{disp}.*.sock"),
                       key=lambda p: p.stat().st_mtime if p.exists() else 0):
        env["NIRI_SOCKET"] = str(sock)
        break
    return env


def _slot_menu_daemon_running(slot: int) -> bool:
    """True if a gtk-menu-daemon owns WAYLAND_DISPLAY=wayland-nori-<slot>."""
    target = f"wayland-nori-{slot}".encode()
    for p in glob.glob("/proc/[0-9]*"):
        try:
            with open(f"{p}/environ", "rb") as ef:
                if b"WAYLAND_DISPLAY=" + target in ef.read():
                    with open(f"{p}/cmdline", "rb") as cf:
                        if b"gtk-menu-daemon" in cf.read():
                            return True
        except Exception:
            continue
    return False


def ensure_slot_menu_daemon(slot: int) -> bool:
    """Start the per-slot gtk-menu-daemon if its compositor is up and no daemon owns the slot display."""
    if slot is None or slot <= 0 or not slot_socket_present(slot):
        return False
    if _slot_menu_daemon_running(slot):
        return True
    try:
        subprocess.Popen(
            [sys.executable, str(GTK_MENU_DAEMON_SRC)],
            env=_slot_menu_env(slot),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        return True
    except Exception as e:
        print(f"slot {slot}: per-slot menu daemon spawn failed: {e}", file=sys.stderr)
        return False


def stop_slot_menu_daemon(slot: int) -> bool:
    """SIGTERM the per-slot gtk-menu-daemon (best-effort)."""
    target = f"wayland-nori-{slot}".encode()
    killed = False
    for p in glob.glob("/proc/[0-9]*"):
        try:
            with open(f"{p}/environ", "rb") as ef:
                if b"WAYLAND_DISPLAY=" + target not in ef.read():
                    continue
            with open(f"{p}/cmdline", "rb") as cf:
                if b"gtk-menu-daemon" not in cf.read():
                    continue
            os.kill(int(os.path.basename(p)), signal.SIGTERM)
            killed = True
        except Exception:
            continue
    return killed


ZOXIDE_SEARCH_SRC = Path(__file__).resolve().parent.parent.parent / "desktop" / "search" / "niri-zoxide-search.py"


def _slot_search_daemon_running(slot: int) -> bool:
    """True if a zoxide search daemon owns WAYLAND_DISPLAY=wayland-nori-<slot>."""
    target = f"wayland-nori-{slot}".encode()
    for p in glob.glob("/proc/[0-9]*"):
        try:
            with open(f"{p}/environ", "rb") as ef:
                if b"WAYLAND_DISPLAY=" + target not in ef.read():
                    continue
            with open(f"{p}/cmdline", "rb") as cf:
                if b"niri-zoxide-search" not in cf.read():
                    continue
            return True
        except Exception:
            continue
    return False


def ensure_slot_search_daemon(slot: int) -> bool:
    """Start the per-slot zoxide search daemon if its compositor is up."""
    if slot is None or slot <= 0 or not slot_socket_present(slot):
        return False
    if _slot_search_daemon_running(slot):
        return True
    try:
        subprocess.Popen(
            [sys.executable, "-O", str(ZOXIDE_SEARCH_SRC), "--daemon"],
            env=_slot_menu_env(slot),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        return True
    except Exception as e:
        print(f"slot {slot}: per-slot search daemon spawn failed: {e}", file=sys.stderr)
        return False


def stop_slot_search_daemon(slot: int) -> bool:
    """SIGTERM the per-slot zoxide search daemon (best-effort)."""
    target = f"wayland-nori-{slot}".encode()
    killed = False
    for p in glob.glob("/proc/[0-9]*"):
        try:
            with open(f"{p}/environ", "rb") as ef:
                if b"WAYLAND_DISPLAY=" + target not in ef.read():
                    continue
            with open(f"{p}/cmdline", "rb") as cf:
                if b"niri-zoxide-search" not in cf.read():
                    continue
            os.kill(int(os.path.basename(p)), signal.SIGTERM)
            killed = True
        except Exception:
            continue
    return killed


def slot_socket_present(slot: int) -> bool:
    uid = os.getuid()
    return Path(f"/run/user/{uid}/wayland-nori-{slot}").exists()


def discover_local_slots() -> List[int]:
    """Slot IDs with a live local compositor socket."""
    uid = os.getuid()
    slots = []
    for sock in Path(f"/run/user/{uid}").glob("wayland-nori-*"):
        try:
            slots.append(int(sock.name.rsplit("-", 1)[1]))
        except (ValueError, IndexError):
            continue
    return sorted(slots)


def any_waybar_present() -> bool:
    """True if any waybar binary is alive on any display (frozen or not)."""
    for p in glob.glob("/proc/[0-9]*"):
        try:
            with open(f"{p}/cmdline", "rb") as cf:
                argv0 = cf.read().decode("utf-8", errors="ignore").split("\x00")[0]
                if os.path.basename(argv0) == "waybar":
                    return True
        except Exception:
            continue
    return False


def _waybar_on_display(disp: str) -> bool:
    """True if a waybar binary owns WAYLAND_DISPLAY=disp (frozen or not)."""
    target_disp = _canonical_display(disp)
    for p in glob.glob("/proc/[0-9]*"):
        try:
            with open(f"{p}/environ", "rb") as ef:
                proc_disp = _environ_wayland_display(ef.read())
            if not proc_disp or _canonical_display(proc_disp) != target_disp:
                continue
            with open(f"{p}/cmdline", "rb") as cf:
                argv0 = cf.read().decode("utf-8", errors="ignore").split("\x00")[0]
                if os.path.basename(argv0) == "waybar":
                    return True
        except Exception:
            continue
    return False


def move_to_deck_cgroup(pid: int, slot: int) -> bool:
    """Move a respawned surface into its deck unit cgroup so freeze/thaw and
    unit stops cover it. Best-effort: failure leaves it in place."""
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", "-p", "ControlGroup", "--value",
             f"nori-surfaces@{slot}.service"],
            capture_output=True, text=True, timeout=10,
        )
        cg = out.stdout.strip()
        if out.returncode != 0 or not cg:
            # Loud: a silent False here strands the surface in the
            # spawner's cgroup (SIGKILLed when a oneshot ensure exits).
            # Usual cause: nori-surfaces@{slot} is failed/inactive.
            print(f"(cgroup move of PID {pid}: no ControlGroup for "
                  f"nori-surfaces@{slot}.service -- surface stays in "
                  f"spawner cgroup and may be reaped!)", file=sys.stderr)
            return False
        procs = Path("/sys/fs/cgroup") / cg.lstrip("/") / "cgroup.procs"
        if not procs.exists():
            print(f"(cgroup move of PID {pid}: {procs} missing -- "
                  f"surface stays in spawner cgroup and may be reaped!)",
                  file=sys.stderr)
            return False
        procs.write_text(str(pid))
        return True
    except Exception as e:
        print(f"(cgroup move of PID {pid} failed: {e})", file=sys.stderr)
        return False


def ensure_deck(slot: Optional[int] = None, node: Optional[str] = None) -> bool:
    """Respawn missing core-deck surfaces. Never kills. Skips slots whose
    compositor socket is gone or whose deck unit is frozen (detached)."""
    if slot is None or slot <= 0:
        print("ensure-deck covers nori slots only; host surfaces stay under their own units.", file=sys.stderr)
        return False
    if node:
        # Proxy to the node's own CLI: remote truth (socket, freezer,
        # missing set) can only be evaluated on the node itself.
        try:
            res = subprocess.run(
                _proxy_cmd(node, ["ensure-deck", "--slot", str(slot)]))
            return res.returncode == 0
        except Exception as e:
            print(f"ensure-deck on @{node} failed: {e}", file=sys.stderr)
            return False
    if not slot_socket_present(slot):
        print(f"Deck on Slot {slot}: compositor socket missing, skipping.")
        return True
    if unit_freezer_state(f"nori-surfaces@{slot}.service") == "frozen":
        print(f"Deck on Slot {slot}: unit frozen (detached), skipping.")
        return True
    if _ts_active(slot):
        print(f"Deck on Slot {slot}: test-surfaces active, skipping.")
        return True
    if os.environ.get("PIXOS_FULL_SURFACES") != "1":
        return test_surface_start(slot, ttl=300.0, keep_deck=False, auto_restore=False)
    missing = []
    for surf in CORE_DECK:
        running, _ = is_surface_running(surf, slot=slot)
        if not running:
            missing.append(surf)
    if not missing:
        print(f"Deck on Slot {slot}: complete, nothing to do.")
        ensure_slot_menu_daemon(slot)
        ensure_slot_search_daemon(slot)
        return True
    for surf in missing:
        if surf == "topbar" and _waybar_on_display(f"wayland-nori-{slot}"):
            # Same-display waybar already owns this slot's bus name
            # (pixos-<disp>); a duplicate would abort on the singleton
            # assertion. Waybars on OTHER displays are isolated by -b
            # and must never block a respawn (Oct 2026 outage: the old
            # any-display guard converted a slot crash into a permanent
            # outage whenever the host bar was alive).
            print(f"Deck on Slot {slot}: 'topbar' missing but a waybar already "
                  f"owns this display; skipping duplicate.")
            continue
        print(f"Deck on Slot {slot}: '{surf}' missing, respawning...")
        if spawn_surface(surf, slot=slot):
            time.sleep(2)
            _, pids = is_surface_running(surf, slot=slot)
            for pid in pids:
                move_to_deck_cgroup(pid, slot)
        time.sleep(0.15)
    return True


SURFACE_PATTERNS = {
    "topbar": ["waybar", "pixelbar"],
    "pixelbar": ["pixelbar"],
    "glasses-dock": ["glasses-dock.py", "glasses_dock.py"],
    "pocket": ["niri-pocket-overlay", "pocket_surface.py", "a-la-clip"],
    "sidebar": ["sidebar.py", "sidebar_surface.py"],
    "workspace-grid": ["workspace_grid.py", "workspace-grid"],
    "zaxis-menu": ["zaxis_menu.py", "zaxis-menu"],
    "notes-menu": ["notes_menu.py", "notes-menu"],
    "task-menu": ["task_menu.py", "task-menu"],
    "calendar-menu": ["calendar_menu.py", "calendar-menu"],
    "zen-overlay": ["zen_overlay.py", "zen-overlay.py", "zen-overlay"],
    "voice-overlay": ["voice_overlay.py", "voice-overlay", "pixos-voice-overlay"],
    "voice-hitmarker": ["voice_hitmarker.py", "voice-hitmarker", "pixos-voice-hitmarker"],
    "voice-menu": ["voice-menu", "voice_menu"],
    "dictation-pill": ["dictation_pill.py", "dictation-pill", "pixos-dictation-pill"],
    "wacom-radial-menu": ["radial-menu.py", "wacom-radial-menu", "pixos-wacom-radial-menu"],
}


def _runtime_dir() -> Path:
    try:
        uid = os.getuid()
    except Exception:
        uid = 1000
    return Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}"))


def _unix_socket_alive(path: Path, timeout: float = 0.4) -> bool:
    import socket as _socket
    try:
        sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.close()
        return True
    except Exception:
        return False


def _sidebar_socket_running(slot: Optional[int] = None) -> bool:
    """Sidebar evidence via IPC socket (environ is unreadable: capped)."""
    runtime = _runtime_dir()
    if slot:
        names = [f"pixos-sidebar-wayland-nori-{slot}.sock"]
    else:
        names = ["pixos-sidebar.sock"]
    return any(_unix_socket_alive(runtime / n) for n in names)


def _pill_socket_running(slot: Optional[int] = None) -> bool:
    """Bottom-bar evidence via IPC socket (environ unreadable: capped)."""
    if slot:
        return False
    return _unix_socket_alive(Path.home() / ".config" / "pixos" /
                              "bottom-bar.sock")


def _verified_pid(pid: int, patterns: List[str]) -> bool:
    """True when pid is alive and its cmdline matches a pattern."""
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode(
            "utf-8", errors="ignore")
    except Exception:
        return False
    return any(pat in cmdline for pat in patterns)


_LAYOUT_CONTRACT_MOD = None


def _dock_candidates(slot: Optional[int] = None, cache_dir=None) -> List[Path]:
    """Per-head dock pidfile candidates (layout_contract, inline fallback)."""
    cache = Path(cache_dir) if cache_dir else Path.home() / ".cache"
    try:
        global _LAYOUT_CONTRACT_MOD
        if _LAYOUT_CONTRACT_MOD is None:
            import importlib.util
            lc_path = REPO_ROOT / "desktop" / "gtk" / "layout_contract.py"
            spec = importlib.util.spec_from_file_location(
                "pixos_surface_layout_contract", lc_path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _LAYOUT_CONTRACT_MOD = mod
        return [Path(p) for p in
                _LAYOUT_CONTRACT_MOD.dock_pidfile_candidates(slot, cache_dir=str(cache))]
    except Exception:
        pass
    # Inline fallback mirrors layout_contract.dock_pidfile_candidates.
    try:
        slot_num = int(slot) if slot is not None else 0
    except (TypeError, ValueError):
        slot_num = 0
    if slot_num > 0:
        return [cache / f"glasses-dock-wayland-nori-{slot_num}.pid"]
    return [cache / "glasses-dock.pid", cache / "glasses-dock-wayland-head0.pid"]


def _voice_overlay_pidfile_pids(patterns: List[str]) -> List[int]:
    """Voice-overlay PIDs from its daemon pidfile, verified alive + matched."""
    out = []
    pidfile = Path.home() / ".cache" / "pixos" / "voice-overlay.pid"
    try:
        pid = int(pidfile.read_text().strip().split()[0])
    except Exception:
        return out
    if _verified_pid(pid, patterns):
        out.append(pid)
    return out


def _dock_pidfile_pids(patterns: List[str], slot: Optional[int] = None,
                       cache_dir=None) -> List[int]:
    """Dock PIDs from per-display pidfiles, verified alive + matched.

    /proc environ is unreadable for sibling/sandboxed processes (Yama
    ptrace scope), so environ scans never match the dock: the pidfile
    a dock writes for its own display is the only attribution. Slot
    lookups never fall back to pgrep (a bare cmdline match cannot be
    attributed to a slot); host keeps the legacy pgrep fallback.
    """
    out = []
    for pidfile in _dock_candidates(slot, cache_dir=cache_dir):
        try:
            pid = int(pidfile.read_text().strip().split()[0])
        except Exception:
            continue
        if _verified_pid(pid, patterns):
            out.append(pid)
    if out:
        return out
    try:
        slot_num = int(slot) if slot is not None else 0
    except (TypeError, ValueError):
        slot_num = 0
    if slot_num > 0:
        return []
    try:
        res = subprocess.run(["pgrep", "-f", "glasses-dock.py"],
                             capture_output=True, text=True, timeout=5)
    except Exception:
        return []
    for tok in res.stdout.strip().split():
        try:
            pid = int(tok)
        except Exception:
            continue
        if _verified_pid(pid, patterns):
            out.append(pid)
    return out


def _pocket_pidfile_pids(slot: Optional[int], patterns: List[str]) -> List[int]:
    """Pocket PIDs from per-display pidfiles, verified alive + matched.

    Stems look like ``niri-pocket-wayland-1`` or
    ``niri-pocket-wayland-nori-2``; nori stems belong to their slot,
    everything else belongs to the host.
    """
    out = []
    for pidfile in sorted(_runtime_dir().glob("niri-pocket-*.pid")):
        stem = pidfile.stem
        is_nori = "-nori-" in stem
        if slot and (not is_nori or f"-nori-{slot}" not in stem):
            continue
        if not slot and is_nori:
            continue
        try:
            pid = int(pidfile.read_text().strip().split()[0])
        except Exception:
            continue
        if _verified_pid(pid, patterns):
            out.append(pid)
    return out


def _ssh_throttle_exec(remote_host: str, py_expr: str, timeout: int = 8) -> subprocess.CompletedProcess:
    """Run a bounded Python one-liner on remote_host over SSH ControlMaster."""
    cmd = [
        "ssh",
        "-o", "ConnectTimeout=3",
        "-o", "BatchMode=yes",
        *_ssh_control_opts(),
        remote_host,
        f"python3 -c {shlex.quote(py_expr)}",
    ]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _is_pid_stopped(pid: int) -> bool:
    """True when /proc/<pid>/stat or status indicates stopped (SIGSTOP/T) state."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="ignore")
        rparen = stat.rfind(")")
        if rparen != -1:
            rest = stat[rparen + 1:].lstrip()
            if rest and rest[0] in ("T", "t"):
                return True
    except OSError:
        pass
    try:
        for line in Path(f"/proc/{pid}/status").read_text(errors="ignore").splitlines():
            if line.startswith("State:"):
                return "\tT" in line or " T " in line
    except OSError:
        pass
    return False


def throttle_slot(
    slot: Optional[int] = None,
    throttled: bool = True,
    remote_host: Optional[str] = None,
) -> bool:
    """Throttle or unthrottle background-socket deck surfaces for a slot.

    - Python surfaces (``pocket``, ``glasses-dock``, ``sidebar``): writes/removes
      ``<surface>-<display>.throttle`` in XDG_RUNTIME_DIR and signals SIGUSR2.
    - Native ``topbar`` (``waybar``, ``pixelbar``): pauses/resumes via
      SIGSTOP/SIGCONT (and writes/removes ``pixelbar-<display>.throttle``).
    - Remote hosts (``remote_host``): executes on the target host via SSH
      ControlMaster (``ConnectTimeout=3``, ``BatchMode=yes``).
    """
    import signal as _sig

    if slot is None:
        return False

    if remote_host and remote_host not in ("local", "localhost"):
        py_expr = (
            "import os, sys; "
            "sys.path.insert(0, os.path.expanduser('~/pixos/runtime/atop')); "
            "import surface_manager; "
            f"ok = surface_manager.throttle_slot(slot={int(slot)}, throttled={bool(throttled)}); "
            "print('1' if ok else '0')"
        )
        try:
            res = _ssh_throttle_exec(remote_host, py_expr, timeout=8)
            if res.returncode != 0:
                return False
            lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            return bool(lines and lines[-1] == "1")
        except Exception:
            return False

    disp = f"wayland-nori-{slot}" if slot > 0 else "wayland-head0"
    changed = False

    # 1. Pocket (per-display pidfile stem may resolve symlink aliases)
    patterns = SURFACE_PATTERNS.get("pocket", ["niri-pocket-overlay"])
    for pidfile in sorted(_runtime_dir().glob("niri-pocket-*.pid")):
        stem = pidfile.stem
        is_nori = "-nori-" in stem
        if slot and (not is_nori or f"-nori-{slot}" not in stem):
            continue
        if slot == 0 and is_nori:
            continue
        tfile = pidfile.with_suffix(".throttle")
        try:
            if throttled:
                tfile.write_text("1\n")
            elif tfile.exists():
                tfile.unlink()
            changed = True
        except OSError:
            pass
        try:
            pid = int(pidfile.read_text().strip().split()[0])
            if _verified_pid(pid, patterns):
                os.kill(pid, _sig.SIGUSR2)
        except Exception:
            pass

    # 2. Other Python deck surfaces (glasses-dock, sidebar)
    for name in ("glasses-dock", "sidebar"):
        tfile = _runtime_dir() / f"{name}-{disp}.throttle"
        try:
            if throttled:
                tfile.write_text("1\n")
            elif tfile.exists():
                tfile.unlink()
        except OSError:
            pass
        running, pids = is_surface_running(name, slot=slot)
        if running:
            changed = True
            for pid in pids:
                try:
                    os.kill(pid, _sig.SIGUSR2)
                except OSError:
                    pass

    # 3. Native topbar (waybar + pixelbar) via SIGSTOP / SIGCONT + pixelbar .throttle
    pb_tfile = _runtime_dir() / f"pixelbar-{disp}.throttle"
    try:
        if throttled:
            pb_tfile.write_text("1\n")
            changed = True
        elif pb_tfile.exists():
            pb_tfile.unlink()
            changed = True
    except OSError:
        pass

    topbar_pids: List[int] = []
    seen_pids = set()
    for surf_name in ("topbar", "pixelbar"):
        running, pids = is_surface_running(surf_name, slot=slot)
        if running:
            for pid in pids:
                if pid not in seen_pids:
                    seen_pids.add(pid)
                    topbar_pids.append(pid)

    if topbar_pids:
        changed = True
        sig = _sig.SIGSTOP if throttled else _sig.SIGCONT
        for pid in topbar_pids:
            try:
                os.kill(pid, sig)
            except OSError:
                pass

    return changed


def get_slot_throttle_status(
    slot: Optional[int],
    remote_host: Optional[str] = None,
) -> Dict[str, Any]:
    """Return throttle state for all deck surfaces in a slot (local or remote)."""
    host_label = remote_host or "local"
    if slot is None:
        return {"slot": slot, "host": host_label, "throttled": False, "surfaces": {}}

    if remote_host and remote_host not in ("local", "localhost"):
        py_expr = (
            "import json, os, sys; "
            "sys.path.insert(0, os.path.expanduser('~/pixos/runtime/atop')); "
            "import surface_manager; "
            f"print(json.dumps(surface_manager.get_slot_throttle_status({int(slot)})))"
        )
        try:
            res = _ssh_throttle_exec(remote_host, py_expr, timeout=8)
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout)
                if isinstance(data, dict):
                    data["host"] = host_label
                    return data
        except Exception as e:
            return {
                "slot": slot,
                "host": host_label,
                "throttled": False,
                "surfaces": {},
                "error": str(e),
            }
        return {"slot": slot, "host": host_label, "throttled": False, "surfaces": {}}

    disp = f"wayland-nori-{slot}" if slot > 0 else "wayland-head0"
    rt = _runtime_dir()
    surfaces: Dict[str, Dict[str, Any]] = {}

    # 1. Pocket
    pocket_tfiles = []
    for pidfile in sorted(rt.glob("niri-pocket-*.pid")):
        stem = pidfile.stem
        is_nori = "-nori-" in stem
        if slot and (not is_nori or f"-nori-{slot}" not in stem):
            continue
        if slot == 0 and is_nori:
            continue
        if pidfile.with_suffix(".throttle").exists():
            pocket_tfiles.append(str(pidfile.with_suffix(".throttle")))
    _, pocket_pids = is_surface_running("pocket", slot=slot)
    surfaces["pocket"] = {
        "throttled": bool(pocket_tfiles),
        "pids": pocket_pids,
    }

    # 2. glasses-dock, sidebar
    for name in ("glasses-dock", "sidebar"):
        tfile = rt / f"{name}-{disp}.throttle"
        _, pids = is_surface_running(name, slot=slot)
        surfaces[name] = {
            "throttled": tfile.exists(),
            "pids": pids,
        }

    # 3. topbar (waybar) and pixelbar
    _, topbar_pids = is_surface_running("topbar", slot=slot)
    surfaces["topbar"] = {
        "throttled": any(_is_pid_stopped(p) for p in topbar_pids),
        "pids": topbar_pids,
    }

    pb_tfile = rt / f"pixelbar-{disp}.throttle"
    _, pb_pids = is_surface_running("pixelbar", slot=slot)
    surfaces["pixelbar"] = {
        "throttled": pb_tfile.exists() or any(_is_pid_stopped(p) for p in pb_pids),
        "pids": pb_pids,
    }

    overall_throttled = any(bool(info.get("throttled")) for info in surfaces.values())
    return {
        "slot": slot,
        "host": host_label,
        "throttled": overall_throttled,
        "surfaces": surfaces,
    }


def _scan_wayland_procs(target_disp: str) -> Dict[int, str]:
    """Scan /proc once and return {pid: cmdline} for processes matching target_disp."""
    canonical_target = _canonical_display(target_disp)
    procs: Dict[int, str] = {}
    my_pid = os.getpid()
    try:
        entries = os.scandir("/proc")
    except OSError:
        return procs
    with entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                pid = int(entry.name)
                if pid == my_pid:
                    continue
                with open(f"/proc/{pid}/environ", "rb") as ef:
                    proc_disp = _environ_wayland_display(ef.read())
                if not proc_disp:
                    continue
                if proc_disp != target_disp and _canonical_display(proc_disp) != canonical_target:
                    continue
                with open(f"/proc/{pid}/cmdline", "rb") as cf:
                    procs[pid] = cf.read().decode("utf-8", errors="ignore")
            except Exception:
                continue
    return procs


def _cmdline_matches_patterns(cmdline: str, patterns: List[str]) -> bool:
    """Match process cmdline against surface patterns without false-matching unrelated apps."""
    argv0 = cmdline.split("\x00", 1)[0]
    argv0_base = os.path.basename(argv0)
    for pat in patterns:
        if pat in ("pixelbar", "waybar"):
            if argv0_base == pat:
                return True
        elif pat in cmdline:
            return True
    return False


def is_surface_running(
    name: str,
    slot: Optional[int] = None,
    node: Optional[str] = None,
    procs: Optional[Dict[int, str]] = None,
) -> Tuple[bool, List[int]]:
    if node:
        # Remote truth comes from the node's own CLI, not local /proc.
        # No local manifest gating: the remote checkout may differ.
        row = remote_status_snapshot(node, slot).get(name, {})
        pids = [p for p in row.get("pids", []) if isinstance(p, int)]
        return bool(row.get("running", False)), pids
    manifests = {m.get("name"): m for m in discover_manifests()}
    if name not in manifests:
        return False, []
    manifest = manifests[name]
    runtime = manifest.get("runtime", {})
    exec_args = list(runtime.get("exec", []))
    if not exec_args:
        return False, []
    patterns = list(SURFACE_PATTERNS.get(name, []))
    script_match = Path(exec_args[0]).name if len(exec_args) == 1 else Path(exec_args[1]).name
    if script_match not in patterns:
        patterns.append(script_match)

    disp = f"wayland-nori-{slot}" if slot else _host_display()
    if procs is None:
        procs = _scan_wayland_procs(disp)
    pids = [
        pid for pid, cmdline in procs.items()
        if _cmdline_matches_patterns(cmdline, patterns) and not cmdline.startswith("nori")
    ]
    if not pids and not node:
        # Capped surfaces (sidebar/pocket/dock/bottom-bar) hide
        # /proc/PID/environ, so the scan above can never match them:
        # corroborate with the evidence each daemon already publishes.
        if name == "sidebar" and _sidebar_socket_running(slot):
            return True, []
        if name == "bottom-bar" and _pill_socket_running(slot):
            return True, []
        if name == "pocket":
            pids = _pocket_pidfile_pids(slot, patterns)
        if name == "glasses-dock" and not node:
            pids = _dock_pidfile_pids(patterns, slot)
        if name == "voice-overlay":
            pids = _voice_overlay_pidfile_pids(patterns)
        if name == "wacom-radial-menu" and not slot and _unix_socket_alive(Path("/tmp/wacom-radial-menu.sock")):
            return True, []
    return len(pids) > 0, pids


def kill_surface(name: str, slot: Optional[int] = None, node: Optional[str] = None) -> bool:
    """Kills an individual surface by name on the target slot or host."""
    manifests = {m.get("name"): m for m in discover_manifests()}
    if name not in manifests:
        print(f"Error: Surface '{name}' not found. Available: {list(manifests.keys())}", file=sys.stderr)
        return False

    manifest = manifests[name]
    runtime = manifest.get("runtime", {})
    exec_args = list(runtime.get("exec", []))
    patterns = SURFACE_PATTERNS.get(name, [])
    script_match = Path(exec_args[0]).name if len(exec_args) == 1 else Path(exec_args[1]).name
    if script_match not in patterns:
        patterns.append(script_match)

    disp = f"wayland-nori-{slot}" if slot else _host_display()
    target_env = f"WAYLAND_DISPLAY={disp}".encode()
    killed = 0
    if node:
        filter_expr = " or ".join([f"\"{pat}\" in cmd" for pat in patterns])
        cmd = f"python3 -c 'import os, glob, signal; target=\"WAYLAND_DISPLAY={disp}\".encode(); [os.kill(int(os.path.basename(p)), signal.SIGTERM) for p in glob.glob(\"/proc/[0-9]*\") if os.path.exists(p + \"/environ\") and target in open(p + \"/environ\", \"rb\").read() and os.path.exists(p + \"/cmdline\") and ({filter_expr}) and not \"nori\" in open(p + \"/cmdline\", \"r\").read().split(\"\\0\")[0]]'"
        try:
            res = _ssh_run(node, cmd)
        except Exception as e:
            print(f"Error killing surface '{name}' on @{node}: {e}", file=sys.stderr)
            return False
        if res.returncode != 0:
            print(f"Warning: kill on @{node} exited {res.returncode}: {res.stderr.strip()}", file=sys.stderr)
        print(f"🧹 Killed surface '{name}' on remote node @{node} [{disp}]")
        return True

    for p in glob.glob("/proc/[0-9]*"):
        try:
            with open(f"{p}/environ", "rb") as ef:
                if target_env in ef.read():
                    cmdline_path = f"{p}/cmdline"
                    if os.path.exists(cmdline_path):
                        cmdline = open(cmdline_path, "r", errors="ignore").read()
                        if any(pat in cmdline for pat in patterns) and not cmdline.startswith("nori"):
                            pid = int(os.path.basename(p))
                            try:
                                os.kill(pid, signal.SIGTERM)
                                killed += 1
                            except OSError:
                                pass
        except Exception:
            continue
    if name == "voice-overlay" and killed == 0:
        # Environ scan misses sandboxed daemons; fall back to pidfile.
        for pid in _voice_overlay_pidfile_pids(patterns):
            try:
                os.kill(pid, signal.SIGTERM)
                killed += 1
            except OSError:
                pass
    print(f"🧹 Killed surface '{name}' on {disp} ({killed} process(es) terminated)")
    return True


def toggle_surface(name: str, slot: Optional[int] = None, node: Optional[str] = None) -> bool:
    """Toggles an individual surface on/off."""
    running, pids = is_surface_running(name, slot, node)
    if running:
        print(f"󰌢 Surface '{name}' is currently RUNNING (PID {pids}). Toggling OFF...")
        return kill_surface(name, slot, node)
    else:
        print(f"󰌢 Surface '{name}' is currently STOPPED. Toggling ON...")
        return spawn_surface(name, slot, node)


def _sidebar_live_detail(slot: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Live drawer state via the sidebar socket (None when unreachable).

    Local sockets only; remote nodes stream their own rendering through
    the node branch below. Best-effort: any failure degrades to None so
    process-level status never breaks on drawer IPC trouble.
    """
    try:
        from pixos.sidebar_cli import SidebarClient
    except Exception:
        return None
    try:
        runtime = _runtime_dir()
        if slot:
            sock = runtime / f"pixos-sidebar-wayland-nori-{slot}.sock"
        else:
            sock = runtime / "pixos-sidebar.sock"
        if not sock.exists():
            return None
        st = SidebarClient(sock_path=sock).get_status()
    except Exception:
        return None
    if not isinstance(st, dict) or not st.get("socket_online"):
        return None
    return {
        "state": st.get("state"),
        "active_plugin": st.get("active_plugin"),
        "side": st.get("side"),
        "browse_path": st.get("browse_path"),
        "browse_hidden": st.get("browse_hidden", False),
        "browse_query": st.get("browse_query", ""),
        "preview_visual": st.get("preview_visual", True),
        "preview_text": st.get("preview_text", True),
    }


def _display_suffix(slot: Optional[int]) -> str:
    """Per-compositor cache suffix (mirrors the dock's attribution)."""
    if slot:
        return f"-wayland-nori-{slot}"
    disp = os.environ.get("WAYLAND_DISPLAY", "")
    if disp and disp != "wayland-1":
        return f"-{disp}"
    return ""


def _read_json_cache(path: Path) -> Dict[str, Any]:
    try:
        if path.exists():
            data = json.loads(path.read_text())
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _read_dock_geom(monitor: Optional[str] = None,
                    slot: Optional[int] = None) -> Dict[str, Any]:
    """Last measured dock geometry ({} when unknown). Never raises."""
    suffix = _display_suffix(slot)
    home = Path.home()
    candidates = []
    if monitor:
        safe = str(monitor).replace("/", "_").replace(":", "_")
        candidates.append(home / ".cache" /
                          f"glasses-dock-geom-{safe}{suffix}.json")
    candidates.append(home / ".cache" / f"glasses-dock-geom{suffix}.json")
    for path in candidates:
        data = _read_json_cache(path)
        if not data:
            continue
        if monitor and path == candidates[-1]:
            if data.get("monitor_name") not in (None, monitor):
                continue
        return data
    return {}


def _read_pocket_geom(slot: Optional[int] = None) -> Dict[str, Any]:
    """Last measured pocket geometry ({} when unknown). Never raises."""
    suffix = _display_suffix(slot)
    name = f"niri-clip-pocket-geom{suffix}.json" if suffix else \
        "niri-clip-pocket-geom.json"
    return _read_json_cache(Path.home() / ".cache" / name)


def _read_pill_geom(slot: str,
                    nori_slot: Optional[int] = None) -> Dict[str, Any]:
    """One bottom-bar pill slot cache ({} when unknown). Never raises."""
    suffix = _display_suffix(nori_slot)
    return _read_json_cache(Path.home() / ".cache" /
                            f"bottom-bar-geom-{slot}{suffix}.json")


def _read_sidebar_file() -> Dict[str, Any]:
    """Sidebar drawer state file ({} when unknown). Never raises."""
    return _read_json_cache(Path.home() / ".config" / "pixos" /
                            "sidebar.json")


def _read_sidebar_geom(slot: Optional[int] = None) -> Dict[str, Any]:
    """Sidebar drawer state ({} when unknown). Prefers live socket."""
    try:
        st = _sidebar_live_detail(slot)
        if isinstance(st, dict):
            return st
    except Exception:
        pass
    return _read_sidebar_file()


def _query_niri_layers(slot: Optional[int] = None) -> List[Dict[str, Any]]:
    """Live layer surfaces via niri ([]) on any failure. Never raises."""
    env = dict(os.environ)
    if slot:
        env["WAYLAND_DISPLAY"] = f"wayland-nori-{slot}"
    try:
        proc = subprocess.run(["niri", "msg", "-j", "layers"],
                              capture_output=True, text=True,
                              timeout=10, env=env)
        if proc.returncode != 0:
            return []
        data = json.loads(proc.stdout or "[]")
        return [r for r in data if isinstance(r, dict)]
    except Exception:
        return []


def _format_geometry(name: str, manifest: Dict[str, Any],
                     layers: List[Dict[str, Any]],
                     slot: Optional[int] = None,
                     sidebar_state: Optional[Dict[str, Any]] = None) -> str:
    """One-line geometry for a RUNNING surface. Never raises, never blank."""
    try:
        layer = str(manifest.get("layer_shell", {}).get("layer",
                                                        "overlay")).lower()
        if name == "glasses-dock":
            g = _read_dock_geom(slot=slot)
            if g:
                w = g.get("width", "?")
                h = g.get("height", g.get("visual_height", "?"))
                side = g.get("side", "bottom")
                mon = g.get("monitor_name", "")
                return f"{w}x{h} {side} {mon}".strip()
        elif name == "pocket":
            g = _read_pocket_geom(slot=slot)
            if g:
                mon = (g.get("monitor") or {}).get("monitor_name", "")
                x = g.get("approx_x", "?")
                y = g.get("bottom_y", "?")
                return f"{g.get('w', '?')}x{g.get('h', '?')} @{x},{y} {mon}".strip()
        elif name == "sidebar":
            g = sidebar_state if sidebar_state is not None else _read_sidebar_geom(slot=slot)
            if g:
                state = g.get("state", "?")
                w = (g.get("expanded_width") if state == "expanded"
                     else g.get("collapsed_width"))
                if w is None:
                    w = g.get("arrow_width", g.get("rail_width", "?"))
                return f"{state} {w}px"
        elif name == "bottom-bar":
            pills = [_read_pill_geom(s, slot) for s in ("above", "below")]
            shown = [p for p in pills if p.get("visible")]
            if shown:
                p = shown[0]
                mod = f" {p.get('module')}" if p.get("module") else ""
                return (f"{p.get('slot', '?')} {p.get('width', '?')}x"
                        f"{p.get('height', '?')} m{p.get('margin', '?')} "
                        f"z{p.get('zone', '?')}{mod}")
            if any(pills):
                held = [f"{p.get('slot')}:z{p.get('zone', 0)}"
                        for p in pills if p.get("zone")]
                if held:
                    return f"quiet ({', '.join(held)} held)"
                return "quiet"
        for row in layers:
            ns = str(row.get("namespace", ""))
            want = str(manifest.get("layer_shell", {}).get(
                "namespace", f"pixos-{name}"))
            prefix = want.rstrip("$").rstrip(".*").lstrip("^")
            if prefix and ns.startswith(prefix):
                return f"{layer} {row.get('output', '?')}"
        return f"{layer} (unmapped)"
    except Exception:
        return "?"


def _attach_surface_overhead(results: List[Dict[str, Any]], slot: Optional[int]) -> None:
    """Fill cpu/rss per surface from the group-leader PID.

    Mutates entries in place. Surfaces with no sampled PID keep None.
    Overhead stays local: the remote node branch streams the node's own
    rendering, so its CLI samples its own /proc (never the caller's).
    """
    if sample_overhead is None:
        return
    tag = f"slot{slot}" if slot else "host"
    entries: Dict[str, Optional[int]] = {}
    for r in results:
        pids = [p for p in (r.get("pids") or []) if isinstance(p, int)]
        live = [p for p in pids if os.path.isdir(f"/proc/{p}")]
        entries[f"surface:{tag}:{r.get('name')}"] = min(live) if live else None
    try:
        samples, _ = sample_overhead(entries)
    except Exception:
        return
    for r in results:
        s = samples.get(f"surface:{tag}:{r.get('name')}") or {}
        r["cpu"] = s.get("cpu")
        r["rss"] = s.get("rss")


def status_surfaces(slot: Optional[int] = None, node: Optional[str] = None, as_json: bool = False):
    """Reports status of all SPI surfaces for a target slot or host."""
    if node:
        # Single remote call; stream the node's own rendering verbatim so
        # output never drifts from the remote CLI version.
        argv = ["status"]
        if slot:
            argv += ["--slot", str(slot)]
        if as_json:
            argv += ["--json"]
        try:
            res = subprocess.run(_proxy_cmd(node, argv))
            return res.returncode
        except Exception as e:
            print(f"Error querying surfaces on @{node}: {e}", file=sys.stderr)
            return 1
    manifests = discover_manifests()
    results = []
    disp = f"wayland-nori-{slot}" if slot else _host_display()
    procs = _scan_wayland_procs(disp)
    layers = [] if node else _query_niri_layers(slot)
    for m in manifests:
        name = m.get("name")
        running, pids = is_surface_running(name, slot, node, procs=procs)
        entry = {
            "name": name,
            "domain": m.get("domain", ""),
            "layer": m.get("layer_shell", {}).get("layer", "overlay"),
            "running": running,
            "pids": pids,
            "display": disp,
            "cpu": None,
            "rss": None,
            "geometry": ("-" if (not running or node or
                                      name == "sidebar")
                         else _format_geometry(name, m, layers, slot)),
        }
        if name == "sidebar" and running and not node:
            # One socket query feeds both detail and geometry; the
            # state file fills widths the socket omits.
            detail = _sidebar_live_detail(slot)
            if detail is not None:
                entry["detail"] = detail
                merged = dict(_read_sidebar_file())
                merged.update(detail)
            else:
                merged = _read_sidebar_file()
            entry["geometry"] = _format_geometry(
                name, m, layers, slot, sidebar_state=merged)
        results.append(entry)
    _attach_surface_overhead(results, slot)
    if as_json:
        print(json.dumps(results, indent=2))
        return 0
    print(f"\n{'NAME':<18} {'DOMAIN':<10} {'STATUS':<14} {'PIDS':<16} {'CPU':<8} {'MEM':<8} {'GEOMETRY':<28} {'DISPLAY'}")
    print("-" * 115)
    for r in results:
        status_str = "🟢 RUNNING" if r["running"] else "⚪ STOPPED"
        pids_str = ",".join(map(str, r["pids"])) if r["pids"] else "-"
        cpu_s = fmt_cpu(r["cpu"]) if fmt_cpu else "…"
        mem_s = fmt_rss(r["rss"]) if fmt_rss else "…"
        print(f"{r['name']:<18} {r['domain']:<10} {status_str:<14} {pids_str:<16} {cpu_s:<8} {mem_s:<8} {r['geometry']:<28} {r['display']}")
    for r in results:
        detail = r.get("detail")
        if not detail:
            continue
        bits = f"{detail.get('active_plugin', '?')} · {detail.get('state', '?')}"
        if detail.get("browse_path"):
            bits += f" · {detail['browse_path']}"
        print(f"  └─ sidebar live: {bits}")
    print()
    return 0


def _collect_head_rows(slot: Optional[int], node: Optional[str]) -> List[Dict[str, Any]]:
    """One head's surface rows with cpu/rss, local or remote.

    Local: evaluate in-process (own /proc). Remote: single SSH per head
    through the cached snapshot (rows already carry the node's overhead).
    """
    if node:
        snap = remote_status_snapshot(node, slot)
        rows = []
        for name, row in sorted(snap.items()):
            rows.append({
                "name": name,
                "domain": row.get("domain", ""),
                "running": bool(row.get("running", False)),
                "pids": [p for p in row.get("pids", []) if isinstance(p, int)],
                "display": row.get("display", ""),
                "cpu": row.get("cpu"),
                "rss": row.get("rss"),
            })
        return rows
    manifests = discover_manifests()
    rows = []
    disp = f"wayland-nori-{slot}" if slot else _host_display()
    procs = _scan_wayland_procs(disp)
    for m in manifests:
        name = m.get("name")
        running, pids = is_surface_running(name, slot, None, procs=procs)
        rows.append({
            "name": name,
            "domain": m.get("domain", ""),
            "running": running,
            "pids": pids,
            "display": disp,
            "cpu": None,
            "rss": None,
        })
    _attach_surface_overhead(rows, slot)
    return rows


def _discover_heads(node: Optional[str]) -> List[Optional[int]]:
    """Head list: host (None) + live slots, local or remote."""
    if node:
        try:
            res = _ssh_run(node, "ls /run/user/$(id -u)/wayland-nori-* 2>/dev/null")
            slots = []
            for tok in (res.stdout or "").split():
                try:
                    slots.append(int(tok.rsplit("-", 1)[1]))
                except (ValueError, IndexError):
                    continue
            return [None] + sorted(set(slots))
        except Exception:
            return [None]
    return [None] + discover_local_slots()


def status_all_heads(node: Optional[str] = None, as_json: bool = False):
    """Per-surface, per-head rollup: host + every live slot.

    JSON shape: [{"head": "host"|"slotN", "node": str|null, "surfaces": [...]}].
    """
    heads = _discover_heads(node)
    blocks = []
    for slot in heads:
        label = "host" if slot is None else f"slot{slot}"
        blocks.append({
            "head": label,
            "node": node,
            "surfaces": _collect_head_rows(slot, node),
        })
    if as_json:
        print(json.dumps(blocks, indent=2))
        return 0
    where = f" @{node}" if node else ""
    print(f"\n{'HEAD':<8} {'NAME':<16} {'STATUS':<12} {'PIDS':<14} {'CPU':<8} {'MEM':<8} {'DISPLAY'}")
    print("-" * 88)
    for b in blocks:
        for r in b["surfaces"]:
            status_str = "RUNNING" if r["running"] else "stopped"
            pids_str = ",".join(map(str, r["pids"])) if r["pids"] else "-"
            cpu_s = fmt_cpu(r["cpu"]) if fmt_cpu else "…"
            mem_s = fmt_rss(r["rss"]) if fmt_rss else "…"
            print(f"{b['head']:<8} {r['name']:<16} {status_str:<12} {pids_str:<14} {cpu_s:<8} {mem_s:<8} {r['display']}")
    print(f"(heads{where}: {', '.join(b['head'] for b in blocks)})\n")
    return 0


def deck_control(action: str, slot: Optional[int] = None, node: Optional[str] = None) -> bool:
    """Controls the full surface deck (start, stop, restart, toggle, status)."""
    target_slot = slot if slot is not None else 0
    disp = f"wayland-nori-{target_slot}" if target_slot > 0 else _host_display()
    if node:
        disp = f"{disp} on @{node}"
    deck = ["topbar", "glasses-dock", "pocket", "sidebar"]

    if action in ("start", "spawn"):
        if target_slot > 0 and not node:
            subprocess.run(["systemctl", "--user", "start", f"nori-surfaces@{target_slot}.service"], capture_output=True)
        return spawn_deck(slot=target_slot, node=node)
    elif action in ("stop", "kill"):
        if target_slot > 0 and not node:
            subprocess.run(["systemctl", "--user", "stop", f"nori-surfaces@{target_slot}.service"], capture_output=True)
        return kill_deck(slot=target_slot, node=node)
    elif action == "restart":
        deck_control("stop", slot=target_slot, node=node)
        time.sleep(0.5)
        return deck_control("start", slot=target_slot, node=node)
    elif action == "toggle":
        any_running = False
        for s in deck:
            run, _ = is_surface_running(s, slot=target_slot, node=node)
            if run:
                any_running = True
                break
        if any_running:
            print(f"󰌢 Deck on {disp} has active surfaces. Toggling OFF...")
            return deck_control("stop", slot=target_slot, node=node)
        else:
            print(f"󰌢 Deck on {disp} is stopped (0 surfaces). Toggling ON...")
            return deck_control("start", slot=target_slot, node=node)
    elif action == "status":
        running_count = 0
        for s in deck:
            run, _ = is_surface_running(s, slot=target_slot, node=node)
            if run:
                running_count += 1
        if running_count == len(deck):
            print(f"🟢 Deck on {disp} is fully ACTIVE ({running_count}/{len(deck)} surfaces running)")
        elif running_count > 0:
            print(f"🟡 Deck on {disp} is DEGRADED ({running_count}/{len(deck)} surfaces running)")
        else:
            print(f"⚪ Deck on {disp} is STOPPED (0 surfaces running — Bare Agent Mode)")
        return True
    else:
        print(f"Error: Unknown deck action '{action}'. Choices: start, stop, restart, toggle, status", file=sys.stderr)
        return False


def cmd_list(args):
    manifests = discover_manifests()
    if args.json:
        print(json.dumps(manifests, indent=2))
        return 0

    print(f"\n{'NAME':<18} {'DOMAIN':<8} {'LAYER':<10} {'HOTKEY':<14} {'NAMESPACE':<22} {'PATH'}")
    print("-" * 95)
    for m in manifests:
        name = m.get("name", "")
        domain = m.get("domain", "")
        ls = m.get("layer_shell", {})
        layer = ls.get("layer", "overlay")
        ns = ls.get("namespace", f"pixos-{name}")
        ergo = m.get("ergonomics", {})
        hotkey = ergo.get("canonical_hotkey", "-")
        rel_path = os.path.relpath(m.get("_path", ""), str(REPO_ROOT))
        print(f"{name:<18} {domain:<8} {layer:<10} {hotkey:<14} {ns:<22} {rel_path}")
    print()
    return 0


# --- test-surface: temporary per-head diagnostic surfaces -----------------
def _ts_dir() -> Path:
    d = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "atop-test-surface"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ts_pidfiles(slot: int) -> List[Path]:
    return sorted(_ts_dir().glob(f"slot{slot}-head*.pid"))


def _ts_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, ValueError):
        return False
    except PermissionError:
        return True


def _ts_active(slot: int) -> bool:
    for pf in _ts_pidfiles(slot):
        try:
            if _ts_alive(int(pf.read_text().strip())):
                return True
        except (OSError, ValueError):
            pass
    return False


def test_surface_start(slot: int, ttl: float = 300.0, keep_deck: bool = False,
                       auto_restore: bool = True, persist: bool = False) -> bool:
    """Replace a local slot's surfaces with one loud test surface per head.

    Descriptives are read in-process from Niri IPC and runtime state. The previous
    deck is restored by `test_surface_stop` (or automatically after ``ttl`` seconds
    unless ``persist=True``).
    """
    if slot <= 0:
        print("test-surface covers nori slots only (host deck is never torn down).", file=sys.stderr)
        return False
    try:
        from nori_viewer import get_physical_outputs, get_slot_outputs, _trim_extra_slot_heads, load_head_elections
        phys = get_physical_outputs()
        max_elected = max(
            (int(e.get("elected_head") or 0) for e in load_head_elections() if e.get("follow_mod_z", True)),
            default=0,
        )
        target_heads = max(len(phys), max_elected)
        if target_heads > 0:
            slot_outs = get_slot_outputs(slot)
            if len(slot_outs) > target_heads:
                _trim_extra_slot_heads(slot, target_heads, existing_outputs=slot_outs)
    except Exception:
        pass
    atop = Path(__file__).resolve().parent / "atop"
    try:
        res = subprocess.run([sys.executable, str(atop), "heads", str(slot)],
                             capture_output=True, text=True, timeout=20)
        data = json.loads(res.stdout)
    except Exception as e:
        print(f"atop heads failed: {e}", file=sys.stderr)
        return False
    heads = [h for h in data.get("heads", [])]
    if not heads:
        print(f"Slot {slot} has no heads (is nori@{slot} running?).", file=sys.stderr)
        return False

    test_surface_stop(slot, restore=False, quiet=True)
    deck_was_active = False
    if not keep_deck:
        r = subprocess.run(["systemctl", "--user", "is-active", f"nori-surfaces@{slot}.service"],
                           capture_output=True, text=True)
        deck_was_active = r.stdout.strip() == "active"
        subprocess.run(["systemctl", "--user", "stop", f"nori-surfaces@{slot}.service"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        kill_deck(slot)
    (_ts_dir() / f"slot{slot}.json").write_text(json.dumps(
        {"deck_was_active": deck_was_active, "keep_deck": keep_deck, "ts": time.time()}))

    disp = f"wayland-nori-{slot}"
    surf = Path(__file__).resolve().parent / "head_card_surface.py"
    env = dict(os.environ, WAYLAND_DISPLAY=disp)
    for h in heads:
        pidfile = _ts_dir() / f"slot{slot}-head{h['head']}.pid"
        log = open(f"/tmp/atop-test-surface-s{slot}-h{h['head']}.log", "w")
        cmd = [sys.executable, str(surf), "--slot", str(slot), "--head", str(h["head"]),
               "--output", h["output"], "--ttl", str(ttl), "--pidfile", str(pidfile)]
        if persist:
            cmd.append("--persist")
        proc = subprocess.Popen(
            cmd,
            env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        pidfile.write_text(str(proc.pid))
        print(f"🧪 test-surface head {h['head']} ({h['output']}) pid {proc.pid} on {disp}")
    # Self-restore: a detached reaper so the deck always comes back.
    if auto_restore and not keep_deck and deck_was_active and not persist:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "test-surface-restore",
             "--slot", str(slot), "--after", str(ttl + 2)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True


def test_surface_stop(slot: int, restore: bool = True, quiet: bool = False) -> bool:
    """Remove test surfaces and (optionally) restore the slot's normal deck."""
    killed = 0
    for pf in _ts_pidfiles(slot):
        try:
            pid = int(pf.read_text().strip())
        except (OSError, ValueError):
            pid = 0
        try:
            pf.unlink()
        except OSError:
            pass
        if pid and _ts_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
                killed += 1
            except OSError:
                pass
    meta = _ts_dir() / f"slot{slot}.json"
    deck_was_active = False
    try:
        deck_was_active = bool(json.loads(meta.read_text()).get("deck_was_active"))
    except Exception:
        pass
    if restore and meta.exists():
        meta.unlink()
        if deck_was_active:
            subprocess.run(["systemctl", "--user", "start", f"nori-surfaces@{slot}.service"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ensure_deck(slot=slot)
        else:
            ensure_slot_menu_daemon(slot)
        ensure_slot_search_daemon(slot)
    if not quiet:
        print(f"🧪 removed {killed} test-surface(s) on slot {slot}"
              + ("; deck restored" if restore and deck_was_active else ""))
    return True


def test_surface_status(slot: Optional[int] = None) -> bool:
    found = False
    for pf in sorted(_ts_dir().glob("slot*-head*.pid")):
        if slot is not None and not pf.name.startswith(f"slot{slot}-"):
            continue
        try:
            pid = int(pf.read_text().strip())
        except (OSError, ValueError):
            continue
        found = True
        print(f"{pf.stem}: pid {pid} {'alive' if _ts_alive(pid) else 'dead'}")
    if not found:
        print("no test-surfaces running")
    return True


def _idle_state_path() -> Path:
    return _runtime_dir() / "pixos-slot-idle.json"


def _load_idle_state() -> dict:
    p = _idle_state_path()
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_idle_state(data: dict) -> None:
    p = _idle_state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def _active_local_slot() -> Optional[int]:
    try:
        import nori_viewer
        st = nori_viewer.load_state()
        if st.get("remote_host") is None and st.get("active_slot"):
            return int(st["active_slot"])
    except Exception:
        pass
    return None


def _despawn_slot(slot: int) -> bool:
    """Cleanly stop test surfaces and systemd units for an idle local slot."""
    test_surface_stop(slot, restore=False, quiet=True)
    stop_slot_menu_daemon(slot)
    stop_slot_search_daemon(slot)
    for unit in (f"nori-surfaces@{slot}.service", f"nori@{slot}.service"):
        subprocess.run(["systemctl", "--user", "thaw", unit],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    res = subprocess.run(["systemctl", "--user", "stop", f"nori@{slot}.service"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return res.returncode == 0


def reap_idle_slots(
    ttl_s: Optional[float] = None,
    dry_run: bool = False,
    now: Optional[float] = None,
) -> dict:
    """Despawn local slots > 0 that hold only PiX OS surfaces past ``ttl_s``.

    Protects:
    - The currently attached local slot (``active_slot``)
    - Any slot with an active agent lease in ``HeadLeaseManager`` (claim lock)
    - Any slot with non-deck windows, user surfaces, or warm-followup state
    Also ensures any actively leased local slot whose socket is missing stays
    spawned until the agent releases or de-spawns.
    """
    effective_ttl = float(
        ttl_s if ttl_s is not None else os.environ.get("PIXOS_SLOT_IDLE_TTL_S", "180")
    )
    ts_now = float(now if now is not None else time.time())
    idle_map = _load_idle_state()
    attached_slot = _active_local_slot()

    hlm = None
    try:
        cli_src = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "cli", "src"))
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        from display.lease import HeadLeaseManager
        hlm = HeadLeaseManager()
    except Exception:
        hlm = None

    import surface_provenance as _sp
    prov_data = _sp.load_provenance()

    live_slots = set(discover_local_slots())
    # Ensure any active agent-leased slot stays spawned until agent de-spawns.
    spawned_claimed = []
    if hlm is not None:
        for hd in hlm.list_heads(max_head=32, include_host=False):
            s = int(hd["head"])
            if hd.get("lease") is not None and s not in live_slots:
                if not dry_run:
                    subprocess.Popen(
                        ["systemctl", "--user", "start", "--no-block", f"nori@{s}.service"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                spawned_claimed.append(s)

    reaped = []
    protected = {}
    idle_tracking = {}
    for s in sorted(live_slots):
        if s <= 0:
            continue
        key = str(s)
        if attached_slot == s:
            idle_map.pop(key, None)
            protected[s] = "attached"
            continue
        if _ts_active(s):
            idle_map.pop(key, None)
            protected[s] = "test-surface"
            continue
        lease = hlm.get_lease(s) if hlm is not None else None
        wins = _sp.query_slot_windows(s)
        ev = _sp.evaluate_slot_need(
            s, node="local", windows=wins, lease=lease, provenance_data=prov_data
        )
        cls = ev.get("classification")
        if cls != "unneeded" or ev.get("warm"):
            idle_map.pop(key, None)
            protected[s] = cls or "busy"
            continue

        since = idle_map.get(key)
        if since is None:
            idle_map[key] = ts_now
            idle_tracking[s] = 0.0
            continue
        age = ts_now - float(since)
        if age >= effective_ttl:
            if not dry_run:
                _despawn_slot(s)
                idle_map.pop(key, None)
            reaped.append(s)
        else:
            idle_tracking[s] = round(age, 1)

    for key in list(idle_map.keys()):
        try:
            if int(key) not in live_slots:
                idle_map.pop(key, None)
        except ValueError:
            idle_map.pop(key, None)

    if not dry_run:
        _save_idle_state(idle_map)

    return {
        "ok": True,
        "ttl_s": effective_ttl,
        "dry_run": dry_run,
        "reaped": reaped,
        "protected": protected,
        "idle_ages_s": idle_tracking,
        "spawned_claimed": spawned_claimed,
    }


def main():
    parser = argparse.ArgumentParser(description="PiX OS Surface Provider Interface (SPI) Manager")
    sub = parser.add_subparsers(dest="sub", required=True)

    lp = sub.add_parser("list", help="List registered desktop surfaces")
    lp.add_argument("--json", action="store_true", help="Output JSON format")

    stp = sub.add_parser("status", help="Show active status of surfaces on a slot or host")
    stp.add_argument("--slot", type=int, default=None, help="Target nori slot ID")
    stp.add_argument("--node", default=None, help="Target remote node alias")
    stp.add_argument("--json", action="store_true", help="Output JSON format")
    stp.add_argument("--all", action="store_true", help="All heads: host + live slots (node's heads with --node)")

    sub.add_parser("validate", help="Validate surface manifests against SPI schema")
    sub.add_parser("sync", help="Synchronize manifests into nori layer-rules and systemd")

    sp = sub.add_parser("spawn", help="Spawn a surface into a target nori socket or node")
    sp.add_argument("name", help="Surface name (e.g. glasses-dock, pocket, topbar)")
    sp.add_argument("--slot", type=int, default=None, help="Target nori slot ID")
    sp.add_argument("--node", default=None, help="Target remote node alias")

    kp = sub.add_parser("kill", help="Kill an individual surface on a target nori slot or node")
    kp.add_argument("name", help="Surface name (e.g. glasses-dock, pocket, topbar)")
    kp.add_argument("--slot", type=int, default=None, help="Target nori slot ID")
    kp.add_argument("--node", default=None, help="Target remote node alias")

    tp = sub.add_parser("toggle", help="Toggle an individual surface on/off on a target slot or node")
    tp.add_argument("name", help="Surface name (e.g. glasses-dock, pocket, topbar)")
    tp.add_argument("--slot", type=int, default=None, help="Target nori slot ID")
    tp.add_argument("--node", default=None, help="Target remote node alias")

    dp = sub.add_parser("deck", help="Manage full surface deck (start, stop, restart, toggle, status)")
    dp.add_argument("action", choices=["start", "stop", "restart", "toggle", "status"], help="Deck action")
    dp.add_argument("--slot", type=int, default=None, help="Target nori slot ID")
    dp.add_argument("--node", default=None, help="Target remote node alias")

    # Backward compatibility
    trp = sub.add_parser("test-surface-restore", help=argparse.SUPPRESS)
    trp.add_argument("--slot", type=int, required=True)
    trp.add_argument("--after", type=float, default=0.0)

    tsp = sub.add_parser("test-surface", help="Manage per-head test-surface cards on a nori slot")
    tsp.add_argument("action", choices=["start", "stop", "status"], help="Test-surface action")
    tsp.add_argument("--slot", type=int, default=None, help="Target nori slot ID")
    tsp.add_argument("--ttl", type=float, default=300.0, help="Auto-expire TTL in seconds (default 300.0)")
    tsp.add_argument("--persist", action="store_true", help="Keep diagnostic cards alive indefinitely (disables TTL auto-expire)")
    tsp.add_argument("--keep-deck", action="store_true", help="Do not stop the slot's surface deck")
    tsp.add_argument("--no-restore", action="store_true", help="Do not spawn a detached restore reaper")

    sdp = sub.add_parser("spawn-deck", help="Spawn full core surface deck into a target nori slot or node")
    sdp.add_argument("--slot", type=int, default=None, help="Target nori slot ID")
    sdp.add_argument("--node", default=None, help="Target remote node alias")

    kdp = sub.add_parser("kill-deck", help="Clean up surfaces tied to a specific nori slot")
    kdp.add_argument("--slot", type=int, required=True, help="Target nori slot ID")
    kdp.add_argument("--node", default=None, help="Target remote node alias")

    edp = sub.add_parser("ensure-deck", help="Respawn missing core-deck surfaces (never kills; skips frozen/missing slots)")
    edp.add_argument("--slot", type=int, default=None, help="Target nori slot ID")
    edp.add_argument("--node", default=None, help="Target remote node alias")
    edp.add_argument("--all", action="store_true", help="Ensure all slots with live compositor sockets")

    rip = sub.add_parser("reap-idle", help="Despawn idle local slots containing only PiX OS surfaces past TTL")
    rip.add_argument("--ttl", type=float, default=None, help="Idle timeout seconds (default PIXOS_SLOT_IDLE_TTL_S or 180)")
    rip.add_argument("--dry-run", action="store_true", help="Report eligible slots without stopping them")
    rip.add_argument("--json", action="store_true", help="Output JSON")

    args = parser.parse_args()

    if args.sub == "list":
        return cmd_list(args)
    elif args.sub == "status":
        if args.all:
            return status_all_heads(node=args.node, as_json=args.json)
        return status_surfaces(slot=args.slot, node=args.node, as_json=args.json)
    elif args.sub == "validate":
        ok = validate_manifests()
        return 0 if ok else 1
    elif args.sub == "sync":
        sync_surfaces()
        return 0
    elif args.sub == "spawn":
        ok = spawn_surface(args.name, slot=args.slot, node=args.node)
        return 0 if ok else 1
    elif args.sub == "kill":
        ok = kill_surface(args.name, slot=args.slot, node=args.node)
        return 0 if ok else 1
    elif args.sub == "toggle":
        ok = toggle_surface(args.name, slot=args.slot, node=args.node)
        return 0 if ok else 1
    elif args.sub == "deck":
        ok = deck_control(args.action, slot=args.slot, node=args.node)
        return 0 if ok else 1
    elif args.sub == "spawn-deck":
        ok = spawn_deck(slot=args.slot, node=args.node)
        return 0 if ok else 1
    elif args.sub == "kill-deck":
        ok = kill_deck(slot=args.slot, node=args.node)
        return 0 if ok else 1
    elif args.sub == "test-surface-restore":
        time.sleep(max(0.0, args.after))
        test_surface_stop(args.slot, restore=True, quiet=True)
        return 0
    elif args.sub == "test-surface":
        if args.action == "status":
            return 0 if test_surface_status(slot=args.slot) else 1
        if args.slot is None:
            print("test-surface start/stop requires --slot N", file=sys.stderr)
            return 2
        if args.action == "start":
            ok = test_surface_start(
                args.slot, ttl=args.ttl, keep_deck=args.keep_deck,
                auto_restore=not args.no_restore, persist=args.persist,
            )
            return 0 if ok else 1
        ok = test_surface_stop(args.slot, restore=True)
        return 0 if ok else 1
    elif args.sub == "ensure-deck":
        if args.all and not args.node:
            ok = True
            for slot in discover_local_slots():
                if not ensure_deck(slot=slot):
                    ok = False
            if os.environ.get("PIXOS_SLOT_AUTO_REAP", "1") != "0":
                res = reap_idle_slots()
                for rs in res.get("reaped") or []:
                    print(f"🧹 Reaped idle Slot {rs} (only PiX OS surfaces, past TTL)")
            return 0 if ok else 1
        if args.slot is None:
            print("ensure-deck requires --slot N or --all", file=sys.stderr)
            return 2
        ok = ensure_deck(slot=args.slot, node=args.node)
        return 0 if ok else 1
    elif args.sub == "reap-idle":
        res = reap_idle_slots(ttl_s=args.ttl, dry_run=args.dry_run)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"reap-idle (ttl={res['ttl_s']}s, dry_run={res['dry_run']}): "
                f"reaped={res['reaped']} protected={res['protected']} idle={res['idle_ages_s']}"
            )
        return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
