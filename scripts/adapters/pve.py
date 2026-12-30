from __future__ import annotations

import re
from typing import Any

from .base import AdapterContext, CheckResult, is_placeholder, parse_sections, run_ssh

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

            if re.search(r"^Inst\s+proxmox-kernel-", apt_sim, re.MULTILINE):
                notes.append("Includes kernel update (reboot will be needed)")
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
    )
