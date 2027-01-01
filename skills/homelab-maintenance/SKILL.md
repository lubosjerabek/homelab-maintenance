---
name: homelab-maintenance
description: >-
  Use this skill when the user asks to inspect, check for updates, plan
  maintenance, or safely update their homelab across Proxmox VE, Home Assistant,
  AdGuard Home, QNAP NAS, LXC containers, or network gear.
---

# Homelab Maintenance Orchestrator

Unified, modular, human-in-the-loop maintenance workflow for your entire
homelab.

## Core Principles

1. **Read-Only Dashboard First:** Always start by running `homelab.py check`
   to collect live health, disk/RAID status, versions, and pending updates
   across all configured targets before proposing any change.
2. **Human-in-the-Loop Approval Gates:**
   - **NEVER** apply upgrades, trigger reboots, stop services/guests, or purge
     packages/kernels without explicit user approval in the current session.
   - If invoked from a scheduled/background automation (`/automation`), stop
     after generating the dashboard report — never mutate unattended.
3. **Dependency-Aware Ordering:**
   Follow the computed dependency order when planning a multi-system
   maintenance window:
   1. **Verify storage & backups first** (e.g., QNAP / PVE storage health).
   2. **Take pre-flight backups** (HA backup, AdGuard config backup, PVE
      `vzdump` snapshots).
   3. **Update leaf workloads** (HA add-ons/Core/OS, non-critical LXCs like
      Jenkins/LibreNMS).
   4. **Update DNS (`adguard`)** with an immediate DNS smoke test (`dig` /
      resolver check) before moving on.
   5. **Update hypervisor (`pve`) and NAS (`qnap`)** one at a time, rebooting
      only when explicitly approved and verifying all hosted guests and
      dependents recover cleanly.
   6. **Update network gear (router/switches/APs) last**, only with explicit
      warning that LAN/WAN connectivity will briefly drop.
4. **Never Leak Secrets:** Load tokens only from gitignored `.env` inside
   scripts; never print raw tokens in chat or commit `inventory.toml` / `.env`.

---

## Phase 1: Run Unified Health & Update Dashboard

Run the orchestrator script (note: outbound LAN SSH/HTTP requires running
outside a network-restricted sandbox):

```bash
python3 "$HOME/.gemini/config/plugins/homelab-maintenance/scripts/homelab.py" check --check-updates
```

Useful flags:
- `--target <id>` — check a single target (e.g., `--target pve-main` or
  `--target adguard`).
- `--type <type>` — check all targets of one type (e.g., `--type pve_lxc`).
- `--format markdown|json` — output human-readable dashboard (default
  `markdown`) or machine-readable `json`.
- Omit `--check-updates` for a fast purely read-only health check without
  running `apt-get update`.

If `inventory.toml` does not exist yet, tell the user to copy
`inventory.example.toml` to `inventory.toml` and fill in their hosts.

---

## Phase 2: Review Dashboard, Release Notes & Propose Maintenance Plan

Present the dashboard clearly to the user, highlighting:
- **Actionable updates** (grouped in safe dependency order)
- **Release-Notes Review & Risk Assessment (Mandatory When Updates Are Pending):**
  Whenever any target has pending updates (especially when `release_url` /
  release-notes links are surfaced in the dashboard, or for major/minor OS,
  hypervisor, DNS, NAS firmware, or Home Assistant Core/OS/Add-on releases),
  review the official release notes and known issues *before* proposing
  upgrades, and include a concise assessment in the report for each pending
  update:
  - **Risk rating** (`Low` / `Medium` / `High`) and rationale (e.g., patch vs.
    major `.0` release, kernel/runtime jumps, breaking changes)
  - **Key changes & breaking changes** from the release notes (with links)
  - **Environment-specific caveats** (e.g., Proxmox VM/LXC snapshot needed in
    addition to in-guest backups, USB passthrough quirks, DNS outage window,
    reboot requirements)
  - **Recommendation** (e.g., safe to apply after snapshot/backup, or defer to
    a `.1` point release)
- **Warnings / health alerts** (high disk usage, degraded RAID/SMART, failed
  services, pending reboots)
- **Unconfigured targets** (brief setup instructions only if relevant)
- **Impact notice** (which guests/DNS/network links will briefly drop if
  rebooted)

Ask the user which targets they want to back up and update in this window.

---

## Phase 3: Deterministic Policy-Driven Upgrade (Only After Approval)

Use `homelab.py upgrade` to execute the repeatable backup → upgrade → reboot
detection → smoke-test pipeline deterministically. It defaults to **dry-run**
(no changes) unless `--apply` is explicitly passed:

```bash
# 1. Always preview first (safe dry-run, shows backup & reboot_policy plan):
python3 "$HOME/.gemini/config/plugins/homelab-maintenance/scripts/homelab.py" upgrade --target <id>

# 2. Apply after explicit user approval (honors per-target reboot_policy in inventory.toml):
python3 "$HOME/.gemini/config/plugins/homelab-maintenance/scripts/homelab.py" upgrade --target <id> --apply

# 3. If reboot_policy = "ask" flags approval_required, pass --approve-reboot only after the user approves:
python3 "$HOME/.gemini/config/plugins/homelab-maintenance/scripts/homelab.py" upgrade --target <id> --apply --approve-reboot
```

Per-target `reboot_policy` values in `inventory.toml`:
- `ask` *(default for critical infra)*: detects reboot need and pauses for `--approve-reboot`.
- `if_needed` *(good for leaf LXCs)*: reboots automatically only when kernel/`systemd`/`dbus`/`libc6` or `/var/run/reboot-required` flags it.
- `always`: always reboots after applying changes.
- `never`: never reboots automatically.

Before executing any mutation on a specific system, also read its dedicated
skill runbook for platform-specific edge cases (such as PVE old-kernel cleanup
or QNAP firmware):
- **Proxmox VE:** [proxmox-ve/SKILL.md](../proxmox-ve/SKILL.md)
- **Home Assistant:** [home-assistant/SKILL.md](../home-assistant/SKILL.md)
- **AdGuard Home:** [adguard-home/SKILL.md](../adguard-home/SKILL.md)
- **QNAP NAS:** [qnap-nas/SKILL.md](../qnap-nas/SKILL.md)

After any update or reboot, re-run `homelab.py check` (without
`--check-updates`) to confirm every target and dependent service is healthy.
