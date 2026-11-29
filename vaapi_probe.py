#!/usr/bin/env python3
"""
vaapi_probe.py — Per-node H.264 encode capability for VNC codec offers.

Answers one question per node: can a wayvnc server here actually serve
the open-h264 RFB encoding? Three signals, all required:

1. ``render_node``  — /dev/dri/renderD* exists (dmabuf + VAAPI device).
2. ``neatvnc_h264`` — installed libneatvnc has open-h264 symbols.
3. ``h264_encode``  — a real 0.2s VAAPI H.264 encode completes.

Results cache for 24h (hardware doesn't change mid-day); the cached
``offers_h264`` bit is what the encoding negotiation consults. Local
probes run in-process (~100ms); remote probes are one SSH round trip.

Fail-closed on encode: an unprovable node must not be offered the
codec (a failed handshake wastes the first-frame window). This is the
opposite of the -g render-node probe, which fails open because wayvnc
falls back to SHM in-server — there is no in-protocol fallback for a
dead codec offer.
"""

from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional, Tuple

_DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "atop" / "vnc"
STATE_DIR = _DEFAULT_STATE_DIR
CAPS_CACHE_TTL_SEC = 300.0
SSH_TIMEOUT_SEC = 15
ENC_TIMEOUT_SEC = 10
NEATVNC_H264_SAFE_MIN_VERSION = (1, 1, 0)


def parse_neatvnc_version(raw: str) -> Optional[Tuple[int, int, int]]:
    """Parse a neatvnc version from a version string or library path."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", raw)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def _env_neatvnc_h264_safe() -> bool:
    return os.environ.get("ATOP_NEATVNC_H264_SAFE", "").strip().lower() in ("1", "true", "yes")


def is_neatvnc_h264_safe(version: Optional[Tuple[int, int, int]]) -> bool:
    """True when neatvnc is known fixed for neatvnc#193 or overridden via env."""
    if _env_neatvnc_h264_safe():
        return True
    if version is not None and version >= NEATVNC_H264_SAFE_MIN_VERSION:
        return True
    return False


@dataclass(frozen=True)
class NodeCodecCaps:
    """H.264 serve capability of one node."""

    node: str            # "local" or the node name
    render_node: bool    # /dev/dri/renderD* present
    neatvnc_h264: bool   # installed libneatvnc has open-h264 symbols
    h264_encode: bool    # a real VAAPI H.264 encode completes
    neatvnc_h264_safe: bool = False  # neatvnc >= 1.1.0 (neatvnc#193) or env override

    @property
    def offers_h264(self) -> bool:
        """True only when the node can actually serve the codec."""
        return self.render_node and self.neatvnc_h264 and self.h264_encode


def _cache_dir() -> Path:
    if STATE_DIR != _DEFAULT_STATE_DIR:
        return STATE_DIR
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        return Path(runtime_dir) / "atop-cache"
    return STATE_DIR


def _cache_path(node: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in node)
    return _cache_dir() / f"codec-caps-{safe}.json"


def cached_caps(node: str) -> Optional[NodeCodecCaps]:
    """Fresh cached capability for the node, if any."""
    try:
        data = json.loads(_cache_path(node).read_text())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        if time.time() - float(data.get("ts", 0)) > CAPS_CACHE_TTL_SEC:
            return None
    except (TypeError, ValueError):
        return None
    try:
        return NodeCodecCaps(
            node=node,
            render_node=bool(data["render_node"]),
            neatvnc_h264=bool(data["neatvnc_h264"]),
            h264_encode=bool(data["h264_encode"]),
            neatvnc_h264_safe=bool(data.get("neatvnc_h264_safe", False)),
        )
    except KeyError:
        return None


def store_caps(node: str, caps: NodeCodecCaps) -> None:
    """Cache a capability result for the node atomically (best effort)."""
    try:
        target = _cache_path(node)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({
            "render_node": caps.render_node,
            "neatvnc_h264": caps.neatvnc_h264,
            "h264_encode": caps.h264_encode,
            "neatvnc_h264_safe": caps.neatvnc_h264_safe,
            "ts": time.time(),
        })
        tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp_path.write_text(payload)
        os.replace(tmp_path, target)
    except Exception:
        pass


def parse_vaapi_enc_test(output: str, returncode: int) -> bool:
    """True when ffmpeg stderr shows a completed VAAPI encode.

    Requires exit 0 plus muxer output markers: a nonzero-sized
    video stream line and the container header. Filter-init errors
    ("Error reinitializing filters") fail even at rc 0.
    """
    if returncode != 0:
        return False
    text = output or ""
    if "Error" in text or "error code" in text:
        return False
    return "Output #0" in text and "video:" in text


def _run_local_vaapi_enc() -> bool:
    """One 0.2s VAAPI H.264 encode locally (~100ms). Never raises."""
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-init_hw_device",
             "vaapi=va:/dev/dri/renderD128",
             "-f", "lavfi", "-i",
             "testsrc=size=320x240:duration=0.2:rate=5",
             "-vf", "format=nv12,hwupload",
             "-c:v", "h264_vaapi", "-y", "/tmp/vaapi_caps_probe.mp4"],
            capture_output=True, text=True, timeout=ENC_TIMEOUT_SEC)
    except Exception:
        return False
    return parse_vaapi_enc_test((res.stderr or "") + (res.stdout or ""),
                                res.returncode)


def _local_neatvnc_h264() -> bool:
    """True when installed libneatvnc carries open-h264 symbols."""
    try:
        res = subprocess.run(
            ["sh", "-c", "strings /usr/lib/libneatvnc.so* 2>/dev/null"
             " | grep -q open-h264"],
            capture_output=True, timeout=ENC_TIMEOUT_SEC)
        return res.returncode == 0
    except Exception:
        return False


def _local_neatvnc_version() -> Optional[Tuple[int, int, int]]:
    """Best-effort local libneatvnc version from soname symlinks (no subprocess)."""
    candidates = []
    try:
        candidates.append(os.path.realpath("/usr/lib/libneatvnc.so"))
    except Exception:
        pass
    try:
        candidates.extend(sorted(glob.glob("/usr/lib*/libneatvnc.so*"), reverse=True))
    except Exception:
        pass
    for cand in candidates:
        ver = parse_neatvnc_version(cand)
        if ver is not None:
            return ver
    return None


def _probe_local() -> NodeCodecCaps:
    try:
        render = bool(glob.glob("/dev/dri/renderD*"))
    except Exception:
        render = False
    neatvnc = _local_neatvnc_h264() if render else False
    enc = _run_local_vaapi_enc() if neatvnc else False
    safe = is_neatvnc_h264_safe(_local_neatvnc_version() if neatvnc else None)
    return NodeCodecCaps("local", render, neatvnc, enc, neatvnc_h264_safe=safe)


REMOTE_CAPS_SCRIPT = (
    "render=0; neatvnc=0; vaapi=0; "
    "ls /dev/dri/renderD* >/dev/null 2>&1 && render=1; "
    "strings /usr/lib/libneatvnc.so* 2>/dev/null | grep -q open-h264 && neatvnc=1; "
    "if [ $render = 1 ] && [ $neatvnc = 1 ] && command -v ffmpeg >/dev/null; then "
    "ffmpeg -hide_banner -init_hw_device vaapi=va:/dev/dri/renderD128 "
    "-f lavfi -i testsrc=size=320x240:duration=0.2:rate=5 "
    "-vf format=nv12,hwupload -c:v h264_vaapi -y /tmp/vaapi_caps_probe.mp4 "
    "2>&1 | grep -q 'video:' && vaapi=1; fi; "
    "nv_ver=$(pkg-config --modversion neatvnc 2>/dev/null || readlink -f /usr/lib/libneatvnc.so 2>/dev/null || true); "
    "echo \"render=$render neatvnc=$neatvnc vaapi=$vaapi nv_ver=$nv_ver\""
)


def _probe_remote(node: str) -> NodeCodecCaps:
    try:
        res = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes",
             node, REMOTE_CAPS_SCRIPT],
            capture_output=True, text=True, timeout=SSH_TIMEOUT_SEC)
    except Exception:
        return NodeCodecCaps(node, False, False, False, neatvnc_h264_safe=_env_neatvnc_h264_safe())
    if res.returncode != 0:
        return NodeCodecCaps(node, False, False, False, neatvnc_h264_safe=_env_neatvnc_h264_safe())
    raw_vals = {}
    for tok in (res.stdout or "").split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            raw_vals[k] = v
    safe = is_neatvnc_h264_safe(parse_neatvnc_version(raw_vals.get("nv_ver", "")))
    return NodeCodecCaps(
        node,
        raw_vals.get("render") == "1",
        raw_vals.get("neatvnc") == "1",
        raw_vals.get("vaapi") == "1",
        neatvnc_h264_safe=safe,
    )


def node_codec_caps(node: Optional[str], fresh: bool = False) -> NodeCodecCaps:
    """Capability for a node ("local" when node is None).

    Cached 300s in $XDG_RUNTIME_DIR/atop-cache/codec-caps-<node>.json
    (bypassable via fresh=True); fresh probes are ~100ms local, one SSH remote.
    Fail-closed on encode (see module docstring). Never raises.
    """
    key = node or "local"
    hit: Optional[NodeCodecCaps] = None
    if not fresh:
        try:
            hit = cached_caps(key)
        except Exception:
            hit = None
    if hit is not None:
        if _env_neatvnc_h264_safe() and not hit.neatvnc_h264_safe:
            return replace(hit, neatvnc_h264_safe=True)
        return hit
    try:
        caps = _probe_remote(node) if node else _probe_local()
    except Exception:
        caps = NodeCodecCaps(key, False, False, False, neatvnc_h264_safe=_env_neatvnc_h264_safe())
    try:
        store_caps(key, caps)
    except Exception:
        pass
    return caps
