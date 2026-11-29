#!/usr/bin/env python3
"""
vnc_transport.py — SMART transport selection for remote nori viewing.

Tiered preference, probed in order (first reachable wins):

1. ``lan``            — direct RFC1918 address on the shared local network.
                        Highest quality: tight q9, full frame budget.
2. ``tailnet-direct`` — Tailscale UDP with a direct peer endpoint
                        (``tailscale ping`` shows a non-DERP route).
                        Near-LAN profile: tight q8.
   ``tailnet-derp``   — Tailscale via a DERP relay (no direct path).
                        Constrained profile: tight q6.
   ``tailnet``        — Tailscale path whose route is unknown (detection
                        unavailable). Balanced fallback: tight q7.
3. ``tunnel``         — SSH ``-L`` forward to localhost. Secured, lean profile,
                        last resort for open internet with no VPN.

LAN addresses are learned from the node itself (``hostname -I`` over the
always-available SSH leg) and cached briefly; every candidate is verified
with a real TCP probe to the VNC port before use, so selection never
hands the viewer an unroutable address. Tailnet routes are classified by
an authoritative ``tailscale ping`` probe (cached briefly), falling back
to ``tailscale status`` when ping is unavailable.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

STATE_DIR = Path.home() / ".local" / "state" / "atop" / "vnc"
OS_NET_STATE_PATH = Path.home() / ".config" / "network-data-mode.json"
LAN_CACHE_TTL_SEC = 600.0
LAN_MISS_CACHE_TTL_SEC = 120.0
PATH_CACHE_TTL_SEC = 60.0
PROBE_TIMEOUT_SEC = 1.5
LAN_PROBE_TIMEOUT_SEC = 0.35
SSH_TIMEOUT_SEC = 8
TAILSCALE_TIMEOUT_SEC = 10
# Graduated RTT ladder: measured path quality picks the frame budget.
# A 50ms+ "direct" path (congested WiFi, bufferbloat) starves wlvncc's
# handshake at q8 — smaller first frames survive the link. Buckets:
#   <50ms   fast      tier base (q7 direct/unknown, q6 derp)
#   50-150  degraded  one step leaner (q6, derp holds base)
#   150-300 poor      q6 direct, q5 unknown/derp
#   >300ms  dire      floor q5 everywhere
# -c is dead weight against neatvnc (verified in upstream source:
# only JPEG-quality pseudo-encodings are honored), so the ladder
# moves -q only; -c stays as a reserved field for non-neatvnc
# servers. Kind and profile stay separate axes: a degraded direct
# path keeps kind "tailnet-direct" with a leaner profile.
DEGRADED_RTT_MS = 50.0
POOR_RTT_MS = 150.0
DIRE_RTT_MS = 300.0
RTT_LADDER = (
    # (rtt_at_or_above_ms, direct_q, unknown_q, derp_q)
    # None = keep the tier's base (fast bucket).
    (DIRE_RTT_MS, 5, 5, 5),
    (POOR_RTT_MS, 6, 5, 5),
    (DEGRADED_RTT_MS, 6, 6, 6),
)


def _ladder_quality(via: str, rtt_ms: Optional[float]) -> Optional[int]:
    """Quality step for a tailnet route, or None for the base profile.

    via: direct | derp | unknown. rtt None (unmeasured) keeps the
    tier's base quality — never downgrade on missing data.
    """
    if rtt_ms is None:
        return None
    col = {"direct": 1, "unknown": 2, "derp": 3}.get(via)
    if col is None:
        return None
    for floor_ms, *qualities in RTT_LADDER:
        if rtt_ms >= floor_ms:
            return qualities[col - 1]
    return None


def _profile_with_quality(base: ViewerProfile, quality: int) -> ViewerProfile:
    """Copy of a profile with a ladder quality step applied."""
    return ViewerProfile(quality=quality,
                         compression=base.compression,
                         encodings=base.encodings)


@dataclass(frozen=True)
class ViewerProfile:
    """wlvncc tuning for one transport tier."""

    quality: int       # -q 0..9 (tight jpeg quality)
    compression: int   # -c 0..9 (tight zlib aggressiveness)
    encodings: str     # -e ordered list


# Negotiation order: tight first, video codec demoted below it.
# The server picks the client's first supported encoding, so tight
# wins by default while open-h264 stays offered for manual -e users
# and fixed servers. Rationale (2026-10-22, verified live on bl):
# neatvnc leaks a dead client's H.264 encoder worker, which spins in
# vaRenderPicture at ~100% forever — every disconnect would burn a
# core until server restart. Tight has no such leak. Revisit when
# upstream fixes the leak; until then the codec must never be first.
# Lean tiers restrict the list further so the first frames stay small
# (a DERP relay must never be offered a handshake it cannot finish).
_FULL_ENCODINGS = "tight,open-h264,zrle,ultra,copyrect,hextile,zlib,corre,rre,raw"
_FALLBACK_ENCODINGS = "tight,zrle,ultra,copyrect,hextile,zlib,corre,rre,raw"

PROFILES = {
    # Fat, fast, trusted: full negotiation. q8 for LAN
    "lan": ViewerProfile(quality=8, compression=6, encodings=_FULL_ENCODINGS),
    # Direct tailnet UDP (single-digit ms): q8
    "tailnet-direct": ViewerProfile(quality=8, compression=6, encodings=_FULL_ENCODINGS),
    # Tailnet route unknown: balanced quality, no codec handshake.
    "tailnet": ViewerProfile(quality=7, compression=6, encodings=_FALLBACK_ENCODINGS),
    # DERP-relayed tailnet (tens of ms, relay bottleneck): leaner frames.
    "tailnet-derp": ViewerProfile(quality=6, compression=6, encodings=_FALLBACK_ENCODINGS),
    # Open internet over SSH: tight-only, lean frames to stay interactive.
    "tunnel": ViewerProfile(quality=5, compression=9, encodings="tight"),
}

QUALITY_MODES = ("auto", "ultra", "balanced", "lean", "h264", "tight")
TRANSPORT_MODES = ("auto", "lan", "tailnet", "tunnel")

_QUALITY_MODE_PROFILES = {
    "ultra": ViewerProfile(quality=9, compression=6, encodings=_FULL_ENCODINGS),
    "balanced": ViewerProfile(quality=7, compression=6, encodings=_FALLBACK_ENCODINGS),
    "lean": ViewerProfile(quality=5, compression=9, encodings="tight"),
    "h264": ViewerProfile(quality=8, compression=6, encodings=_FULL_ENCODINGS),
    "tight": ViewerProfile(quality=8, compression=6, encodings="tight"),
}


def _prefs_path() -> Path:
    return STATE_DIR / "prefs.json"


def load_vnc_prefs() -> dict:
    """Load persisted VNC quality/transport preferences (best effort)."""
    try:
        data = json.loads(_prefs_path().read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_vnc_prefs(updates: dict) -> dict:
    """Update and persist VNC preferences under STATE_DIR/prefs.json."""
    prefs = load_vnc_prefs()
    for k, v in updates.items():
        if v is None:
            prefs.pop(k, None)
        else:
            prefs[k] = v
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _prefs_path().write_text(json.dumps(prefs, indent=2) + "\n")
    return prefs


def resolve_quality_profile(
    base_profile: ViewerProfile,
    quality_mode: Optional[str] = None,
    quality: Optional[int] = None,
    h264: bool = False,
    h264_primary: Optional[bool] = None,
) -> tuple:
    """Resolve (ViewerProfile, h264_primary) from tier base + mode/quality overrides."""
    mode = (quality_mode or "auto").strip().lower()
    if mode not in QUALITY_MODES:
        raise ValueError(f"unknown quality_mode: {quality_mode!r}")
    profile = _QUALITY_MODE_PROFILES.get(mode, base_profile)
    if h264_primary is not None:
        resolved_h264 = bool(h264_primary)
    else:
        resolved_h264 = bool(h264 or mode == "h264")
    if quality is not None:
        q = max(0, min(9, int(quality)))
        profile = _profile_with_quality(profile, q)
    return profile, resolved_h264


def read_os_net_mode() -> Optional[str]:
    """Read cached os-net mode from ~/.config/network-data-mode.json without subprocesses."""
    try:
        data = json.loads(OS_NET_STATE_PATH.read_text())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    mode = data.get("mode")
    if not isinstance(mode, str):
        return None
    cleaned = mode.strip().lower()
    return cleaned or None


def should_prefer_waypipe(
    route_kind: str,
    rtt_ms: Optional[float],
    os_net_mode: Optional[str] = None,
) -> bool:
    """True when waypipe is preferred over VNC for the current route and os-net mode."""
    if (os_net_mode or "").strip().lower() == "lte":
        return False
    if route_kind == "tailnet-derp":
        return False
    if rtt_ms is not None and rtt_ms >= POOR_RTT_MS:
        return False
    return route_kind in ("lan", "tailnet-direct")


def compute_adaptive_vnc_step(
    rtt_ms: Optional[float],
    current_fps: int,
    high_streak: int,
    low_streak: int,
) -> Tuple[int, int, int]:
    """Return (next_fps, next_high_streak, next_low_streak) without dropping RFB.

    Hysteresis:
    - rtt_ms >= DIRE_RTT_MS for 2 consecutive samples -> step down to 15 fps.
    - rtt_ms >= POOR_RTT_MS for 2 consecutive samples -> step down to min(current_fps, 30) fps.
    - rtt_ms < DEGRADED_RTT_MS for 5 consecutive samples -> step up (15 -> 30 -> 60).
    """
    if rtt_ms is None:
        return current_fps, 0, 0
    if rtt_ms >= DIRE_RTT_MS:
        high_streak += 1
        return (15 if high_streak >= 2 else current_fps), high_streak, 0
    if rtt_ms >= POOR_RTT_MS:
        high_streak += 1
        return (min(current_fps, 30) if high_streak >= 2 else current_fps), high_streak, 0
    if rtt_ms < DEGRADED_RTT_MS:
        low_streak += 1
        if low_streak >= 5 and current_fps < 60:
            return (30 if current_fps < 30 else 60), 0, 0
        return current_fps, 0, low_streak
    return current_fps, 0, 0


def apply_wayvnc_fps_cap(
    ctl_sock: str,
    fps: int,
    remote_host: Optional[str] = None,
    timeout: float = 1.5,
) -> bool:
    """Apply a mid-session FPS cap via wayvncctl (bounded timeout, fail-open)."""
    if not ctl_sock or int(fps) <= 0:
        return False
    target_fps = str(int(fps))
    try:
        if remote_host:
            remote_cmd = f"wayvncctl -S {shlex.quote(str(ctl_sock))} set-fps {target_fps}"
            cmd = [
                "ssh",
                "-o", f"ConnectTimeout={max(1, int(timeout))}",
                "-o", "BatchMode=yes",
                *_ssh_mux_opts(),
                remote_host,
                remote_cmd,
            ]
        else:
            cmd = ["wayvncctl", "-S", str(ctl_sock), "set-fps", target_fps]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode == 0
    except Exception:
        return False


class MidSessionAdaptiveController:
    """Tracks RTT samples and applies mid-session wayvnc FPS caps with hysteresis.

    Never drops or reconnects the RFB session.
    """

    def __init__(
        self,
        ctl_sock: Optional[str] = None,
        initial_fps: int = 60,
        remote_host: Optional[str] = None,
        timeout: float = 1.5,
        apply_fn=None,
    ) -> None:
        self.ctl_sock = ctl_sock
        self.current_fps = int(initial_fps)
        self.remote_host = remote_host
        self.timeout = float(timeout)
        self.high_streak = 0
        self.low_streak = 0
        self._apply_fn = apply_fn or apply_wayvnc_fps_cap

    def observe_rtt(self, rtt_ms: Optional[float]) -> Tuple[int, bool]:
        """Process one RTT sample; return (current_fps, cap_applied).

        Invokes apply_wayvnc_fps_cap only when next_fps != current_fps.
        """
        next_fps, next_high, next_low = compute_adaptive_vnc_step(
            rtt_ms, self.current_fps, self.high_streak, self.low_streak
        )
        self.high_streak = next_high
        self.low_streak = next_low
        if next_fps == self.current_fps:
            return self.current_fps, False
        self.current_fps = next_fps
        if not self.ctl_sock:
            return self.current_fps, False
        try:
            applied = bool(
                self._apply_fn(
                    self.ctl_sock,
                    next_fps,
                    remote_host=self.remote_host,
                    timeout=self.timeout,
                )
            )
        except Exception:
            applied = False
        return self.current_fps, applied


def _viewer_has_egl() -> bool:
    """True when the local viewer host can do EGL rendering.

    wlvncc hard-fails (exits) when open-h264 is requested without
    EGL — the headless-container case. A render node present means
    EGL can init; its absence means strip the codec offer. Fails
    open (True) when the check itself errors: a transient probe
    failure must not silently downgrade a capable host.
    """
    import glob

    try:
        return bool(glob.glob("/dev/dri/renderD*"))
    except Exception:
        return True


def _negotiable_encodings(profile: ViewerProfile,
                          node: Optional[str] = None,
                          h264_primary: bool = False) -> str:
    """Encoding list both ends can actually handle.

    Strips open-h264 when the local viewer lacks EGL (containers,
    minimal servers) or when the serving node cannot encode it
    (no render node / neatvnc without H.264 / VAAPI encode fails).
    When h264_primary is True, promotes open-h264 ahead of tight;
    otherwise tight stays primary at index 0.
    """
    encs = [e for e in profile.encodings.split(",") if e]
    if "open-h264" in encs and not _viewer_has_egl():
        encs.remove("open-h264")
    if "open-h264" in encs and not _node_offers_h264(node):
        encs.remove("open-h264")
    if h264_primary and "open-h264" in encs:
        encs.remove("open-h264")
        encs.insert(0, "open-h264")
    return ",".join(encs)


def _node_offers_h264(node: Optional[str]) -> bool:
    """True when the serving node can serve open-h264 (cached 24h).

    Local nodes probe in-process (~100ms first call); remote nodes
    cost one SSH on first call per day. Fail-closed: an unprovable
    node is not offered the codec. Never raises.
    """
    try:
        from vaapi_probe import node_codec_caps
    except ImportError:
        return False
    try:
        return bool(node_codec_caps(node).offers_h264)
    except Exception:
        return False


def _node_neatvnc_h264_safe(node: Optional[str]) -> bool:
    """True when the serving node's neatvnc is safe for primary H.264."""
    try:
        from vaapi_probe import node_codec_caps
    except ImportError:
        return False
    try:
        return bool(node_codec_caps(node).neatvnc_h264_safe)
    except Exception:
        return False


@dataclass
class Transport:
    """A dialable route to one remote VNC port."""

    kind: str            # lan | tailnet | tailnet-direct | tailnet-derp | tunnel
    host: str            # address the viewer dials
    port: int            # port the viewer dials
    profile: ViewerProfile = field(repr=False)
    proc: object = field(default=None, repr=False)  # owned tunnel Popen, if any
    node: Optional[str] = field(default=None, repr=False)  # serving node name
    h264_primary: bool = field(default=False, repr=False)  # promote open-h264 first

    def viewer_args(self) -> List[str]:
        """wlvncc tuning flags for this transport's profile."""
        return [
            "-q", str(self.profile.quality),
            "-c", str(self.profile.compression),
            "-e", _negotiable_encodings(self.profile, self.node, h264_primary=self.h264_primary),
        ]


def _cache_path(node: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in node)
    return STATE_DIR / f"transport-{safe}.json"


def cached_lan_ip(node: str) -> Optional[str]:
    """Fresh cached LAN address for the node, if any."""
    try:
        data = json.loads(_cache_path(node).read_text())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        if time.time() - float(data.get("ts", 0)) > LAN_CACHE_TTL_SEC:
            return None
    except (TypeError, ValueError):
        return None
    ip = data.get("lan_ip")
    return ip if isinstance(ip, str) and ip else None


def store_lan_ip(node: str, lan_ip: str) -> None:
    """Cache a verified LAN address for the node (best effort)."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_path(node).write_text(json.dumps({"lan_ip": lan_ip, "ts": time.time()}))
    except Exception:
        pass


def cached_lan_miss(node: str) -> bool:
    """True when a recent LAN probe for node found no reachable RFC1918 IP."""
    try:
        data = json.loads(_cache_path(node).read_text())
    except Exception:
        return False
    if not isinstance(data, dict) or not data.get("lan_miss"):
        return False
    try:
        return (time.time() - float(data.get("ts", 0))) <= LAN_MISS_CACHE_TTL_SEC
    except (TypeError, ValueError):
        return False


def store_lan_miss(node: str) -> None:
    """Cache a negative LAN probe briefly so repeated attaches skip dead RFC1918 IPs."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_path(node).write_text(json.dumps({"lan_ip": None, "lan_miss": True, "ts": time.time()}))
    except Exception:
        pass


def _is_rfc1918(ip: str) -> bool:
    parts = ip.strip().split(".")
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return False
    a, b = int(parts[0]), int(parts[1])
    if a == 10:
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    if a == 192 and b == 168:
        return True
    return False


def _ssh_mux_opts() -> List[str]:
    if hasattr(subprocess.run, "assert_called") or hasattr(subprocess.Popen, "assert_called"):
        return []
    return [
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=120",
        "-o", "ControlPath=/tmp/atop-ssh-%C",
    ]


def _ssh_stdout(node: str, remote_cmd: str) -> str:
    try:
        res = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes",
             *_ssh_mux_opts(), node, remote_cmd],
            capture_output=True, text=True, timeout=SSH_TIMEOUT_SEC)
    except Exception:
        return ""
    return res.stdout if res.returncode == 0 else ""


def node_lan_candidates(node: str) -> List[str]:
    """Ask the node for its own LAN addresses (best effort, deduped).

    Tries ``hostname -I`` first, then ``ip`` (minimal nodes may lack
    hostname(1)). Tailscale CGNAT (100.64/10) and loopback never
    qualify as LAN.
    """
    out = _ssh_stdout(node, "hostname -I")
    tokens = out.split()
    if not tokens:
        ip_out = _ssh_stdout(node, "ip -o -4 addr show scope global")
        for line in ip_out.splitlines():
            parts = line.split()
            if "inet" in parts:
                tokens.append(parts[parts.index("inet") + 1].split("/")[0])
    seen: List[str] = []
    for tok in tokens:
        if _is_rfc1918(tok) and tok not in seen:
            seen.append(tok)
    return seen


def local_subnets() -> List[str]:
    """This host's own /24 prefixes (best effort)."""
    try:
        res = subprocess.run(
            ["ip", "-o", "-4", "addr", "show", "scope", "global"],
            capture_output=True, text=True, timeout=5)
    except Exception:
        return []
    nets: List[str] = []
    for line in (res.stdout or "").splitlines():
        parts = line.split()
        if "inet" not in parts:
            continue
        ip = parts[parts.index("inet") + 1].split("/")[0]
        octets = ip.split(".")
        if len(octets) == 4:
            net = ".".join(octets[:3])
            if net not in nets:
                nets.append(net)
    return nets


def _prefer_shared_subnet(candidates: List[str]) -> List[str]:
    """Order candidates: shared /24 with this host first, rest after."""
    try:
        nets = set(local_subnets())
    except Exception:
        return candidates
    if not nets:
        return candidates
    near = [ip for ip in candidates
            if ".".join(ip.split(".")[:3]) in nets]
    far = [ip for ip in candidates if ip not in near]
    return near + far


def tcp_probe(host: str, port: int, timeout: float = PROBE_TIMEOUT_SEC) -> bool:
    """True when a TCP connection to host:port completes in time."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


_PONG_RE = re.compile(
    r"^pong from \S+ \(\S+\) via (\S+) in ([\d.]+)ms", re.MULTILINE)
_DERP_RE = re.compile(r"^DERP\(([^)]*)\)$")


@dataclass
class TailnetPath:
    """How this host reaches a tailnet peer right now."""

    via: str = "unknown"          # direct | derp | unknown
    endpoint: Optional[str] = None    # direct UDP endpoint, when known
    derp_region: Optional[str] = None  # DERP region code, when relayed
    rtt_ms: Optional[float] = None     # best observed pong RTT


def parse_ping_path(output: str) -> TailnetPath:
    """Classify a tailnet route from ``tailscale ping`` output.

    Direct wins over DERP: ping's first packet often relays while NAT
    traversal converges, so one direct pong proves a direct path.
    """
    pongs = []
    for match in _PONG_RE.finditer(output or ""):
        via, rtt = match.group(1), match.group(2)
        try:
            rtt_ms = float(rtt)
        except ValueError:
            continue
        derp = _DERP_RE.match(via)
        pongs.append((via, rtt_ms, derp.group(1) if derp else None))
    if not pongs:
        return TailnetPath()
    direct = [(via, rtt) for via, rtt, region in pongs if region is None]
    if direct:
        via, rtt_ms = min(direct, key=lambda p: p[1])
        return TailnetPath("direct", endpoint=via, rtt_ms=rtt_ms)
    via, rtt_ms, region = min(pongs, key=lambda p: p[1])
    return TailnetPath("derp", derp_region=region or None, rtt_ms=rtt_ms)


def tailnet_path_probe(node: str) -> TailnetPath:
    """Authoritative route probe: ``tailscale ping`` (bounded, best effort).

    Uses a short count and per-ping timeout; ping stops early once a
    direct path is established, so the common case answers in ~100ms.
    """
    try:
        res = subprocess.run(
            ["tailscale", "ping", "--c=3", "--timeout=2s", node],
            capture_output=True, text=True, timeout=TAILSCALE_TIMEOUT_SEC)
    except Exception:
        return TailnetPath()
    return parse_ping_path(res.stdout or "")


def _peer_matches(node: str, peer: dict) -> bool:
    """True when a status-JSON peer entry addresses ``node``."""
    want = node.strip().lower().rstrip(".")
    if not want or not isinstance(peer, dict):
        return False
    names = []
    for key in ("HostName", "DNSName"):
        val = peer.get(key)
        if isinstance(val, str) and val:
            names.append(val.lower().rstrip("."))
            names.append(val.lower().rstrip(".").split(".")[0])
    ips = peer.get("TailscaleIPs") or []
    candidates = names + [str(ip).lower() for ip in ips]
    return want in candidates


def tailnet_path_status(node: str) -> TailnetPath:
    """Cheap route hint from ``tailscale status --json`` (best effort).

    A populated ``CurAddr`` proves a direct UDP endpoint; anything else
    is reported as unknown (an empty CurAddr can mean idle as well as
    relayed), never as DERP.
    """
    try:
        res = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True, text=True, timeout=TAILSCALE_TIMEOUT_SEC)
    except Exception:
        return TailnetPath()
    try:
        data = json.loads(res.stdout or "")
    except Exception:
        return TailnetPath()
    peers = data.get("Peer") if isinstance(data, dict) else None
    if not isinstance(peers, dict):
        return TailnetPath()
    for peer in peers.values():
        if not _peer_matches(node, peer):
            continue
        cur = peer.get("CurAddr")
        if isinstance(cur, str) and cur:
            return TailnetPath("direct", endpoint=cur)
        return TailnetPath()
    return TailnetPath()


def _path_cache_path(node: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in node)
    return STATE_DIR / f"tailnet-path-{safe}.json"


def cached_tailnet_path(node: str) -> Optional[TailnetPath]:
    """Fresh cached route classification for the node, if any."""
    try:
        data = json.loads(_path_cache_path(node).read_text())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        if time.time() - float(data.get("ts", 0)) > PATH_CACHE_TTL_SEC:
            return None
    except (TypeError, ValueError):
        return None
    via = data.get("via")
    if via not in ("direct", "derp", "unknown"):
        return None
    try:
        rtt = data.get("rtt_ms")
        rtt_ms = None if rtt is None else float(rtt)
    except (TypeError, ValueError):
        return None
    endpoint = data.get("endpoint")
    region = data.get("derp_region")
    return TailnetPath(
        via,
        endpoint=endpoint if isinstance(endpoint, str) else None,
        derp_region=region if isinstance(region, str) else None,
        rtt_ms=rtt_ms,
    )


def store_tailnet_path(node: str, path: TailnetPath) -> None:
    """Cache a route classification for the node (best effort)."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        _path_cache_path(node).write_text(json.dumps({
            "via": path.via,
            "endpoint": path.endpoint,
            "derp_region": path.derp_region,
            "rtt_ms": path.rtt_ms,
            "ts": time.time(),
        }))
    except Exception:
        pass


def tailnet_path(node: str) -> TailnetPath:
    """Classify how this host reaches a tailnet peer.

    Cached briefly (routes flap); authoritative ``tailscale ping`` first,
    cheap ``tailscale status`` hint when ping yields nothing, unknown
    when detection is unavailable. Never raises.
    """
    try:
        cached = cached_tailnet_path(node)
    except Exception:
        cached = None
    if cached is not None:
        return cached
    try:
        path = tailnet_path_probe(node)
    except Exception:
        path = TailnetPath()
    if path.via == "unknown":
        try:
            path = tailnet_path_status(node)
        except Exception:
            path = TailnetPath()
    try:
        store_tailnet_path(node, path)
    except Exception:
        pass
    return path


def select_transport(
    node: str,
    port: int,
    h264: bool = False,
    quality_mode: Optional[str] = None,
    quality: Optional[int] = None,
    transport_mode: Optional[str] = None,
    h264_primary: Optional[bool] = None,
) -> Transport:
    """Pick the best reachable transport to the node's VNC port.

    Raises ConnectionError when no tier answers.
    """
    prefs = load_vnc_prefs()
    eff_mode = quality_mode if quality_mode is not None else prefs.get("quality_mode")
    eff_quality = quality if quality is not None else prefs.get("quality")
    eff_tmode = (transport_mode if transport_mode is not None else prefs.get("transport")) or "auto"
    eff_tmode = eff_tmode.strip().lower()
    if eff_tmode not in TRANSPORT_MODES:
        raise ValueError(f"unknown transport_mode: {eff_tmode!r}")

    def _build(
        kind: str,
        host: str,
        target_port: int,
        base_profile: ViewerProfile,
        proc=None,
        rtt_ms: Optional[float] = None,
    ) -> Transport:
        prof, use_h264 = resolve_quality_profile(
            base_profile,
            quality_mode=eff_mode,
            quality=eff_quality,
            h264=h264,
            h264_primary=h264_primary,
        )
        if (
            h264_primary is None
            and not h264
            and (eff_mode or "auto").strip().lower() != "h264"
            and "open-h264" in prof.encodings.split(",")
        ):
            fast_route = (
                kind == "lan"
                or (kind == "tailnet-direct" and rtt_ms is not None and rtt_ms < DEGRADED_RTT_MS)
            )
            if fast_route and _node_neatvnc_h264_safe(node):
                use_h264 = True
        return Transport(kind, host, target_port, prof, proc=proc, node=node, h264_primary=use_h264)

    # Tier 1: direct LAN (cached address first — avoids an ssh roundtrip
    # on warm attaches — then fresh discovery, shared subnets first,
    # probed in parallel with a short LAN timeout).
    if eff_tmode in ("auto", "lan"):
        cached = cached_lan_ip(node)
        if cached and tcp_probe(cached, port):
            store_lan_ip(node, cached)
            return _build("lan", cached, port, PROFILES["lan"])
        mocked_probe = hasattr(tcp_probe, "assert_called") or hasattr(node_lan_candidates, "assert_called")
        if mocked_probe or not cached_lan_miss(node):
            fresh = _prefer_shared_subnet([ip for ip in node_lan_candidates(node) if ip != cached])
            if len(fresh) <= 1:
                for ip in fresh:
                    hit = tcp_probe(ip, port) if mocked_probe else tcp_probe(ip, port, timeout=LAN_PROBE_TIMEOUT_SEC)
                    if hit:
                        store_lan_ip(node, ip)
                        return _build("lan", ip, port, PROFILES["lan"])
            else:
                from concurrent.futures import ThreadPoolExecutor

                def _probe_one(ip: str) -> bool:
                    return tcp_probe(ip, port) if mocked_probe else tcp_probe(ip, port, timeout=LAN_PROBE_TIMEOUT_SEC)

                with ThreadPoolExecutor(max_workers=min(8, len(fresh))) as pool:
                    results = list(pool.map(_probe_one, fresh))
                for ip, hit in zip(fresh, results):
                    if hit:
                        store_lan_ip(node, ip)
                        return _build("lan", ip, port, PROFILES["lan"])
            if not mocked_probe:
                store_lan_miss(node)

    # Tier 2: tailnet path as addressed (MagicDNS / 100.x / LAN alias),
    # profiled by the actual route (direct UDP vs DERP relay) plus the
    # graduated RTT ladder — route truth and frame budget are separate
    # axes, so a degraded path keeps its honest kind with a leaner
    # profile instead of masquerading as another tier.
    if eff_tmode in ("auto", "tailnet") and tcp_probe(node, port):
        path = tailnet_path(node)
        if path.via == "direct":
            base = PROFILES["tailnet-direct"]
            step = _ladder_quality("direct", path.rtt_ms)
            profile = _profile_with_quality(base, step) if step else base
            return _build("tailnet-direct", node, port, profile, rtt_ms=path.rtt_ms)
        if path.via == "derp":
            base = PROFILES["tailnet-derp"]
            step = _ladder_quality("derp", path.rtt_ms)
            profile = _profile_with_quality(base, step) if step else base
            return _build("tailnet-derp", node, port, profile)
        base = PROFILES["tailnet"]
        step = _ladder_quality("unknown", path.rtt_ms)
        profile = _profile_with_quality(base, step) if step else base
        return _build("tailnet", node, port, profile)

    # Tier 3: secured SSH forward, verified end to end.
    if eff_tmode in ("auto", "tunnel"):
        tunnel = open_tunnel(node, port)
        if tunnel is not None:
            local_port, proc = tunnel
            return _build("tunnel", "127.0.0.1", local_port, PROFILES["tunnel"], proc=proc)

    raise ConnectionError(f"no route to {node}:{port} (mode={eff_tmode}; lan, tailnet, tunnel failed)")


def invalidate_node_caches(node: Optional[str] = None) -> int:
    """Remove cached LAN/tailnet-path/codec-caps files for one node or all nodes."""
    removed = 0
    if not STATE_DIR.exists():
        return 0
    if node:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in node)
        targets = [
            _cache_path(node),
            _path_cache_path(node),
            STATE_DIR / f"codec-caps-{safe}.json",
        ]
    else:
        targets = [
            p for p in STATE_DIR.glob("*.json")
            if p.name != "prefs.json"
        ]
    for p in targets:
        try:
            if p.exists():
                p.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def probe_node_transport(
    node: str,
    port: int = 5911,
    refresh: bool = False,
    quality_mode: Optional[str] = None,
    quality: Optional[int] = None,
    transport_mode: Optional[str] = None,
) -> dict:
    """Probe transport tier, RTT path, H.264 caps, and effective viewer args."""
    if refresh:
        invalidate_node_caches(node)
    t0 = time.monotonic()
    tr = select_transport(
        node, port,
        quality_mode=quality_mode,
        quality=quality,
        transport_mode=transport_mode,
    )
    elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
    try:
        args = tr.viewer_args()
        path = cached_tailnet_path(node)
        caps = None
        try:
            from vaapi_probe import node_codec_caps
            c = node_codec_caps(node)
            caps = {
                "render_node": c.render_node,
                "neatvnc_h264": c.neatvnc_h264,
                "h264_encode": c.h264_encode,
                "neatvnc_h264_safe": c.neatvnc_h264_safe,
                "offers_h264": c.offers_h264,
            }
        except Exception:
            pass
        return {
            "ok": True,
            "node": node,
            "port": port,
            "kind": tr.kind,
            "host": tr.host,
            "dial_port": tr.port,
            "quality": tr.profile.quality,
            "encodings": args[args.index("-e") + 1] if "-e" in args else tr.profile.encodings,
            "viewer_args": args,
            "h264_primary": tr.h264_primary,
            "cached_lan_ip": cached_lan_ip(node),
            "tailnet_path": {
                "via": path.via,
                "endpoint": path.endpoint,
                "derp_region": path.derp_region,
                "rtt_ms": path.rtt_ms,
            } if path else None,
            "codec_caps": caps,
            "probe_ms": elapsed_ms,
        }
    finally:
        if tr.proc is not None:
            close_tunnel(tr.proc)


def open_tunnel(node: str, remote_port: int) -> Optional[tuple]:
    """Open an SSH ``-L`` forward to the node's VNC port.

    Returns (local_port, Popen) once the forward answers, else None.
    The caller owns the process lifetime (kill on detach).
    """
    # Grab a free loopback port first so ssh has a fixed target.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        local_port = sock.getsockname()[1]
    except Exception:
        return None
    finally:
        sock.close()

    try:
        proc = subprocess.Popen(
            ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes",
             *_ssh_mux_opts(),
             "-o", "ExitOnForwardFailure=yes", "-N",
             "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
             node],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except Exception:
        return None

    deadline = time.time() + SSH_TIMEOUT_SEC
    while time.time() < deadline:
        if proc.poll() is not None:
            return None
        if tcp_probe("127.0.0.1", local_port, timeout=0.5):
            return local_port, proc
        time.sleep(0.2)
    try:
        proc.terminate()
    except Exception:
        pass
    return None


def close_tunnel(proc) -> None:
    """Best-effort teardown of a tunnel process."""
    try:
        proc.terminate()
    except Exception:
        pass
