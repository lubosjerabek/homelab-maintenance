---
name: proxmox-ve
description: >-
  Use this skill for Proxmox VE (PVE) deep inspection, guest snapshot backups,
  point-release upgrades, safe reboots, and old-kernel cleanups over SSH.
---

# Proxmox VE Maintenance Skill

Detailed human-in-the-loop runbook for Proxmox VE nodes (part of
`homelab-maintenance`).

## Non-Negotiable Guardrails

1. **Always use `apt-get dist-upgrade`** (never `apt upgrade`).
2. **Hard-stop** if `apt-get -s dist-upgrade` proposes removing any core PVE
   package (`proxmox-ve`, `pve-manager`, `pve-qemu-kvm`, `qemu-server`,
   `pve-container`, `pve-cluster`, `corosync`, `zfsutils-linux`) or crosses a
   major PVE/Debian release (`pveXtoY` required).
3. **DNS awareness:** Check `inventory.toml` (`hosted_on` / `provides = ["dns"]`)
   and `/etc/resolv.conf`. Keep DNS guests running throughout package downloads
   and installs; warn before rebooting.
4. **Preserve a fallback kernel:** Only purge old kernel series *after*
   rebooting into the new kernel cleanly, keeping at least two kernels on the
   active series.

## Workflow

1. **Inspect & Dry-Run:**
   ```bash
   python3 "$HOME/.gemini/config/plugins/homelab-maintenance/scripts/homelab.py" check --target <id> --check-updates
   ```
2. **Pre-Upgrade Snapshot Backups (after approval):**
   ```bash
   ssh -o BatchMode=yes <ssh_target> 'vzdump <VMID_LIST> --storage <backup_storage> --compress zstd --mode snapshot'
   ```
3. **Apply Point-Release Upgrade (after approval):**
   ```bash
   ssh -o BatchMode=yes <ssh_target> 'DEBIAN_FRONTEND=noninteractive apt-get -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" -y dist-upgrade'
   ```
4. **Reboot & Verify (after explicit reboot approval):**
   ```bash
   ssh -o BatchMode=yes <ssh_target> 'nohup sh -c "sleep 2 && reboot" >/dev/null 2>&1 &'
   ```
   Wait ~75s, then re-run `homelab.py check --target <id>` (plus any hosted
   guests) to confirm the new kernel is active and all guests recovered.
5. **Old-Kernel Cleanup (only after clean reboot + approval):**
   Preview with `apt-get -s purge '<old-series-glob>'`, confirm `proxmox-ve`
   and the active kernel series are untouched, then run `apt-get -y purge` and
   `apt-get -y autoremove --purge`.
