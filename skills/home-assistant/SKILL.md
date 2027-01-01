---
name: home-assistant
description: >-
  Use this skill to inspect Home Assistant OS (Core, Supervisor, OS, Add-ons,
  and update.* entities), trigger pre-update backups, and safely apply
  user-approved Home Assistant updates.
---

# Home Assistant Maintenance Skill

Human-in-the-loop runbook for Home Assistant OS (HAOS).

## Non-Negotiable Guardrails

1. **Always check breaking changes first:** For Home Assistant Core major
   monthly releases (`YYYY.M.0`) or HAOS upgrades, review the release notes
   before applying.
2. **Backup before updating:** Always create a fresh HA backup (or PVE VM
   snapshot if hosted on Proxmox) before applying Core, OS, or major Add-on
   updates.
3. **Order of updates inside HAOS:**
   1. Back up first.
   2. Update **Add-ons** (one by one or in small batches).
   3. Update **Home Assistant Core** (expect ~1–3 min restart).
   4. Update **Home Assistant OS** last (reboots the VM/host).
4. **Never expose `HA_TOKEN`** in command logs or chat output.

## Workflow

1. **Read-Only Check (all `update.*` entities + version + VM status):**
   ```bash
   python3 "$HOME/.gemini/config/plugins/homelab-maintenance/scripts/homelab.py" check --target <id>
   ```
   This queries `/api/config` and `/api/states` (`update.*` entities where
   `state == "on"`) so Core, Supervisor, HAOS, Add-ons, HACS, and device
   firmware updates all appear automatically.
2. **Present Pending Updates, Release-Notes Risk Assessment & Request Approval:**
   List each pending `update.*` entity (`friendly_name`: `installed_version` →
   `latest_version`, plus `release_url` surfaced in the check notes). Review
   the release notes and known issues for each pending release, report a risk
   rating (`Low` / `Medium` / `High`), highlight breaking changes and Proxmox
   VM caveats (note that `update.install` with `backup: true` only creates an
   in-HA backup — recommend a Proxmox VM snapshot before HAOS OS upgrades),
   and ask which updates the user wants to install.
3. **Apply Approved Updates (via HA REST API `update.install` or SSH `ha` CLI):**
   - Trigger backup first (`POST /api/services/backup/create_automatic` or
     `vzdump <vmid>` on PVE).
   - Call `POST /api/services/update/install` with `{"entity_id": "<entity>", "backup": true}`
     for each approved update entity (only after explicit user approval).
4. **Verify Recovery:**
   Wait for `/api/` to return HTTP 200 and re-run `homelab.py check --target <id>`
   to confirm the new versions are live and no errors occurred.
