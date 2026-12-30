from __future__ import annotations

import re
from typing import Any

from .base import (
    AdapterContext,
    CheckResult,
    check_dns,
    http_get_json,
    is_placeholder,
    parse_sections,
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
            latest_agh = _normalize_ver(str(gh_data["tag_name"]))
            if installed_agh and _normalize_ver(installed_agh) != latest_agh:
                total_updates += 1
                update_parts.append(f"AGH v{installed_agh} -> v{latest_agh}")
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
    )
