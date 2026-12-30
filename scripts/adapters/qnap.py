from __future__ import annotations

import re
from typing import Any

from .base import AdapterContext, CheckResult, is_placeholder, parse_sections, run_ssh


def check(
    target: dict[str, Any],
    ctx: AdapterContext,
    check_updates: bool = False,
) -> CheckResult:
    del check_updates
    tid = target["id"]
    name = target.get("name", tid)
    ssh_target = target.get("ssh_target")
    ssh_port = int(target.get("ssh_port", 22))

    if is_placeholder(ssh_target):
        return CheckResult(
            id=tid,
            name=name,
            type="qnap",
            status="unconfigured",
            notes=[
                "Set ssh_target (e.g. admin@<qnap-ip>) in inventory.toml, enable SSH in QTS Control Panel, and add your SSH public key."
            ],
        )

    remote_script = r'''
echo "=== QNAP_INFO ==="
if command -v getcfg >/dev/null 2>&1; then
  echo "MODEL=$(getcfg System Model 2>/dev/null || true)"
  echo "VERSION=$(getcfg System Version 2>/dev/null || true)"
  echo "BUILD=$(getcfg System 'Build Number' 2>/dev/null || true)"
  echo "QTS_EDITION=$(getcfg System 'Internal Model' 2>/dev/null || true)"
else
  cat /etc/version 2>/dev/null || uname -a
fi

echo "=== UPTIME ==="
uptime 2>/dev/null || true

echo "=== DISK ==="
df -h 2>/dev/null | grep -E '^(Filesystem|/dev/|zpool|tank|/share/)' | awk '!seen[$0]++' || df -h

echo "=== RAID_MDSTAT ==="
cat /proc/mdstat 2>/dev/null || true

echo "=== ZPOOL ==="
if command -v zpool >/dev/null 2>&1; then
  zpool status -x 2>/dev/null || true
fi

echo "=== QPKG_COUNT ==="
if [ -f /etc/config/qpkg.conf ]; then
  grep -c '^\[.*\]' /etc/config/qpkg.conf 2>/dev/null || echo 0
fi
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
        return CheckResult(
            id=tid,
            name=name,
            type="qnap",
            status="unreachable",
            warnings=[err[-1] if err else f"SSH to QNAP failed (rc={rc})"],
            notes=[f"Verify SSH access & key on QNAP for {ssh_target}"],
        )

    sec = parse_sections(stdout)
    info_text = sec.get("QNAP_INFO", "")
    kv = {}
    for line in info_text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()

    model = kv.get("MODEL", "")
    version = kv.get("VERSION", "")
    build = kv.get("BUILD", "")
    ver_parts = []
    if model:
        ver_parts.append(model)
    if version:
        ver_parts.append(f"QTS {version}" + (f" ({build})" if build else ""))
    current_version = " / ".join(ver_parts) if ver_parts else (info_text.splitlines()[0] if info_text else "QNAP")

    warnings: list[str] = []
    notes: list[str] = []

    # Volume usage (focus on data shares / ZFS / CACHEDEV)
    disk_parts: list[str] = []
    for line in sec.get("DISK", "").splitlines():
        cols = line.split()
        if len(cols) >= 6 and cols[0] != "Filesystem":
            mount = cols[5]
            if any(
                mount.startswith(p)
                for p in ("/share/CACHEDEV", "/share/MD", "/share/ZFS", "/share/CE_CACHEDEV")
            ):
                pct_str = cols[4]
                avail = cols[3]
                disk_parts.append(f"{mount.split('/')[-1]} {pct_str} ({avail} free)")
                try:
                    if int(pct_str.rstrip("%")) >= 85:
                        warnings.append(f"High NAS volume usage on {mount}: {pct_str} ({avail} free)")
                except ValueError:
                    pass
    disk_health = ", ".join(disk_parts) if disk_parts else "Volumes checked (see details)"

    # Check mdstat for degraded arrays or active rebuilds
    mdstat = sec.get("RAID_MDSTAT", "")
    if re.search(r"\[[U_]*_[U_]*\]", mdstat):
        warnings.append("HARD STOP: Degraded MD RAID array detected in /proc/mdstat!")
    if re.search(r"(recovery|resync|reshape)\s*=", mdstat):
        warnings.append("RAID array is currently rebuilding/resyncing — defer firmware updates")

    # Check QuTS hero ZFS pools
    zpool_text = sec.get("ZPOOL", "").strip()
    if zpool_text:
        if "all pools are healthy" in zpool_text.lower():
            notes.append("ZFS pools: healthy")
        else:
            warnings.append(f"ZFS pool alert: {zpool_text.splitlines()[0]}")

    qpkg_count = sec.get("QPKG_COUNT", "").strip()
    if qpkg_count.isdigit():
        notes.append(f"Installed QPKGs: {qpkg_count}")

    status = "warning" if warnings else "ok"
    return CheckResult(
        id=tid,
        name=name,
        type="qnap",
        status=status,
        current_version=current_version,
        available_updates=None,
        update_summary="Manual / QTS App Center check (health verified)",
        disk_health=disk_health,
        notes=notes,
        warnings=warnings,
    )
