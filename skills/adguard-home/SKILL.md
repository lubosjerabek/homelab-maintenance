---
name: adguard-home
description: >-
  Use this skill to inspect AdGuard Home and its host/LXC OS for updates,
  back up AdGuardHome.yaml, apply approved updates, and verify LAN DNS
  resolution immediately afterward.
---

# AdGuard Home Maintenance Skill

Human-in-the-loop runbook for AdGuard Home (running either in a Proxmox LXC
via `pct exec` or on a standalone SSH host).

## Non-Negotiable Guardrails

1. **DNS Impact Warning:** Updating or restarting AdGuard Home briefly drops
   LAN DNS unless a secondary DNS server is configured. Always warn the user
   before restarting or upgrading.
2. **Config Backup First:** Always back up `AdGuardHome.yaml` (and take a PVE
   LXC snapshot if hosted on Proxmox) before upgrading AdGuard Home.
3. **Immediate DNS Smoke Test:** Right after any AdGuard Home update or LXC
   reboot, verify DNS resolution against `dns_ip` (e.g., `dig @<dns_ip> +short
   deb.debian.org` or `python3` resolver check) before touching any other host.

## Workflow

1. **Read-Only Check (version vs. latest GitHub release + OS updates + DNS probe):**
   ```bash
   python3 "$HOME/.gemini/config/plugins/homelab-maintenance/scripts/homelab.py" check --target <id> --check-updates
   ```
2. **Backup (after approval):**
   - If hosted on PVE: `vzdump <vmid> --storage <backup_storage> --compress zstd --mode snapshot`
   - Copy `AdGuardHome.yaml` to a timestamped `.bak` file inside the container/host.
3. **Apply Approved Updates:**
   - **OS packages:** `apt-get dist-upgrade` (Debian/Ubuntu) or `apk upgrade`
     (Alpine) inside the LXC (`pct exec <vmid>`) or over SSH.
   - **AdGuard Home binary:** Prefer AdGuard Home's built-in updater API/UI
     (`POST /control/update`) or official install/update script (`-r` reinstall
     flag preserving config) depending on how it was originally installed.
4. **Verify DNS:**
   Re-run `homelab.py check --target <id>` to confirm AdGuard Home is running,
   reports the new version, and resolves DNS queries cleanly.
