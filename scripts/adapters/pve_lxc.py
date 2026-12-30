from __future__ import annotations

import re
from typing import Any

from .base import AdapterContext, CheckResult, is_placeholder, parse_sections, run_ssh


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
