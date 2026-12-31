from __future__ import annotations

import re
from typing import Any

from .base import (
    AdapterContext,
    CheckResult,
    UpgradeResult,
    get_reboot_policy,
    is_placeholder,
    parse_sections,
    run_ssh,
)

# QNAP QTS reserves 32 or 64 slots on internal system RAID1 mirrors (md9, md13),
# so entries like "[64/2] [UU____...]" are completely normal on 2-bay/4-bay NAS units.
QNAP_RESERVED_SLOT_ARRAYS = {"md9", "md13"}


def _parse_mdstat(mdstat: str) -> tuple[list[str], list[str]]:
    """Return (healthy_arrays, warnings) parsed from Linux /proc/mdstat."""
    healthy: list[str] = []
    warnings: list[str] = []
    current_md: str | None = None
    blocks: dict[str, list[str]] = {}

    for raw_line in mdstat.splitlines():
        m = re.match(r"^(md\d+)\s*:\s*(.*)$", raw_line)
        if m:
            current_md = m.group(1)
            blocks[current_md] = [m.group(2)]
        elif current_md is not None:
            if raw_line.strip():
                blocks[current_md].append(raw_line.strip())
            else:
                current_md = None

    for md_name, lines in blocks.items():
        combined = "\n".join(lines)
        if "(F)" in combined:
            warnings.append(f"HARD STOP: Failed disk (F) detected in RAID array {md_name}!")
            continue
        if re.search(r"(recovery|resync|reshape)\s*=", combined):
            warnings.append(f"RAID array {md_name} is currently rebuilding/resyncing — defer firmware updates")

        slot_match = re.search(r"\[(\d+)/(\d+)\]\s+\[([U_]+)\]", combined)
        if not slot_match:
            healthy.append(md_name)
            continue

        total_slots = int(slot_match.group(1))
        active_slots = int(slot_match.group(2))
        state_bits = slot_match.group(3)

        if md_name in QNAP_RESERVED_SLOT_ARRAYS and total_slots >= 32:
            if active_slots == 0:
                warnings.append(f"HARD STOP: QNAP system array {md_name} has 0 active disks!")
            else:
                healthy.append(md_name)
            continue

        if active_slots < total_slots or "_" in state_bits:
            warnings.append(
                f"HARD STOP: Degraded RAID array {md_name} ([{total_slots}/{active_slots}] [{state_bits}])!"
            )
        else:
            healthy.append(md_name)

    return healthy, warnings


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
df -Ph 2>/dev/null || df -h 2>/dev/null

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
    current_version = (
        " / ".join(ver_parts)
        if ver_parts
        else (info_text.splitlines()[0] if info_text else "QNAP")
    )

    warnings: list[str] = []
    notes: list[str] = []

    # Volume usage (POSIX df -Ph avoids line wrapping on /dev/mapper/cachedev*)
    disk_parts: list[str] = []
    seen_labels: set[str] = set()
    for line in sec.get("DISK", "").splitlines():
        cols = line.split()
        if len(cols) >= 6 and cols[0] not in ("Filesystem", "tmpfs", "none", "devtmpfs", "cgroup_root"):
            mount = cols[5]
            if any(
                mount.startswith(p)
                for p in (
                    "/share/CACHEDEV",
                    "/share/MD",
                    "/share/ZFS",
                    "/share/CE_CACHEDEV",
                    "/share/external/",
                )
            ):
                if "/." in mount or "/Container/" in mount:
                    continue
                pct_str = cols[4]
                avail = cols[3]
                label = mount.split("/")[-1].replace("_DATA", "")
                if label in seen_labels:
                    continue
                seen_labels.add(label)
                disk_parts.append(f"{label} {pct_str} ({avail} free)")
                try:
                    if int(pct_str.rstrip("%")) >= 85:
                        warnings.append(f"High NAS volume usage on {mount}: {pct_str} ({avail} free)")
                except ValueError:
                    pass
    disk_health = ", ".join(disk_parts) if disk_parts else "-"

    # Check mdstat (properly handling QNAP's 32/64-slot internal md9/md13 arrays)
    mdstat = sec.get("RAID_MDSTAT", "")
    if mdstat:
        healthy_mds, md_warnings = _parse_mdstat(mdstat)
        warnings.extend(md_warnings)
        if healthy_mds and not md_warnings:
            notes.append(f"RAID healthy ({len(healthy_mds)} MD array(s): {', '.join(healthy_mds)})")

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
        update_summary="Health verified (check QTS UI for FW/QPKG updates)",
        disk_health=disk_health,
        notes=notes,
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
    """Run QNAP storage/RAID pre-flight verification; firmware updates remain manual via QTS UI."""
    del skip_backup, approve_reboot, entities
    tid = target["id"]
    name = target.get("name", tid)
    policy = get_reboot_policy(target)
    cur = check(target, ctx, check_updates=False)

    if cur.status in ("unconfigured", "unreachable", "error"):
        return UpgradeResult(
            id=tid, name=name, type="qnap", mode="dry_run" if not apply else "applied",
            status=cur.status if cur.status == "unconfigured" else "error",
            reboot_policy=policy, warnings=cur.warnings, notes=cur.notes,
        )

    if cur.warnings:
        return UpgradeResult(
            id=tid, name=name, type="qnap", mode="dry_run" if not apply else "applied",
            status="blocked", reboot_policy=policy,
            upgraded_summary="Blocked by storage/RAID warning",
            warnings=cur.warnings, notes=cur.notes,
        )

    return UpgradeResult(
        id=tid, name=name, type="qnap", mode="dry_run" if not apply else "applied",
        status="manual_required", reboot_policy=policy,
        upgraded_summary="Pre-flight RAID/volume health OK — apply QTS firmware/QPKGs via QTS UI",
        smoke_test=f"OK ({cur.current_version})",
        notes=cur.notes + [f"Configured reboot_policy='{policy}' (QTS firmware upgrades always reboot the NAS)."],
    )
