# Slot 1 (+2) test-surface input freeze — bug report

## Symptom
After a system restart, left-click (and all pointer input) stops reaching
nori headless slots once the `atop-test-surface` diagnostic cards draw.
`test_surface_start` / `test_surface_stop` themselves work fine from the CLI;
the failure is in the live viewer → slot pointer path while cards are up.
Initially looked like "slot 1 only", but both slots are affected.

## Reproduced facts (2026-11-28, host `tp`)
- `pixos surface test-surface status` shows live card PIDs on slots 1 and 2.
- Slot compositor queries (via explicit `NIRI_SOCKET=...niri.wayland-nori-N...`)
  show 3 `atop-test-surface-sN-hH` layer surfaces, `Top` layer,
  `keyboard_interactivity: None`, 0 windows — identical on both slots.
- No input locks: `HeadLeaseManager.is_input_locked(1/2) == False`,
  steer state `idle`, no `atop-view-only-slotN.lock` files.
- No viewers attached after reboot: `active_slot: null`, no `nori-view`
  processes, no VNC listeners on 5912–5915. Hot-corner `atop switch`
  re-attaches fine (`ok: true`, 3 PIDs, `transport: nori-view`).
- `WAYLAND_DEBUG=1` trace on a head-1 viewer proves clicks leave the
  viewer and reach the slot compositor:
  host `wl_pointer@15.motion (336.1, 436.5)` →
  `zwlr_virtual_pointer_v1@5.motion_absolute(420, 545, 1920, 1200)` +
  `button(272, 1/0)`. Ratio is exactly **1.25x** on both axes.
- User's clicks land at forwarded buffer coords ~(1659–1687, 1126–1145)
  in the 1920x1200 buffer — i.e. NOT on the card's hide button
  (bottom-right, margin 24px → ≈(1896, 1176)).

## Suspected root causes (two candidates, both in `nori-view`)
Source: `nori-view/src/main.rs` (repo: `Projects/nori`).

1. **Pointer normalization uses the wrong denominator.**
   `MotionAbsolute` handler (`HostState`, ~line 2832):
   `norm = (x / host_state.width) * buffer_width`.
   `host_state.width` is the last xdg-toplevel configure size. In
   fullscreen mode niri often sends configure with 0x0 (or a stale tiled
   size), so `width` stays at its init value (`target_state.width` =
   slot buffer size, e.g. 1920) or a stale windowed size (1536x960).
   Meanwhile the viewport destination is re-asserted separately in
   `refresh_fullscreen_destination()` from output geometry — so the
   pixels on screen and the normalization basis disagree and clicks
   land offset (observed: consistent 1.25x scale skew; in fullscreen
   with a 0-size configure the mapping collapses further and the
   card's button can end up effectively unhittable).
   Fix direction: normalize by the viewport destination actually on
   screen (track `dest_w/dest_h` alongside `set_destination`), not by
   the configure size.

2. **Head-1 viewer death loop (separate symptom, same session).**
   Slot-1 head-1 `nori-view` repeatedly exits within ~20–120s with
   `xdg_toplevel Close` ("Shutting down Zero-Copy DMA-BUF Bridge"),
   then `auto_detach` clears `active_view`. Heads 2–3 survive.
   Its log shows `viewport destination := output 1024x768` (wrong head's
   geometry?) and fractional-scale flapping 1.25x → 1.00x before death.
   The `wl_output Mode` handler takes the FIRST output's mode and never
   updates per-output (`output_width` set once), so on a multi-output
   host the destination math can pick the wrong output's size.

## Relevant files (included in this share)
- `runtime/atop/head_card_surface.py` — test card; only button is
  "hide until next freeze/throttle" (`hide_btn`, ~line 714); no exit
  button exists on the card. Exits on SIGTERM / TTL / pidfile removal.
- `runtime/atop/surface_manager.py` — `test_surface_start` (~line 1853),
  `test_surface_stop` (~line 1927); stop path verified working.
- `runtime/atop/nori_viewer.py` — attach/watcher/auto-detach/tier logic;
  `viewer_viewed`, `watch_viewer`, `kill_active_viewers`.
- `runtime/atop/zaxis_menu.py` — `apply_surface_mode` (~line 1407):
  the menu-side test-surfaces ↔ deck switch.
- `nori-view/src/main.rs` (external repo `Projects/nori`) — pointer
  forwarding (~line 2827), `refresh_fullscreen_destination`,
  `fullscreen_window_size`, `WlOutput Mode` handler.

## Reference logs (host `tp`, 2026-11-28)
- `/tmp/nori-viewer-slot1.log` — head-1 viewer lifecycle (focus
  transitions, halt-horizon stops, clean shutdown on Close).
- `/tmp/nori-view-dbg-h1.log` — `WAYLAND_DEBUG=1` trace proving
  host→slot click forwarding with 1.25x coordinate skew.
- `~/.config/syscontrol/bus-events.jsonl` — `tier.demote/promote`
  flapping (`active`→`slow` at blur≈6s) while testing.

## Open questions for the viewer owner
1. What should `host_state.width/height` be in fullscreen when configure
   carries 0x0 — and should pointer normalization use the viewport
   destination instead?
2. Why does head-1's viewer compute destination 1024x768 (headless-2/3
   geometry) and then receive `xdg_toplevel Close` while heads 2–3 live?
3. Is the `wl_output` first-mode-wins capture correct on multi-output
   hosts, or should it track the output the surface is actually on?
