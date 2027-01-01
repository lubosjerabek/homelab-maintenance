from __future__ import annotations

import re
from typing import Any

from datetime import datetime
import time

from .base import (
    AdapterContext,
    CheckResult,
    UpgradeResult,
    check_dns,
    detect_reboot_needed,
    get_reboot_policy,
    http_get_json,
    is_placeholder,
    parse_apt_inst_packages,
    parse_sections,
    resolve_reboot_decision,
    run_ssh,
)


def _normalize_ver(v: str) -> str:
    return v.strip().lstrip("vV")


def check(
    target: dict[str, Any],
    ctx: AdapterContext,
    check_updates: bool = False,
) -> CheckResult:
    tid = target["id"]
    name = target.get("name", tid)
    vmid = target.get("vmid")
    dns_ip = target.get("dns_ip")
    ssh_target = target.get("ssh_target")
    ssh_port = int(target.get("ssh_port", 22))

    use_pct = False
    if vmid and target.get("hosted_on"):
        parent_ssh, parent_port = ctx.resolve_parent_ssh(target)
        if not is_placeholder(parent_ssh):
            ssh_target = parent_ssh
            ssh_port = parent_port
            use_pct = True

    if is_placeholder(ssh_target):
        return CheckResult(
            id=tid,
            name=name,
            type="adguard",
            status="unconfigured",
            notes=["Set hosted_on + vmid (for PVE LXC) or ssh_target in inventory.toml."],
        )

    inner_cmd = r'''
echo "=== AGH_VERSION ==="
AGH_BIN=""
for p in /opt/AdGuardHome/AdGuardHome /usr/local/bin/AdGuardHome /usr/bin/AdGuardHome; do
  if [ -x "$p" ]; then
    AGH_BIN="$p"
    break
  fi
done
if [ -z "$AGH_BIN" ] && command -v AdGuardHome >/dev/null 2>&1; then
  AGH_BIN="$(command -v AdGuardHome)"
fi
if [ -n "$AGH_BIN" ]; then
  echo "BIN=$AGH_BIN"
  "$AGH_BIN" --version 2>&1 || true
else
  echo "BIN=not_found"
fi

echo "=== AGH_SERVICE ==="
if command -v systemctl >/dev/null 2>&1; then
  systemctl is-active AdGuardHome 2>/dev/null || systemctl is-active adguardhome 2>/dev/null || true
elif command -v rc-service >/dev/null 2>&1; then
  rc-service AdGuardHome status 2>/dev/null || true
fi
pgrep -a AdGuardHome >/dev/null 2>&1 && echo "PROC=running" || echo "PROC=stopped"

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
fi
'''

    if use_pct:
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
    else:
        remote_script = inner_cmd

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
            type="adguard",
            status="unreachable",
            warnings=[err[-1] if err else f"SSH failed (rc={rc})"],
        )

    sec = parse_sections(stdout)
    if use_pct and "running" not in sec.get("LXC_STATUS", ""):
        return CheckResult(
            id=tid,
            name=name,
            type="adguard",
            status="stopped",
            warnings=[f"AdGuard LXC {vmid} is NOT running (LAN DNS may be impacted!)"],
        )

    warnings: list[str] = []
    notes: list[str] = []

    agh_text = sec.get("AGH_VERSION", "")
    ver_match = re.search(r"v?(\d+\.\d+\.\d+(?:[-+][\w.]+)?)", agh_text)
    installed_agh = ver_match.group(1) if ver_match else None

    svc_text = sec.get("AGH_SERVICE", "")
    if "PROC=stopped" in svc_text and "active" not in svc_text:
        warnings.append("AdGuardHome process does not appear to be running")

    os_text = sec.get("OS", "")
    pretty = re.search(r'^PRETTY_NAME="([^"]+)"', os_text, re.MULTILINE)
    os_short = pretty.group(1) if pretty else ""

    version_parts = []
    version_parts.append(f"AGH v{installed_agh}" if installed_agh else "AGH ?")
    if os_short:
        version_parts.append(os_short)
    current_version = " / ".join(version_parts)

    disk_health = "-"
    for line in sec.get("DISK", "").splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 6:
            disk_health = f"/ {cols[4]} ({cols[3]} free)"
            try:
                if int(cols[4].rstrip("%")) >= 85:
                    warnings.append(f"High disk usage: {disk_health}")
            except ValueError:
                pass

    # Live DNS smoke test
    if dns_ip and not is_placeholder(dns_ip):
        dns_ok, dns_msg = check_dns(dns_ip)
        if dns_ok:
            notes.append(dns_msg)
        else:
            warnings.append(dns_msg)

    # Check upstream AdGuard Home release + OS updates
    update_parts: list[str] = []
    pending_updates: list[dict[str, Any]] = []
    total_updates: int | None = None
    status = "ok"

    if check_updates:
        total_updates = 0
        # 1. Upstream GitHub release
        http_code, gh_data, gh_err = http_get_json(
            "https://api.github.com/repos/AdguardTeam/AdGuardHome/releases/latest",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "homelab-maintenance"},
            timeout=ctx.http_timeout,
        )
        if http_code == 200 and isinstance(gh_data, dict) and gh_data.get("tag_name"):
            tag_name = str(gh_data["tag_name"])
            latest_agh = _normalize_ver(tag_name)
            release_url = gh_data.get("html_url") or f"https://github.com/AdguardTeam/AdGuardHome/releases/tag/{tag_name}"
            if installed_agh and _normalize_ver(installed_agh) != latest_agh:
                total_updates += 1
                update_parts.append(f"AGH v{installed_agh} -> v{latest_agh}")
                notes.append(
                    f"Pending update: AdGuard Home (v{installed_agh} -> v{latest_agh}) — release notes: {release_url}"
                )
                pending_updates.append(
                    {
                        "name": "AdGuard Home",
                        "installed": f"v{installed_agh}",
                        "latest": f"v{latest_agh}",
                        "release_url": release_url,
                    }
                )
            elif installed_agh:
                notes.append(f"AdGuard Home is on latest upstream v{latest_agh}")
        elif gh_err:
            notes.append(f"Skipped upstream AGH release check ({gh_err})")

        # 2. Container/host OS packages
        pkg_text = sec.get("PKG", "")
        if "PKG_MGR=apt" in pkg_text:
            m = re.search(
                r"(\d+)\s+upgraded,\s+(\d+)\s+newly installed,\s+(\d+)\s+to remove",
                pkg_text,
            )
            if m:
                os_upg = int(m.group(1)) + int(m.group(2))
                total_updates += os_upg
                if os_upg > 0:
                    update_parts.append(f"{os_upg} OS pkg(s)")
        elif "PKG_MGR=apk" in pkg_text:
            lines = [
                ln for ln in pkg_text.splitlines()
                if "<" in ln and not ln.startswith("Installed:")
            ]
            total_updates += len(lines)
            if lines:
                update_parts.append(f"{len(lines)} apk pkg(s)")

        update_summary = ", ".join(update_parts) if update_parts else "Up to date"
        if total_updates > 0:
            status = "updates_available"
    else:
        update_summary = "Not checked (pass --check-updates)"

    if warnings and status == "ok":
        status = "warning"

    return CheckResult(
        id=tid,
        name=name,
        type="adguard",
        status=status,
        current_version=current_version,
        available_updates=total_updates,
        update_summary=update_summary,
        disk_health=disk_health,
        notes=notes,
        warnings=warnings,
        details={"pending_updates": pending_updates} if pending_updates else {},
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
    """Deterministically upgrade OS packages for AdGuard Home host/LXC with backup, reboot_policy, and DNS smoke test."""
    del entities
    tid = target["id"]
    name = target.get("name", tid)
    policy = get_reboot_policy(target)
    vmid = target.get("vmid")
    dns_ip = target.get("dns_ip")
    backup_storage = ctx.resolve_backup_storage(target)
    do_backup = bool(target.get("backup_before_upgrade", True)) and not skip_backup

    parent_ssh, parent_port = ctx.resolve_parent_ssh(target)
    use_pct = bool(vmid and target.get("hosted_on") and not is_placeholder(parent_ssh))
    ssh_target = parent_ssh if use_pct else target.get("ssh_target")
    ssh_port = parent_port if use_pct else int(target.get("ssh_port", 22))

    if is_placeholder(ssh_target):
        return UpgradeResult(
            id=tid, name=name, type="adguard", mode="dry_run" if not apply else "applied",
            status="unconfigured", reboot_policy=policy,
            notes=["Configure hosted_on + vmid or ssh_target in inventory.toml."],
        )

    def _run_in_guest(inner: str, cmd_timeout: int = 120) -> tuple[int, str, str]:
        if use_pct:
            script = f"pct exec {int(vmid)} -- sh -s <<'INNER_EOF'\n{inner}\nINNER_EOF\n"
        else:
            script = inner
        return run_ssh(ssh_target, script, port=ssh_port, timeout=ctx.ssh_timeout, cmd_timeout=cmd_timeout)

    sim_inner = r'''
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
'''
    rc, stdout, stderr = _run_in_guest(sim_inner, cmd_timeout=90)
    if rc != 0:
        return UpgradeResult(
            id=tid, name=name, type="adguard", mode="dry_run" if not apply else "applied",
            status="error", reboot_policy=policy,
            warnings=[(stderr or stdout).strip() or f"SSH inspection failed (rc={rc})"],
        )

    sec = parse_sections(stdout)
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
            id=tid, name=name, type="adguard", mode="dry_run" if not apply else "applied",
            status="up_to_date", reboot_policy=policy,
            upgraded_summary="OS packages up to date (0 pending)",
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
        if do_backup:
            b_hint = f"AdGuardHome.yaml backup + PVE vzdump {vmid} -> {backup_storage}" if use_pct else "AdGuardHome.yaml backup"
            notes.append(f"Would back up: {b_hint}")
        if reboot_reasons:
            notes.append("Reboot triggers: " + "; ".join(reboot_reasons))
        notes.append(f"Under reboot_policy='{policy}': {planned_decision}")
        return UpgradeResult(
            id=tid, name=name, type="adguard", mode="dry_run", status="dry_run",
            reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
            reboot_action=f"planned:{planned_decision}",
            upgraded_summary=f"{upg_count} OS package(s) ({pkg_mgr})",
            notes=notes,
        )

    notes: list[str] = []
    warnings: list[str] = []
    backup_parts: list[str] = []

    if do_backup and has_changes:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        _run_in_guest(
            f'for f in /opt/AdGuardHome/AdGuardHome.yaml /etc/AdGuardHome.yaml; do '
            f'[ -f "$f" ] && cp -p "$f" "${{f}}.bak-{stamp}" && echo "BACKED_UP=$f"; done',
            cmd_timeout=30,
        )
        backup_parts.append(f"AdGuardHome.yaml.bak-{stamp}")
        if use_pct:
            b_rc, b_out, b_err = run_ssh(
                ssh_target,
                f"vzdump {int(vmid)} --storage {backup_storage} --compress zstd --mode snapshot",
                port=ssh_port, timeout=ctx.ssh_timeout, cmd_timeout=600,
            )
            if b_rc != 0:
                return UpgradeResult(
                    id=tid, name=name, type="adguard", mode="applied", status="error",
                    reboot_policy=policy,
                    warnings=[f"vzdump {vmid} failed (rc={b_rc}): {(b_err or b_out).strip()[-300:]}"],
                )
            backup_parts.append(f"vzdump {vmid} -> {backup_storage}")
        notes.append("Backups created: " + ", ".join(backup_parts))

    if has_changes:
        if pkg_mgr == "apt":
            upg_inner = (
                'DEBIAN_FRONTEND=noninteractive apt-get '
                '-o Dpkg::Options::="--force-confdef" '
                '-o Dpkg::Options::="--force-confold" '
                '-y dist-upgrade && '
                'DEBIAN_FRONTEND=noninteractive apt-get -y autoremove --purge && '
                'apt-get clean'
            )
        elif pkg_mgr == "apk":
            upg_inner = "apk upgrade"
        else:
            return UpgradeResult(
                id=tid, name=name, type="adguard", mode="applied", status="error",
                reboot_policy=policy, warnings=["Unsupported OS package manager in AdGuard container."],
            )
        u_rc, u_out, u_err = _run_in_guest(upg_inner, cmd_timeout=600)
        if u_rc != 0:
            return UpgradeResult(
                id=tid, name=name, type="adguard", mode="applied", status="error",
                reboot_policy=policy, backup_taken=", ".join(backup_parts) or None,
                warnings=[f"OS upgrade failed (rc={u_rc}): {(u_err or u_out).strip()[-400:]}"],
                notes=notes,
            )

    post_rc, post_out, _ = _run_in_guest(
        'echo "=== REBOOT ==="; [ -f /var/run/reboot-required ] && echo YES || echo NO; '
        'echo "=== NR ==="; command -v needrestart >/dev/null 2>&1 && needrestart -b 2>/dev/null || true',
        cmd_timeout=30,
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
        if use_pct:
            r_rc, r_out, r_err = run_ssh(ssh_target, f"pct reboot {int(vmid)}", port=ssh_port, timeout=ctx.ssh_timeout, cmd_timeout=60)
            if r_rc != 0:
                warnings.append(f"pct reboot {vmid} returned rc={r_rc}: {(r_err or r_out).strip()}")
            time.sleep(6)
        else:
            run_ssh(ssh_target, 'nohup sh -c "sleep 2 && reboot" >/dev/null 2>&1 &', port=ssh_port, timeout=ctx.ssh_timeout)
            time.sleep(20)
        reboot_action = "rebooted"
        notes.append(f"Rebooted {'CT ' + str(vmid) if use_pct else ssh_target}")
    elif decision == "approval_required":
        final_status = "approval_required"
        notes.append("Reboot required under reboot_policy='ask'. Re-run with --apply --approve-reboot to reboot.")

    # Mandatory DNS smoke test
    smoke_parts: list[str] = []
    if dns_ip and not is_placeholder(dns_ip):
        dns_ok, dns_msg = check_dns(dns_ip)
        smoke_parts.append(dns_msg)
        if not dns_ok:
            warnings.append(dns_msg)
            final_status = "error"
    post_check = check(target, ctx, check_updates=False)
    smoke_parts.append(f"status={post_check.status}")
    warnings.extend(w for w in post_check.warnings if w not in warnings)

    return UpgradeResult(
        id=tid, name=name, type="adguard", mode="applied", status=final_status,
        reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
        reboot_action=reboot_action, backup_taken=", ".join(backup_parts) or None,
        upgraded_summary=f"{upg_count} OS package(s) ({pkg_mgr})" if has_changes else "Reboot only",
        smoke_test="; ".join(smoke_parts), notes=notes, warnings=warnings,
    )
