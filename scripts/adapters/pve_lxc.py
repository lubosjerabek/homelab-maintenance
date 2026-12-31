from __future__ import annotations

import re
from typing import Any

import time

from .base import (
    AdapterContext,
    CheckResult,
    UpgradeResult,
    detect_reboot_needed,
    get_reboot_policy,
    is_placeholder,
    parse_apt_inst_packages,
    parse_sections,
    resolve_reboot_decision,
    run_ssh,
)


def check(
    target: dict[str, Any],
    ctx: AdapterContext,
    check_updates: bool = False,
) -> CheckResult:
    tid = target["id"]
    name = target.get("name", tid)
    vmid = target.get("vmid")
    parent_ssh, parent_port = ctx.resolve_parent_ssh(target)

    if not vmid or is_placeholder(parent_ssh):
        return CheckResult(
            id=tid,
            name=name,
            type="pve_lxc",
            status="unconfigured",
            notes=["Set hosted_on (pointing to a PVE target) and vmid in inventory.toml."],
        )

    inner_cmd = r'''
echo "=== OS ==="
cat /etc/os-release 2>/dev/null || true
echo "=== DISK ==="
df -h / 2>/dev/null || true
'''
    if check_updates:
        inner_cmd += r'''
echo "=== PKG ==="
if command -v apt-get >/dev/null 2>&1; then
  echo "PKG_MGR=apt"
  apt-get update -qq 2>&1 || true
  apt-get -s dist-upgrade 2>&1 || true
elif command -v apk >/dev/null 2>&1; then
  echo "PKG_MGR=apk"
  apk update -q 2>&1 || true
  apk version -l '<' 2>&1 || true
else
  echo "PKG_MGR=unknown"
fi
'''

    remote_script = f'''
STATUS=$(pct status {int(vmid)} 2>/dev/null || true)
echo "=== LXC_STATUS ==="
echo "$STATUS"
if echo "$STATUS" | grep -q "running"; then
  pct exec {int(vmid)} -- sh -s <<'INNER_EOF'
{inner_cmd}
INNER_EOF
fi
'''

    rc, stdout, stderr = run_ssh(
        parent_ssh,
        remote_script,
        port=parent_port,
        timeout=ctx.ssh_timeout,
        shell="sh",
    )
    if rc != 0:
        err = (stderr or stdout).strip().splitlines()
        return CheckResult(
            id=tid,
            name=name,
            type="pve_lxc",
            status="unreachable",
            warnings=[err[-1] if err else f"SSH to PVE host failed (rc={rc})"],
        )

    sec = parse_sections(stdout)
    lxc_status = sec.get("LXC_STATUS", "").strip()
    if "running" not in lxc_status:
        return CheckResult(
            id=tid,
            name=name,
            type="pve_lxc",
            status="stopped",
            current_version=f"CT {vmid} (stopped)",
            update_summary="Skipped (stopped)",
            notes=[f"LXC {vmid} on {target.get('hosted_on')} is not running."],
        )

    os_text = sec.get("OS", "")
    pretty = re.search(r'^PRETTY_NAME="([^"]+)"', os_text, re.MULTILINE)
    current_version = pretty.group(1) if pretty else f"CT {vmid} (running)"

    disk_health = "-"
    warnings: list[str] = []
    for line in sec.get("DISK", "").splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 6:
            disk_health = f"/ {cols[4]} ({cols[3]} free)"
            try:
                if int(cols[4].rstrip("%")) >= 85:
                    warnings.append(f"High disk usage on CT {vmid}: {disk_health}")
            except ValueError:
                pass

    available_updates: int | None = None
    update_summary = "Not checked (pass --check-updates)"
    status = "ok"

    if check_updates:
        pkg_text = sec.get("PKG", "")
        if "PKG_MGR=apt" in pkg_text:
            m = re.search(
                r"(\d+)\s+upgraded,\s+(\d+)\s+newly installed,\s+(\d+)\s+to remove",
                pkg_text,
            )
            if m:
                upg, new_i, rem = int(m.group(1)), int(m.group(2)), int(m.group(3))
                available_updates = upg + new_i
                update_summary = "Up to date" if available_updates == 0 else f"{upg} upg, {new_i} new, {rem} rem"
                if available_updates > 0:
                    status = "updates_available"
        elif "PKG_MGR=apk" in pkg_text:
            lines = [
                ln for ln in pkg_text.splitlines()
                if "<" in ln and not ln.startswith("Installed:")
            ]
            available_updates = len(lines)
            update_summary = "Up to date" if available_updates == 0 else f"{available_updates} apk pkg(s)"
            if available_updates > 0:
                status = "updates_available"
        else:
            update_summary = "Unknown package manager"

    if warnings and status == "ok":
        status = "warning"

    return CheckResult(
        id=tid,
        name=name,
        type="pve_lxc",
        status=status,
        current_version=current_version,
        available_updates=available_updates,
        update_summary=update_summary,
        disk_health=disk_health,
        warnings=warnings,
    )


def upgrade(
    target: dict[str, Any],
    ctx: AdapterContext,
    *,
    apply: bool = False,
    skip_backup: bool = False,
    approve_reboot: bool = False,
    entities: list[str] | None = None,
) -> UpgradeResult:
    del entities
    tid = target["id"]
    name = target.get("name", tid)
    policy = get_reboot_policy(target)
    vmid = target.get("vmid")
    parent_ssh, parent_port = ctx.resolve_parent_ssh(target)
    backup_storage = ctx.resolve_backup_storage(target)
    do_backup = bool(target.get("backup_before_upgrade", True)) and not skip_backup

    if not vmid or is_placeholder(parent_ssh):
        return UpgradeResult(
            id=tid, name=name, type="pve_lxc", mode="dry_run" if not apply else "applied",
            status="unconfigured", reboot_policy=policy,
            notes=["Set hosted_on and vmid in inventory.toml."],
        )

    sim_script = f'''
STATUS=$(pct status {int(vmid)} 2>/dev/null || true)
echo "=== LXC_STATUS ==="
echo "$STATUS"
if echo "$STATUS" | grep -q "running"; then
  pct exec {int(vmid)} -- sh -s <<'INNER_EOF'
echo "=== REBOOT_FILE ==="
[ -f /var/run/reboot-required ] && echo YES || echo NO
echo "=== PKG ==="
if command -v apt-get >/dev/null 2>&1; then
  echo "PKG_MGR=apt"
  apt-get update -qq 2>&1 || true
  apt-get -s dist-upgrade 2>&1 || true
elif command -v apk >/dev/null 2>&1; then
  echo "PKG_MGR=apk"
  apk update -q 2>&1 || true
  apk version -l '<' 2>&1 || true
fi
INNER_EOF
fi
'''
    rc, stdout, stderr = run_ssh(parent_ssh, sim_script, port=parent_port, timeout=ctx.ssh_timeout, cmd_timeout=90)
    if rc != 0:
        return UpgradeResult(
            id=tid, name=name, type="pve_lxc", mode="dry_run" if not apply else "applied",
            status="error", reboot_policy=policy,
            warnings=[(stderr or stdout).strip() or f"SSH failed (rc={rc})"],
        )

    sec = parse_sections(stdout)
    if "running" not in sec.get("LXC_STATUS", ""):
        return UpgradeResult(
            id=tid, name=name, type="pve_lxc", mode="dry_run" if not apply else "applied",
            status="stopped", reboot_policy=policy,
            upgraded_summary="Skipped (container stopped)",
        )

    pkg_text = sec.get("PKG", "")
    reboot_file_before = sec.get("REBOOT_FILE", "").strip() == "YES"
    pkg_mgr = "apt" if "PKG_MGR=apt" in pkg_text else ("apk" if "PKG_MGR=apk" in pkg_text else "unknown")

    inst_pkgs: list[str] = []
    upg_count = 0
    if pkg_mgr == "apt":
        m = re.search(r"(\d+)\s+upgraded,\s+(\d+)\s+newly installed,\s+(\d+)\s+to remove", pkg_text)
        if m:
            upg_count = int(m.group(1)) + int(m.group(2))
        inst_pkgs = parse_apt_inst_packages(pkg_text)
    elif pkg_mgr == "apk":
        lines = [ln for ln in pkg_text.splitlines() if "<" in ln and not ln.startswith("Installed:")]
        upg_count = len(lines)
        inst_pkgs = [ln.split()[0] for ln in lines if ln.split()]

    reboot_needed, reboot_reasons = detect_reboot_needed(
        upgraded_packages=inst_pkgs,
        reboot_required_file=reboot_file_before,
    )
    has_changes = upg_count > 0

    if not has_changes and not reboot_needed:
        return UpgradeResult(
            id=tid, name=name, type="pve_lxc", mode="dry_run" if not apply else "applied",
            status="up_to_date", reboot_policy=policy,
            upgraded_summary="Up to date (0 packages)",
            smoke_test="Not needed",
        )

    planned_decision = resolve_reboot_decision(
        policy=policy, reboot_needed=reboot_needed, changes_applied=has_changes, approve_reboot=approve_reboot,
    )
    if not apply:
        notes = []
        if do_backup:
            notes.append(f"Would snapshot CT {vmid} to '{backup_storage}'")
        if reboot_reasons:
            notes.append("Reboot triggers: " + "; ".join(reboot_reasons))
        notes.append(f"Under reboot_policy='{policy}': {planned_decision}")
        return UpgradeResult(
            id=tid, name=name, type="pve_lxc", mode="dry_run", status="dry_run",
            reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
            reboot_action=f"planned:{planned_decision}",
            upgraded_summary=f"{upg_count} package(s) ({pkg_mgr})",
            notes=notes,
        )

    notes: list[str] = []
    warnings: list[str] = []
    backup_desc: str | None = None

    if do_backup and has_changes:
        b_rc, b_out, b_err = run_ssh(
            parent_ssh,
            f"vzdump {int(vmid)} --storage {backup_storage} --compress zstd --mode snapshot",
            port=parent_port, timeout=ctx.ssh_timeout, cmd_timeout=600,
        )
        if b_rc != 0:
            return UpgradeResult(
                id=tid, name=name, type="pve_lxc", mode="applied", status="error",
                reboot_policy=policy,
                warnings=[f"vzdump {vmid} failed (rc={b_rc}): {(b_err or b_out).strip()[-300:]}"],
            )
        backup_desc = f"vzdump {vmid} -> {backup_storage}"
        notes.append(f"Backup created: {backup_desc}")

    if has_changes:
        if pkg_mgr == "apt":
            inner = (
                'DEBIAN_FRONTEND=noninteractive apt-get '
                '-o Dpkg::Options::="--force-confdef" '
                '-o Dpkg::Options::="--force-confold" '
                '-y dist-upgrade && '
                'DEBIAN_FRONTEND=noninteractive apt-get -y autoremove --purge && apt-get clean'
            )
        elif pkg_mgr == "apk":
            inner = "apk upgrade"
        else:
            return UpgradeResult(
                id=tid, name=name, type="pve_lxc", mode="applied", status="error",
                reboot_policy=policy, warnings=["Unsupported package manager."],
            )
        u_rc, u_out, u_err = run_ssh(
            parent_ssh,
            f"pct exec {int(vmid)} -- sh -s <<'INNER_EOF'\n{inner}\nINNER_EOF\n",
            port=parent_port, timeout=ctx.ssh_timeout, cmd_timeout=600,
        )
        if u_rc != 0:
            return UpgradeResult(
                id=tid, name=name, type="pve_lxc", mode="applied", status="error",
                reboot_policy=policy, backup_taken=backup_desc,
                warnings=[f"Upgrade failed (rc={u_rc}): {(u_err or u_out).strip()[-400:]}"],
                notes=notes,
            )

    post_rc, post_out, _ = run_ssh(
        parent_ssh,
        f"pct exec {int(vmid)} -- sh -c '[ -f /var/run/reboot-required ] && echo YES || echo NO'",
        port=parent_port, timeout=ctx.ssh_timeout,
    )
    reboot_needed, reboot_reasons = detect_reboot_needed(
        upgraded_packages=inst_pkgs,
        reboot_required_file=(post_rc == 0 and post_out.strip() == "YES"),
    )
    decision = resolve_reboot_decision(
        policy=policy, reboot_needed=reboot_needed, changes_applied=has_changes, approve_reboot=approve_reboot,
    )

    final_status = "ok"
    reboot_action = decision
    if decision == "reboot":
        run_ssh(parent_ssh, f"pct reboot {int(vmid)}", port=parent_port, timeout=ctx.ssh_timeout, cmd_timeout=60)
        time.sleep(6)
        reboot_action = "rebooted"
        notes.append(f"Rebooted CT {vmid} per reboot_policy='{policy}'")
    elif decision == "approval_required":
        final_status = "approval_required"
        notes.append("Reboot required under reboot_policy='ask'. Re-run with --apply --approve-reboot.")

    post_check = check(target, ctx, check_updates=False)
    return UpgradeResult(
        id=tid, name=name, type="pve_lxc", mode="applied", status=final_status,
        reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
        reboot_action=reboot_action, backup_taken=backup_desc,
        upgraded_summary=f"{upg_count} package(s) ({pkg_mgr})" if has_changes else "Reboot only",
        smoke_test=f"{post_check.status.upper()} ({post_check.current_version})",
        notes=notes, warnings=warnings + post_check.warnings,
    )
