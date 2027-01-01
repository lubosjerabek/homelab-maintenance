from __future__ import annotations

import re
from typing import Any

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
    wait_for_ssh,
)

CRITICAL_PVE_PACKAGES = {
    "proxmox-ve",
    "pve-manager",
    "pve-qemu-kvm",
    "qemu-server",
    "pve-container",
    "pve-cluster",
    "corosync",
    "zfsutils-linux",
}


def check(
    target: dict[str, Any],
    ctx: AdapterContext,
    check_updates: bool = False,
) -> CheckResult:
    tid = target["id"]
    name = target.get("name", tid)
    ssh_target = target.get("ssh_target")
    ssh_port = int(target.get("ssh_port", 22))

    if is_placeholder(ssh_target):
        return CheckResult(
            id=tid,
            name=name,
            type="pve",
            status="unconfigured",
            notes=["Set ssh_target in inventory.toml and copy your SSH key with ssh-copy-id."],
        )

    remote_script = r'''
echo "=== PVE_VERSION ==="
pveversion -v 2>/dev/null || true

echo "=== OS_RELEASE ==="
cat /etc/os-release 2>/dev/null || true

echo "=== KERNEL ==="
uname -r
if [ -f /var/run/reboot-required ]; then
  echo "REBOOT_REQUIRED=yes"
else
  echo "REBOOT_REQUIRED=no"
fi

echo "=== DISK ==="
df -h / /boot /boot/efi 2>/dev/null | awk '!seen[$0]++' || df -h /

echo "=== GUESTS ==="
qm list 2>/dev/null | awk 'NR>1 {print "VM:" $1 ":" $2 ":" $3}'
pct list 2>/dev/null | awk 'NR>1 {print "CT:" $1 ":" $NF ":" $2}'

echo "=== KERNELS_INSTALLED ==="
dpkg-query -W -f='${Package}\n' 'proxmox-kernel-*' 2>/dev/null | sort || true
'''

    if check_updates:
        remote_script += r'''
echo "=== APT_SIM ==="
apt-get update -qq 2>&1 || true
apt-get -s dist-upgrade 2>&1 || true
'''

    rc, stdout, stderr = run_ssh(
        ssh_target,
        remote_script,
        port=ssh_port,
        timeout=ctx.ssh_timeout,
        shell="sh",
    )
    if rc != 0:
        err = (stderr or stdout).strip().splitlines()
        msg = err[-1] if err else f"SSH exited with code {rc}"
        return CheckResult(
            id=tid,
            name=name,
            type="pve",
            status="unreachable",
            warnings=[msg],
            notes=[f"Verify SSH key auth: ssh-copy-id {ssh_target}"],
        )

    sec = parse_sections(stdout)
    pve_ver_text = sec.get("PVE_VERSION", "")
    os_text = sec.get("OS_RELEASE", "")
    kernel_text = sec.get("KERNEL", "")
    disk_text = sec.get("DISK", "")
    guests_text = sec.get("GUESTS", "")
    kernels_text = sec.get("KERNELS_INSTALLED", "")

    pve_match = re.search(r"^proxmox-ve:\s*([^\s(]+)", pve_ver_text, re.MULTILINE)
    mgr_match = re.search(r"^pve-manager:\s*([^\s(]+)", pve_ver_text, re.MULTILINE)
    deb_match = re.search(r'^DEBIAN_VERSION_FULL="?([^"\n]+)"?', os_text, re.MULTILINE)
    if not deb_match:
        deb_match = re.search(r'^VERSION_ID="?([^"\n]+)"?', os_text, re.MULTILINE)

    kernel_lines = kernel_text.splitlines()
    running_kernel = kernel_lines[0].strip() if kernel_lines else "?"
    reboot_req = "REBOOT_REQUIRED=yes" in kernel_text

    version_parts = []
    if pve_match:
        version_parts.append(f"PVE {pve_match.group(1)}")
    if mgr_match and (not pve_match or mgr_match.group(1) != pve_match.group(1)):
        version_parts.append(f"mgr {mgr_match.group(1)}")
    if deb_match:
        version_parts.append(f"Deb {deb_match.group(1)}")
    version_parts.append(f"k:{running_kernel}")
    current_version = " / ".join(version_parts)

    warnings: list[str] = []
    notes: list[str] = []

    # Disk summary
    disk_parts: list[str] = []
    for line in disk_text.splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 6:
            pct_str = cols[4]
            avail = cols[3]
            mount = cols[5]
            disk_parts.append(f"{mount} {pct_str} ({avail} free)")
            try:
                pct = int(pct_str.rstrip("%"))
                if pct >= 85:
                    warnings.append(f"High disk usage on {mount}: {pct_str} ({avail} free)")
            except ValueError:
                pass
    disk_health = ", ".join(disk_parts) if disk_parts else "-"

    # Running guests summary
    running_guests: list[str] = []
    for line in guests_text.splitlines():
        parts = line.split(":")
        if len(parts) == 4 and parts[3] == "running":
            running_guests.append(f"{parts[0]} {parts[1]} ({parts[2]})")
    if running_guests:
        notes.append("Running guests: " + ", ".join(running_guests))

    # Detect leftover older kernel series
    running_series_match = re.match(r"^(\d+\.\d+)\.", running_kernel)
    if running_series_match:
        running_series = running_series_match.group(1)
        old_series = set()
        for pkg in kernels_text.splitlines():
            m = re.match(r"^proxmox-kernel-(\d+\.\d+)", pkg.strip())
            if m and m.group(1) != running_series:
                old_series.add(m.group(1))
        if old_series:
            notes.append(
                f"Old kernel series installed ({', '.join(sorted(old_series))}) — eligible for cleanup"
            )

    # APT dry-run analysis
    available_updates: int | None = None
    update_summary = "Not checked (pass --check-updates)"
    status = "ok"
    details: dict[str, Any] = {}

    if check_updates:
        apt_sim = sec.get("APT_SIM", "")
        summary_match = re.search(
            r"(\d+)\s+upgraded,\s+(\d+)\s+newly installed,\s+(\d+)\s+to remove",
            apt_sim,
        )
        if summary_match:
            upgraded = int(summary_match.group(1))
            newly_installed = int(summary_match.group(2))
            to_remove = int(summary_match.group(3))
            available_updates = upgraded + newly_installed
            if available_updates == 0 and to_remove == 0:
                update_summary = "Up to date"
            else:
                update_summary = f"{upgraded} upg, {newly_installed} new, {to_remove} rem"
                status = "updates_available"

            removed_pkgs = re.findall(r"^Remv\s+([^\s]+)", apt_sim, re.MULTILINE)
            risky = sorted(set(removed_pkgs) & CRITICAL_PVE_PACKAGES)
            if risky:
                warnings.append(
                    f"HARD STOP: dist-upgrade wants to remove core PVE package(s): {', '.join(risky)}"
                )
                status = "warning"
            elif to_remove > 0:
                notes.append(f"Removals proposed: {', '.join(removed_pkgs[:8])}")

            inst_pkgs = parse_apt_inst_packages(apt_sim)
            if re.search(r"^Inst\s+proxmox-kernel-", apt_sim, re.MULTILINE):
                notes.append("Includes kernel update (reboot will be needed)")
            if available_updates > 0 and any(
                p in CRITICAL_PVE_PACKAGES or p.startswith("proxmox-kernel-")
                for p in inst_pkgs
            ):
                pve_release_url = "https://pve.proxmox.com/wiki/Roadmap"
                notes.append(f"Proxmox VE release notes: {pve_release_url}")
                details["release_urls"] = [pve_release_url]
        else:
            warnings.append("Could not parse apt-get -s dist-upgrade output")
            status = "warning"

    if reboot_req:
        warnings.append("Host reports reboot required")
        if status == "ok":
            status = "warning"
    elif warnings and status == "ok":
        status = "warning"

    return CheckResult(
        id=tid,
        name=name,
        type="pve",
        status=status,
        current_version=current_version,
        available_updates=available_updates,
        update_summary=update_summary,
        reboot_required=reboot_req,
        disk_health=disk_health,
        notes=notes,
        warnings=warnings,
        details=details,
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
    ssh_target = target.get("ssh_target")
    ssh_port = int(target.get("ssh_port", 22))
    backup_storage = ctx.resolve_backup_storage(target)
    do_backup = bool(target.get("backup_before_upgrade", True)) and not skip_backup

    if is_placeholder(ssh_target):
        return UpgradeResult(
            id=tid, name=name, type="pve", mode="dry_run" if not apply else "applied",
            status="unconfigured", reboot_policy=policy,
            notes=["Set ssh_target in inventory.toml first."],
        )

    preflight_script = r'''
echo "=== GUESTS ==="
qm list 2>/dev/null | awk 'NR>1 && $3=="running" {print $1}'
pct list 2>/dev/null | awk 'NR>1 && $2=="running" {print $1}'
echo "=== REBOOT_FILE ==="
[ -f /var/run/reboot-required ] && echo YES || echo NO
echo "=== APT_SIM ==="
apt-get update -qq 2>&1 || true
apt-get -s dist-upgrade 2>&1 || true
'''
    rc, stdout, stderr = run_ssh(ssh_target, preflight_script, port=ssh_port, timeout=ctx.ssh_timeout)
    if rc != 0:
        return UpgradeResult(
            id=tid, name=name, type="pve", mode="dry_run" if not apply else "applied",
            status="error", reboot_policy=policy,
            warnings=[(stderr or stdout).strip() or f"SSH failed (rc={rc})"],
        )

    sec = parse_sections(stdout)
    apt_sim = sec.get("APT_SIM", "")
    running_vmids = [x.strip() for x in sec.get("GUESTS", "").splitlines() if x.strip().isdigit()]
    reboot_file_before = sec.get("REBOOT_FILE", "").strip() == "YES"

    summary_match = re.search(
        r"(\d+)\s+upgraded,\s+(\d+)\s+newly installed,\s+(\d+)\s+to remove",
        apt_sim,
    )
    if not summary_match:
        return UpgradeResult(
            id=tid, name=name, type="pve", mode="dry_run" if not apply else "applied",
            status="error", reboot_policy=policy,
            warnings=["Could not parse apt-get -s dist-upgrade output."],
        )

    upgraded = int(summary_match.group(1))
    newly_installed = int(summary_match.group(2))
    to_remove = int(summary_match.group(3))
    inst_pkgs = parse_apt_inst_packages(apt_sim)
    removed_pkgs = re.findall(r"^Remv\s+([^\s]+)", apt_sim, re.MULTILINE)
    risky = sorted(set(removed_pkgs) & CRITICAL_PVE_PACKAGES)

    if risky:
        return UpgradeResult(
            id=tid, name=name, type="pve", mode="dry_run" if not apply else "applied",
            status="blocked", reboot_policy=policy,
            upgraded_summary=f"{upgraded} upg, {newly_installed} new, {to_remove} rem",
            warnings=[f"HARD STOP: core PVE package removal proposed: {', '.join(risky)}"],
        )

    reboot_needed, reboot_reasons = detect_reboot_needed(
        upgraded_packages=inst_pkgs,
        reboot_required_file=reboot_file_before,
    )
    has_changes = (upgraded + newly_installed + to_remove) > 0

    if not has_changes and not reboot_needed:
        return UpgradeResult(
            id=tid, name=name, type="pve", mode="dry_run" if not apply else "applied",
            status="up_to_date", reboot_policy=policy,
            upgraded_summary="Up to date (0 packages)",
            smoke_test="Not needed",
        )

    planned_decision = resolve_reboot_decision(
        policy=policy,
        reboot_needed=reboot_needed,
        changes_applied=has_changes,
        approve_reboot=approve_reboot,
    )

    if not apply:
        notes = []
        if do_backup and running_vmids:
            notes.append(f"Would snapshot running guests ({', '.join(running_vmids)}) to '{backup_storage}'")
        if reboot_reasons:
            notes.append("Reboot triggers: " + "; ".join(reboot_reasons))
        notes.append(f"Under reboot_policy='{policy}': {planned_decision}")
        return UpgradeResult(
            id=tid, name=name, type="pve", mode="dry_run", status="dry_run",
            reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
            reboot_action=f"planned:{planned_decision}",
            upgraded_summary=f"{upgraded} upg, {newly_installed} new, {to_remove} rem",
            notes=notes,
        )

    backup_desc: str | None = None
    notes: list[str] = []
    warnings: list[str] = []

    if do_backup and running_vmids and has_changes:
        b_cmd = f"vzdump {' '.join(running_vmids)} --storage {backup_storage} --compress zstd --mode snapshot"
        b_rc, b_out, b_err = run_ssh(ssh_target, b_cmd, port=ssh_port, timeout=ctx.ssh_timeout, cmd_timeout=600)
        if b_rc != 0:
            return UpgradeResult(
                id=tid, name=name, type="pve", mode="applied", status="error",
                reboot_policy=policy,
                warnings=[f"Pre-upgrade vzdump failed (rc={b_rc}): {(b_err or b_out).strip()[-300:]}"],
            )
        backup_desc = f"vzdump ({', '.join(running_vmids)}) -> {backup_storage}"
        notes.append(f"Pre-upgrade backup succeeded: {backup_desc}")

    if has_changes:
        upg_cmd = (
            'DEBIAN_FRONTEND=noninteractive apt-get '
            '-o Dpkg::Options::="--force-confdef" '
            '-o Dpkg::Options::="--force-confold" '
            '-y dist-upgrade'
        )
        u_rc, u_out, u_err = run_ssh(ssh_target, upg_cmd, port=ssh_port, timeout=ctx.ssh_timeout, cmd_timeout=900)
        if u_rc != 0:
            return UpgradeResult(
                id=tid, name=name, type="pve", mode="applied", status="error",
                reboot_policy=policy, backup_taken=backup_desc,
                warnings=[f"apt-get dist-upgrade failed (rc={u_rc}): {(u_err or u_out).strip()[-400:]}"],
                notes=notes,
            )

    # Re-evaluate reboot requirement post-upgrade
    post_rc, post_out, _ = run_ssh(
        ssh_target,
        'echo "=== REBOOT ==="; [ -f /var/run/reboot-required ] && echo YES || echo NO; '
        'echo "=== NR ==="; command -v needrestart >/dev/null 2>&1 && needrestart -b 2>/dev/null || true',
        port=ssh_port, timeout=ctx.ssh_timeout,
    )
    post_sec = parse_sections(post_out) if post_rc == 0 else {}
    reboot_needed, reboot_reasons = detect_reboot_needed(
        upgraded_packages=inst_pkgs,
        reboot_required_file=(post_sec.get("REBOOT", "").strip() == "YES"),
        needrestart_output=post_sec.get("NR", ""),
    )

    decision = resolve_reboot_decision(
        policy=policy,
        reboot_needed=reboot_needed,
        changes_applied=has_changes,
        approve_reboot=approve_reboot,
    )

    final_status = "ok"
    reboot_action = decision
    if decision == "reboot":
        run_ssh(ssh_target, 'nohup sh -c "sleep 2 && reboot" >/dev/null 2>&1 &', port=ssh_port, timeout=ctx.ssh_timeout)
        back_up = wait_for_ssh(ssh_target, port=ssh_port, initial_delay=25, max_wait=210, poll_interval=5)
        if not back_up:
            return UpgradeResult(
                id=tid, name=name, type="pve", mode="applied", status="error",
                reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
                reboot_action="rebooted", backup_taken=backup_desc,
                upgraded_summary=f"{upgraded} upg, {newly_installed} new, {to_remove} rem",
                smoke_test="FAILED: host did not return over SSH within timeout",
                warnings=["Host did not come back over SSH within 210s after reboot"],
                notes=notes,
            )
        reboot_action = "rebooted"
        notes.append("Host rebooted and returned online over SSH")
    elif decision == "approval_required":
        final_status = "approval_required"
        notes.append("Reboot required under reboot_policy='ask'. Re-run with --apply --approve-reboot to reboot.")

    post_check = check(target, ctx, check_updates=False)
    smoke_summary = f"{post_check.status.upper()} ({post_check.current_version})"
    warnings.extend(post_check.warnings)

    return UpgradeResult(
        id=tid, name=name, type="pve", mode="applied", status=final_status,
        reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
        reboot_action=reboot_action, backup_taken=backup_desc,
        upgraded_summary=f"{upgraded} upg, {newly_installed} new, {to_remove} rem" if has_changes else "Reboot only",
        smoke_test=smoke_summary, notes=notes, warnings=warnings,
    )
