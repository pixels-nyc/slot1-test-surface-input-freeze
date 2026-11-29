#!/usr/bin/env python3
"""vq_probe.py — PiX OS video-quality measurement procedures (committed kit).

Runnable implementations of runtime/atop/docs/video-quality-procedures.md
§2–§4. Every probe prints one self-describing result line; all thresholds
and windows match the doc. Scratch predecessors lived in /tmp (vq_leg.py,
vq_keys.py, vq_keylog*.py, vq_fps.py, vq_bytes.py) — this file is their
maintained consolidation.

Subcommands:
  leg <port>... <secs>        per-TCP-leg byte deltas via ss -tni
  canary <log> <secs>         wlvncc canary-stall watch (Long delays + back-buffer)
  cpu <pid|user@host:pid> <s> jiffy-sampled CPU for one process, local or remote
  keys <winid> <x> <y> <w> <h> <n>
                              key-to-photon latency via text-row growth
  fps <x> <y> <w> <h> <secs>  delivered unique-frame rate via grim sampling

Examples:
  vq_probe.py leg 57614 30
  vq_probe.py canary /tmp/nori-viewer-slot1-bl-h1.log 60
  vq_probe.py cpu 3317980 30
  vq_probe.py cpu bl:677945 10
  vq_probe.py keys 878 0 60 700 400 8
  vq_probe.py fps 0 60 700 340 15
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time

ENV = dict(os.environ)
ENV["WAYLAND_DISPLAY"] = "wayland-1"
NIRI = ["niri", "msg"]


def _ss_snapshot():
    out = subprocess.run(["ss", "-tni"], capture_output=True, text=True).stdout
    legs = {}
    cur = None
    for line in out.splitlines():
        m = re.search(r"(\d+\.\d+\.\d+\.\d+):(\d+)\s+(\S+):(\d+)", line)
        if m and "ESTAB" in line:
            cur = (m.group(2), m.group(3), m.group(4))
            continue
        m2 = re.search(r"bytes_sent:(\d+).*?bytes_received:(\d+)", line)
        if m2 and cur:
            legs[cur] = (int(m2.group(1)), int(m2.group(2)))
            cur = None
    return legs


def cmd_leg(ports, secs):
    a = _ss_snapshot()
    time.sleep(secs)
    b = _ss_snapshot()
    for (lp, rip, rp), (s0, r0) in sorted(a.items()):
        if lp not in ports or (lp, rip, rp) not in b:
            continue
        s1, r1 = b[(lp, rip, rp)]
        print(f"local:{lp} -> {rip}:{rp} {secs:.0f}s "
              f"sent={s1 - s0}B ({(s1 - s0) / secs:.0f}B/s) "
              f"recv={r1 - r0}B ({(r1 - r0) / secs:.0f}B/s)", flush=True)


def _count(path, pat):
    try:
        with open(path, "rb") as f:
            return sum(1 for line in f if pat in line)
    except OSError:
        return 0


def cmd_canary(log, secs):
    d0 = _count(log, b"Long delays")
    b0 = _count(log, b"back-buffer")
    time.sleep(secs)
    d1 = _count(log, b"Long delays")
    b1 = _count(log, b"back-buffer")
    print(f"canary {secs:.0f}s NEW delays={d1 - d0} backbuf={b1 - b0} "
          f"(totals {d1}/{b1})", flush=True)


def _stat_jiffies(pid):
    with open(f"/proc/{pid}/stat") as f:
        p = f.read().split()
    return int(p[13]) + int(p[14])


def cmd_cpu(target, secs):
    if ":" in target:
        host, pid = target.split(":", 1)
        cmd = (f"S1=$(awk '{{print $14+$15}}' /proc/{pid}/stat); sleep {secs}; "
               f"S2=$(awk '{{print $14+$15}}' /proc/{pid}/stat); "
               f"echo $((S2-S1))")
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                           capture_output=True, text=True, timeout=secs + 30)
        j = int(r.stdout.strip().split()[0])
    else:
        s1 = _stat_jiffies(target)
        time.sleep(secs)
        j = _stat_jiffies(target) - s1
    hz = os.sysconf("SC_CLK_TCK")
    print(f"cpu pid={target} jiffies/{secs:.0f}s: {j} "
          f"(~{j * 100 / secs / hz:.1f}%)", flush=True)


def _focus(winid):
    subprocess.run(NIRI + ["action", "focus-window", "--id", str(winid)],
                   env=ENV, capture_output=True, timeout=10)


def _grab(x, y, w, h, path):
    r = subprocess.run(["grim", "-g", f"{x},{y} {w}x{h}", path], env=ENV,
                       capture_output=True, timeout=15)
    return r.returncode == 0


def _row_profile(path, thresh=110, step=2, band=24):
    from PIL import Image
    im = Image.open(path).convert("L")
    px = im.load()
    W, H = im.size
    prof = {}
    for yy in range(0, H, step):
        cnt = sum(1 for xx in range(0, W, step) if px[xx, yy] > thresh)
        if cnt:
            prof[yy // band] = prof.get(yy // band, 0) + cnt
    return prof


def cmd_keys(winid, x, y, w, h, n):
    _focus(winid)
    time.sleep(2.5)
    subprocess.run(["wtype", "-k", "Return"], env=ENV, timeout=10,
                   capture_output=True)
    time.sleep(1.5)
    lats = []
    for i in range(n):
        _focus(winid)
        time.sleep(0.4)
        _grab(x, y, w, h, "/tmp/vq_keys_base.png")
        p0 = _row_profile("/tmp/vq_keys_base.png")
        t0 = time.time()
        ch = chr(0x41 + (i % 26))
        subprocess.run(["wtype", ch], env=ENV, timeout=10, capture_output=True)
        dt = None
        while time.time() - t0 < 8.0:
            time.sleep(0.05)
            _grab(x, y, w, h, "/tmp/vq_keys_cur.png")
            p1 = _row_profile("/tmp/vq_keys_cur.png")
            grew = (any(p1.get(k, 0) > v + 4 for k, v in p0.items())
                    or (set(p1) - set(p0)))
            if grew:
                dt = (time.time() - t0) * 1000
                break
        if dt is not None:
            lats.append(dt)
            print(f"probe {i}: {dt:.0f}ms", flush=True)
        else:
            print(f"probe {i}: TIMEOUT", flush=True)
        subprocess.run(["wtype", "-k", "Return"], env=ENV, timeout=10,
                       capture_output=True)
        time.sleep(0.8)
    lats.sort()
    print(f"n={n} got={len(lats)}", end="")
    if lats:
        import statistics
        q = lambda f: lats[min(int(len(lats) * f), len(lats) - 1)]
        print(f" min={lats[0]:.0f} p50={statistics.median(lats):.0f} "
              f"p90={q(0.9):.0f} max={lats[-1]:.0f}")
    else:
        print()


def cmd_fps(x, y, w, h, secs):
    from PIL import Image

    def diff_px(a, b, thresh=30):
        A = Image.open(a).convert("L")
        B = Image.open(b).convert("L")
        if A.size != B.size:
            A = A.resize(B.size)
        da, db = A.tobytes(), B.tobytes()
        return sum(1 for p, q in zip(da, db) if abs(p - q) > thresh)

    _grab(x, y, w, h, "/tmp/vq_fps_prev.png")
    t0 = time.time()
    n = changed = 0
    prev = "/tmp/vq_fps_prev.png"
    cur = "/tmp/vq_fps_cur.png"
    while time.time() - t0 < secs:
        time.sleep(0.1)
        if not _grab(cur):
            continue
        n += 1
        if diff_px(prev, cur) > 200:
            changed += 1
        os.rename(cur, prev)
    el = time.time() - t0
    print(f"samples={n} changed={changed} unique_rate={changed / max(1, el):.1f}/s "
          f"over {el:.0f}s")


def main(argv):
    if len(argv) < 2:
        print(__doc__.strip().splitlines()[-1])
        return 2
    sub = argv[1]
    if sub == "leg":
        *ports, secs = argv[2:]
        cmd_leg(set(ports), float(secs))
    elif sub == "canary":
        cmd_canary(argv[2], float(argv[3]))
    elif sub == "cpu":
        cmd_cpu(argv[2], float(argv[3]))
    elif sub == "keys":
        winid, x, y, w, h, n = argv[2:8]
        cmd_keys(winid, int(x), int(y), int(w), int(h), int(n))
    elif sub == "fps":
        x, y, w, h, secs = argv[2:7]
        cmd_fps(int(x), int(y), int(w), int(h), float(secs))
    else:
        print(f"unknown subcommand: {sub}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
