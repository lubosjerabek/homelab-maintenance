---
name: qnap-nas
description: >-
  Use this skill to inspect QNAP NAS (QTS / QuTS hero) firmware, RAID/ZFS pool
  and SMART disk health, installed QPKG apps, and plan safe user-approved
  maintenance over SSH.
---

# QNAP NAS Maintenance Skill

Human-in-the-loop runbook for QNAP NAS appliances running QTS or QuTS hero.

## Non-Negotiable Guardrails

1. **Check Storage Health Before Any Firmware Update:**
   - **HARD STOP** if RAID/ZFS pool is degraded, rebuilding/resilvering, or a
     disk reports SMART failure or high uncorrectable sectors. Never update NAS
     firmware while an array is degraded or scrubbing.
2. **Check Active Consumers:**
   - If Proxmox, Home Assistant, or backup jobs mount NFS/SMB/iSCSI shares from
     the QNAP, pause backups or warn the user before rebooting the NAS.
3. **Firmware Updates Require Explicit Confirmation & Maintenance Window:**
   - QNAP firmware updates always reboot the NAS (~5–15 minutes). Review the
     QTS/QuTS hero changelog for known issues before applying.

## Workflow

1. **Read-Only Health & Version Check:**
   ```bash
   python3 "$HOME/.gemini/config/plugins/homelab-maintenance/scripts/homelab.py" check --target <id>
   ```
   Collects QTS/QuTS hero version & build, model, uptime, volume usage,
   RAID (`md_checker` / `/proc/mdstat`) or ZFS (`zpool status`) health, SMART
   summary, and installed QPKGs.
2. **Review & Plan:**
   - Highlight any storage/SMART warnings first.
   - Compare installed QTS/QuTS version against latest official release (web
     check or QNAP live-update check if enabled).
   - List outdated QPKG apps or Container Station workloads.
3. **Apply Approved Maintenance:**
   - QPKG updates (`qpkg_cli` / App Center) can usually run without rebooting.
   - Firmware updates: back up QNAP system settings first, ensure no active
     PVE/HA backup writes are running, apply via QNAP UI or QTS CLI, and
     re-run `homelab.py check --target <id>` after the NAS comes back online.
