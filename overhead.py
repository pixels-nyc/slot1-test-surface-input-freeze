#!/usr/bin/env python3
"""
overhead.py — lightweight CPU/RSS sampler for nori slots, host compositor, and viewers.

Reads /proc directly (no subprocesses) and keeps a small JSON cache so CPU% can
be computed as a rate between menu opens as well as between live refresh ticks.

Cache entries are keyed by role (e.g. "nori:tp:1", "view:tp:1", "host:tp") and
carry the kernel starttime, so PID reuse never produces a bogus spike.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CACHE_FILE = Path(os.path.expanduser("~/.cache/nori-overhead.json"))
MAX_WINDOW_S = 30.0  # ignore deltas older than this (stale cache → rebase)
MIN_DT_S = 0.2  # ignore impossibly short windows (timer jitter)

_IPC_PID_RE = re.compile(r"\.(\d+)\.sock$")


def _hz() -> int:
    try:
        return os.sysconf("SC_CLK_TCK")
    except Exception:
        return 100


def _page_size() -> int:
    try:
        return os.sysconf("SC_PAGE_SIZE")
    except Exception:
        return 4096


def parse_stat(text: str) -> Optional[Tuple[int, int]]:
    """Parse utime+stime jiffies and starttime from /proc/PID/stat content.

    Returns (total_jiffies, starttime) or None when unparseable.
    """
    try:
        # comm may contain spaces and parens; fields after the LAST ')' start at state(3).
        rest = text[text.rindex(")") + 1 :].split()
        if len(rest) < 20:
            return None
        utime = int(rest[11])  # field 14
        stime = int(rest[12])  # field 15
        starttime = int(rest[19])  # field 22
        return (utime + stime, starttime)
    except Exception:
        return None


def parse_statm_rss(text: str, page_size: Optional[int] = None) -> Optional[int]:
    """Parse resident bytes from /proc/PID/statm content."""
    try:
        parts = text.split()
        if len(parts) < 2:
            return None
        return int(parts[1]) * (page_size if page_size is not None else _page_size())
    except Exception:
        return None


def read_sample(pid: int, proc_root: str = "/proc") -> Optional[Dict[str, int]]:
    """Read one live sample: {jiffies, starttime, rss} or None if gone."""
    try:
        with open(os.path.join(proc_root, str(pid), "stat"), "r") as f:
            parsed = parse_stat(f.read())
        if parsed is None:
            return None
        jiffies, starttime = parsed
        rss = None
        try:
            with open(os.path.join(proc_root, str(pid), "statm"), "r") as f:
                rss = parse_statm_rss(f.read())
        except Exception:
            pass
        out: Dict[str, int] = {"jiffies": jiffies, "starttime": starttime}
        if rss is not None:
            out["rss"] = rss
        return out
    except Exception:
        return None


def cpu_percent(
    prev_jiffies: int,
    prev_starttime: int,
    cur_jiffies: int,
    cur_starttime: int,
    dt_s: float,
    hz: Optional[int] = None,
) -> Optional[float]:
    """CPU% between two samples; None when unusable (PID reuse, bad window)."""
    if prev_starttime != cur_starttime:
        return None
    if dt_s < MIN_DT_S or dt_s > MAX_WINDOW_S:
        return None
    dj = cur_jiffies - prev_jiffies
    if dj < 0:
        return None
    hz = hz if hz is not None else _hz()
    if hz <= 0:
        return None
    return max(0.0, (dj / dt_s / hz) * 100.0)


def pid_from_ipc_socket(sock: Optional[str]) -> Optional[int]:
    """Extract the compositor PID from an niri IPC socket path.

    Handles canonical links (ipc-headN.sock, resolved first) and raw
    niri.<display>.<pid>.sock names. Returns None when unresolvable.
    """
    if not sock:
        return None
    try:
        p = Path(sock)
        if p.is_symlink():
            try:
                p = p.resolve()
            except Exception:
                return None
        m = _IPC_PID_RE.search(p.name)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def load_cache(path: Optional[Path] = None) -> Dict[str, Any]:
    path = path or CACHE_FILE
    try:
        if path.exists():
            with open(path, "r") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def save_cache(cache: Dict[str, Any], path: Optional[Path] = None) -> None:
    path = path or CACHE_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            json.dump(cache, f)
    except Exception:
        pass


def sample_overhead(
    entries: Dict[str, Optional[int]],
    cache: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
    proc_root: str = "/proc",
    cache_path: Optional[Path] = None,
    persist: bool = True,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Sample CPU%/RSS for {key: pid} entries.

    Returns (results, updated_cache). results[key] = {"cpu": float|None,
    "rss": int|None}; cpu is None on first sight, dead PID, PID reuse, or a
    stale/out-of-range window. When persist is true the cache is written back.
    """
    now = time.monotonic() if now is None else now
    if cache is None:
        cache = load_cache(cache_path)
    hz = _hz()
    results: Dict[str, Dict[str, Any]] = {}
    for key, pid in entries.items():
        if pid is None:
            results[key] = {"cpu": None, "rss": None}
            cache.pop(key, None)
            continue
        cur = read_sample(pid, proc_root)
        if cur is None:
            results[key] = {"cpu": None, "rss": None}
            cache.pop(key, None)
            continue
        cpu: Optional[float] = None
        prev = cache.get(key)
        if isinstance(prev, dict):
            try:
                dt = now - float(prev.get("t", now))
                cpu = cpu_percent(
                    int(prev["jiffies"]),
                    int(prev["starttime"]),
                    cur["jiffies"],
                    cur["starttime"],
                    dt,
                    hz,
                )
            except Exception:
                cpu = None
        results[key] = {"cpu": cpu, "rss": cur.get("rss")}
        cache[key] = {
            "pid": pid,
            "jiffies": cur["jiffies"],
            "starttime": cur["starttime"],
            "rss": cur.get("rss"),
            "t": now,
        }
    # Drop keys for roles no longer requested so the cache cannot grow stale.
    # Scoped to this call's key *group* (all but the last segment): callers
    # that sample head-by-head (e.g. the surface rollup's per-head passes)
    # share one cache file and must never evict each other's baselines.
    def _group(key: str) -> str:
        parts = key.split(":")
        return ":".join(parts[:-1]) if len(parts) > 1 else key
    groups = {_group(k) for k in entries}
    for key in [k for k in cache if k not in entries and _group(k) in groups]:
        del cache[key]
    if persist:
        save_cache(cache, cache_path)
    return results, cache


def collect_pids_for_role_pids(pids: List[int]) -> Optional[int]:
    """Collapse a PID list to one sampleable PID (viewer may fork helpers).

    Returns the lowest live PID (the group leader) or None when all are gone.
    """
    live = [p for p in pids if os.path.isdir(f"/proc/{p}")]
    return min(live) if live else None


def fmt_cpu(cpu: Optional[float]) -> str:
    if cpu is None:
        return "…"
    if cpu < 0.05:
        return "0.0%"
    if cpu < 10:
        return f"{cpu:.1f}%"
    return f"{cpu:.0f}%"


def fmt_rss(rss: Optional[int]) -> str:
    if rss is None:
        return "…"
    if rss >= 1 << 30:
        return f"{rss / (1 << 30):.1f}G"
    return f"{rss / (1 << 20):.0f}M"


def fmt_overhead_line(named_samples: List[Tuple[str, Optional[Dict[str, Any]]]]) -> str:
    """One-line card text from [(role, sample)] pairs.

    Roles with no data at all are skipped, e.g.
    'nori 3.2% · 198M | view 0.4% · 45M' or 'host … · 210M'.
    """
    parts = []
    for name, sample in named_samples:
        if sample is None:
            continue
        if sample.get("cpu") is None and sample.get("rss") is None:
            continue
        parts.append(f"{name} {fmt_cpu(sample.get('cpu'))} · {fmt_rss(sample.get('rss'))}")
    return " | ".join(parts)
