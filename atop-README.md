# atop — PiX OS Surface Orchestrator & Z-Axis Multi-Socket Harness

Monitor-and-control surface for Wayland display testing, multi-socket `nori` headless persistent servers, and cross-fleet desktop mobility over Tailscale.

- **CLI**: `atop` (symlinked into `~/.local/bin/atop`)
- **Core Modules**:
  - `runtime/atop/atop`: Primary CLI frontend and test supervisor
  - `runtime/atop/zaxis_manager.py`: Multi-socket nori display server orchestrator
  - `runtime/atop/surface_manager.py`: Surface Provider Interface (SPI) compiler
  - `runtime/atop/nori_viewer.py`: Multi-head 1:1 streaming viewer (TigerVNC / wayvnc)
  - `runtime/atop/zaxis_menu.py`: GTK3 Layer Shell visual session switcher (`Super+Z`)
- **Architecture Reference**: [`docs/architecture/ATOP_NORI_ZAXIS_ARCHITECTURE.md`](file:///home/super/pixos/docs/architecture/ATOP_NORI_ZAXIS_ARCHITECTURE.md) — Canonical reference for `atop` & `nori` Z-axis addressing, frame clock pacing, SMART transport, `fit_output.py`, Session Lock, and fleet observability.
- **Tests**: `python3 -m unittest runtime/atop/tests/test_atop.py runtime/atop/tests/test_surface_manager.py runtime/atop/tests/test_zaxis_manager.py`

---

## 1. Multi-Socket Z-Axis (`atop slot` / `atop zaxis`)

Every node in the fleet has an independent Z-axis stack:
- **Slot 0**: Host Physical Compositor (`wayland-1` / `wayland-0`)
- **Slot 1..N**: Independent headless persistent `nori` servers (`wayland-nori-1`, `wayland-nori-2`, ...)

```bash
# 1. Discover all slots across the fleet (@tp, @inspiron) in real time
atop slot list
atop slot list --node inspiron
atop slot list --json

# 2. Control headless nori slots (systemd templated units)
atop slot start 1
atop slot stop 2 --node inspiron

# 3. Spawn any application directly into a target slot
atop slot run 1 alacritty -e btop
atop slot run 2 firefox --node inspiron

# 4. Attach multi-head viewer into a slot
atop slot attach 1
atop slot attach 1 --mode nested-full --node inspiron
atop slot detach

# 5. Capture instant headless framebuffers without attaching
atop slot shot 1 --head 1 --out /tmp/slot1.png
atop slot shot 2 --head 1 --node inspiron --out /tmp/inspiron_slot2.png
```

---

## 2. Surface Provider Interface (`atop surface`)

```bash
# Audit registered SPI surfaces across shelf/, dock/, huds/, and nav/
atop surface list
atop surface validate
atop surface sync

# Multi-socket surface deployment
atop surface spawn zaxis-menu --slot 1
atop surface spawn pocket --slot 1 --node inspiron
```

---

## 3. Z-Axis Visual Switcher (`Super+Z`)

Press `Super+Z` on the host desktop (or run `atop menu`) to launch the GTK3 Layer Shell visual overlay:
- Live horizontal deck of all available slots across the fleet.
- Live thumbnails, active application pills, and connection badges.
- Instant hotkey switching: `0` (Host), `1..9` (Slots), `f` (Toggle Nested Fulls), `d` (Detach), `Esc` (Close).

---

## 4. Session Lock (`Mod+Esc`) — the user's "lifesaver"

> **Agent note:** any mention of `mod+esc` means the SESSION LOCK toggle.
> It locks keyboard AND gestures INTO the focused session — local slot or
> remote node viewer — and it is the user's primary navigation control when
> working inside niri sessions. Never rewire it to detach/escape-windowed;
> that mistake was made once (Oct 2026) and undid the established behavior.

- **Semantics:** unified keyboard+gesture capture toggle. LOCKED = keys and
  touchpad/touch gestures route into the focused session; UNLOCKED = they
  route to the host. Fires a "Session Lock" notify-send HUD on each toggle.
- **Established in `~/pixos/desktop/nori` (symlinked standalone repo, NOT monorepo content):**
  `66cf0281` (gesture lock + slot passthrough), `3e1b4546` (unified Mod+Esc
  + HUD). niri core: `is_inhibiting_gestures() == is_inhibiting_shortcuts()`,
  manual set `manual_shortcuts_inhibited_surfaces`.
- **Wiring (keyd shadows Super, so the F20 path is the real one):**
  physical `Mod+Esc` → keyd `C-S-A-f20` (`/etc/keyd/default.conf`) →
  niri `Ctrl+Alt+Shift+XF86AudioMicMute` (XKB inet-evdev remaps evdev F20!)
  → `toggle-keyboard-shortcuts-inhibit` with `allow-inhibiting=false`.
  See `system/configuration/config/niri/keybindings.kdl` (Hardware Escape
  Chords block). The parallel `Super+Escape` bind exists but is unreachable
  while keyd owns the Super key.
- **Escape OUT of nested-full** (windowed mode / detach) is a separate
  action living in the Super+Z menu (`d` / Detach) and
  `nori_viewer.py escape_nested()`. Do not conflate the two.

---

## 5. Fleet Deploy, Standby Guardrails, Agent Claims & `[Mod+Z]` Dev Panel

- **Dynamic Fleet Discovery**: `zaxis_manager.py` discovers peers from `~/.config/pixos/fleet`, online Tailscale peers (`tailscale status --json`), and `DEFAULT_FLEET_NODES`, probing slots in parallel.
- **Cross-Device `nori` Deploy (`atop deploy`)**:
  ```bash
  atop deploy --node bl          # Atomically install ~/.local/bin/nori & restart active headless slots
  atop deploy --build --all      # Build ~/pixos/desktop/nori, deploy fleet-wide, report version
  ```
- **Standby Guardrails (`atop slot reset`)**:
  - `atop slot reset <slot> [--node N]` clears `nori-burst-<slot>`, throttles slot surfaces, and freezes `nori-surfaces@<slot>.service` back to 0–5 Hz standby.
  - `spawn` automatically provisions `wayland-nori-<slot>` (`atop slot start`), claims the head on the target node (`HeadLeaseManager`), and runs `release` + `atop slot reset` on exit.
- **`[Mod+Z]` Dev Panel (`zaxis_menu.py`)**: Press `v` (or click `Dev [v]`) to open the collapsible Developer & Monitoring drawer showing per-slot CPU/RSS, clock state (`BURST` vs `0-5Hz`), `FreezerState`/throttle, claim status, RTT latency, live `journalctl` logs (`Logs`), and `Start`/`Restart`/`Stop`/`Freeze`/`Thaw`/`Throttle`/`Release Claim`/`Deploy nori`/`Reset Standby` controls.
- **Fleet Claims UI & System Checks**: `display-menu.py` includes `Agent Claims & Fleet Sockets` (`agent-claims`), and `pixos hydrate --verify` / `install.sh` run `check_headless_and_remote_integrations()` (`atop`, `nori`, `nori@.service`, `ssh`, `tailscale`, `wayvnc`, `wlvncc`, `grim`, `atop doctor`, and WARP/Tailscale policy-routing coexistence).
