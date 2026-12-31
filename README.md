# Homelab Maintenance

A modular, human-in-the-loop Antigravity plugin and CLI toolkit for inspecting
and safely maintaining your entire homelab from one unified dashboard.

## Supported Systems (v1)

| Adapter (`type`) | What It Checks | Connection |
| :--- | :--- | :--- |
| `pve` | Proxmox VE & Debian version, running vs. installed kernels, disk usage, running guests, `apt dist-upgrade` dry-run | SSH key |
| `adguard` | AdGuard Home version vs. latest upstream release, host/LXC OS updates, live DNS resolution smoke test | Proxmox `pct exec` or SSH + DNS |
| `homeassistant` | HA Core/OS/Supervisor version, **all pending `update.*` entities** (Core, OS, Add-ons, HACS, firmware), PVE VM status | HA REST API (`HA_TOKEN`) + optional PVE/SSH |
| `qnap` | QTS / QuTS hero version & build, model, uptime, volume capacity, RAID/ZFS & SMART health, installed QPKGs | SSH key |
| `pve_lxc` | Any Proxmox LXC container status (running/stopped), OS version, disk usage, and pending `apt`/`apk` updates | Proxmox `pct exec` |
| `network` | Router/AP/switch health & versions via pluggable drivers (`openwrt_ssh`, `mikrotik_ssh`, `unifi_api`, `tcp_http`) | SSH / API / HTTP-TCP |

## Extending with New Devices

- **Add another host of an existing type:** Append a `[[targets]]` block to
  `inventory.toml` — no code changes required.
- **Add a brand-new device type:** Drop a new Python module at
  `scripts/adapters/<type>.py` implementing:
  ```python
  def check(target: dict, ctx: AdapterContext, check_updates: bool = False) -> CheckResult:
      ...
  ```
  `scripts/homelab.py` auto-discovers adapters dynamically by `type`.

## Quick Start

1. Clone and symlink into Antigravity's plugins directory:
   ```bash
   git clone https://github.com/lubosjerabek/homelab-maintenance.git
   ln -s "$(pwd)/homelab-maintenance" "$HOME/.gemini/config/plugins/homelab-maintenance"
   ```

2. Create your private local inventory and (optional) secrets file (both are
   gitignored):
   ```bash
   cp inventory.example.toml inventory.toml
   cp .env.example .env && chmod 600 .env
   ```

3. Configure SSH key access for SSH-managed hosts:
   ```bash
   ssh-copy-id root@<pve-host>
   ```

4. Run the unified read-only health & update dashboard:
   ```bash
   python3 scripts/homelab.py check --check-updates
   ```

5. Preview or apply a deterministic, policy-driven upgrade (dry-run by default):
   ```bash
   # Preview backup plan, pending changes, and reboot_policy outcome:
   python3 scripts/homelab.py upgrade --target adguard

   # Apply backup -> upgrade -> reboot-need detection -> smoke test:
   python3 scripts/homelab.py upgrade --target adguard --apply

   # Authorize reboot when reboot_policy = "ask":
   python3 scripts/homelab.py upgrade --target adguard --apply --approve-reboot
   ```

## Per-Target `reboot_policy`

Configure `reboot_policy` per target in `inventory.toml` so critical
infrastructure (`pve`, `adguard`, `haos`, `qnap`, `network`) never reboots
unexpectedly while non-critical workloads can self-reboot only when needed:

| Policy | Behavior |
| :--- | :--- |
| `ask` *(default)* | Deterministically detects reboot need (`/var/run/reboot-required`, `needrestart`, kernel/`systemd`/`dbus`/`libc6`) and pauses unless `--approve-reboot` is passed |
| `if_needed` | Automatically reboots **only** when a reboot trigger is detected, then runs the post-reboot smoke test |
| `always` | Reboots after any applied upgrade, then runs the smoke test |
| `never` | Never reboots automatically; still reports whether a reboot is needed |

## Safety Model

- **Read-only by default:** `homelab.py check` never upgrades, reboots, or
  modifies services.
- **Human-in-the-loop:** Every mutating step (backups, upgrades, reboots,
  kernel purges) requires explicit user approval in the active session.
- **Dependency-aware:** Tracks `hosted_on`, `depends_on`, and `provides`
  (e.g., DNS, storage, hypervisor) so maintenance happens in a safe order.
- **Public-repo safe:** Real IPs, hostnames, and API tokens stay exclusively in
  gitignored `inventory.toml`, `.env`, and `~/.ssh/`.
