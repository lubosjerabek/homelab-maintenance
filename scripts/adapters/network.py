from __future__ import annotations

import re
import socket
import ssl
import urllib.error
import urllib.request
from typing import Any

from .base import AdapterContext, CheckResult, http_get_json, is_placeholder, parse_sections, run_ssh


def _check_openwrt(target: dict[str, Any], ctx: AdapterContext, check_updates: bool) -> CheckResult:
    tid, name = target["id"], target.get("name", target["id"])
    ssh_target = target.get("ssh_target")
    ssh_port = int(target.get("ssh_port", 22))
    if is_placeholder(ssh_target):
        return CheckResult(
            id=tid,
            name=name,
            type="network",
            status="unconfigured",
            notes=["Set ssh_target for OpenWrt in inventory.toml."],
        )

    script = r'''
echo "=== RELEASE ==="
cat /etc/openwrt_release 2>/dev/null || true
echo "=== DISK ==="
df -h /overlay 2>/dev/null || df -h /
'''
    if check_updates:
        script += r'''
echo "=== OPKG ==="
opkg update >/dev/null 2>&1 || true
opkg list-upgradable 2>/dev/null || true
'''
    rc, stdout, stderr = run_ssh(ssh_target, script, port=ssh_port, timeout=ctx.ssh_timeout, shell="sh")
    if rc != 0:
        err = (stderr or stdout).strip().splitlines()
        return CheckResult(
            id=tid, name=name, type="network", status="unreachable",
            warnings=[err[-1] if err else f"SSH failed (rc={rc})"],
        )

    sec = parse_sections(stdout)
    rel = re.search(r"DISTRIB_DESCRIPTION='([^']+)'", sec.get("RELEASE", ""))
    ver = rel.group(1) if rel else "OpenWrt"
    disk = "-"
    for line in sec.get("DISK", "").splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 6:
            disk = f"{cols[5]} {cols[4]} ({cols[3]} free)"

    avail = None
    summary = "Not checked"
    status = "ok"
    if check_updates:
        upgs = [ln for ln in sec.get("OPKG", "").splitlines() if " - " in ln]
        avail = len(upgs)
        summary = "Up to date" if avail == 0 else f"{avail} opkg pkg(s)"
        if avail > 0:
            status = "updates_available"

    return CheckResult(
        id=tid, name=name, type="network", status=status,
        current_version=ver, available_updates=avail, update_summary=summary, disk_health=disk,
    )


def _check_mikrotik(target: dict[str, Any], ctx: AdapterContext, check_updates: bool) -> CheckResult:
    tid, name = target["id"], target.get("name", target["id"])
    ssh_target = target.get("ssh_target")
    ssh_port = int(target.get("ssh_port", 22))
    if is_placeholder(ssh_target):
        return CheckResult(
            id=tid, name=name, type="network", status="unconfigured",
            notes=["Set ssh_target for MikroTik RouterOS in inventory.toml."],
        )

    cmd = "/system resource print"
    if check_updates:
        cmd += "; /system package update check-for-updates"

    rc, stdout, stderr = run_ssh(ssh_target, cmd + "\n", port=ssh_port, timeout=ctx.ssh_timeout, shell="sh")
    # Note: RouterOS does not use 'sh -s'; fallback handled via notes if unsupported
    if rc != 0:
        return CheckResult(
            id=tid, name=name, type="network", status="unreachable",
            warnings=[(stderr or stdout).strip() or f"SSH failed (rc={rc})"],
            notes=["MikroTik RouterOS commands require direct SSH command execution."],
        )

    ver_m = re.search(r"version:\s*([^\n]+)", stdout)
    board_m = re.search(r"board-name:\s*([^\n]+)", stdout)
    ver = " / ".join(p.strip() for p in [board_m.group(1) if board_m else "", ver_m.group(1) if ver_m else ""] if p)
    return CheckResult(
        id=tid, name=name, type="network", status="ok",
        current_version=ver or "RouterOS", update_summary="Checked",
    )


def _check_unifi(target: dict[str, Any], ctx: AdapterContext) -> CheckResult:
    tid, name = target["id"], target.get("name", target["id"])
    url = (target.get("url") or "").rstrip("/")
    token_env = target.get("token_env", "UNIFI_API_KEY")
    token = ctx.env.get(token_env, "").strip()
    if is_placeholder(url) or not token:
        return CheckResult(
            id=tid, name=name, type="network", status="unconfigured",
            notes=[f"Set url in inventory.toml and {token_env} in .env for UniFi API."],
        )
    code, data, err = http_get_json(
        f"{url}/proxy/network/integration/v1/sites",
        headers={"X-API-KEY": token, "Accept": "application/json"},
        timeout=ctx.http_timeout,
        insecure_tls=bool(target.get("insecure_tls", True)),
    )
    if code != 200:
        return CheckResult(
            id=tid, name=name, type="network", status="unreachable" if code is None else "error",
            warnings=[f"UniFi API check failed: {err or code}"],
        )
    count = len(data.get("data", [])) if isinstance(data, dict) else 0
    return CheckResult(
        id=tid, name=name, type="network", status="ok",
        current_version=f"UniFi ({count} site(s))", update_summary="API reachable",
    )


def _check_tcp_http(target: dict[str, Any], ctx: AdapterContext) -> CheckResult:
    tid, name = target["id"], target.get("name", target["id"])
    host = target.get("host")
    url = target.get("url")
    port = int(target.get("port", 80))

    if is_placeholder(host) and is_placeholder(url):
        return CheckResult(
            id=tid, name=name, type="network", status="unconfigured",
            notes=["Set driver (openwrt_ssh | mikrotik_ssh | unifi_api | tcp_http) and host/url in inventory.toml."],
        )

    if url and not is_placeholder(url):
        req = urllib.request.Request(url, method="HEAD")
        context = ssl._create_unverified_context() if url.lower().startswith("https://") else None
        try:
            with urllib.request.urlopen(req, timeout=ctx.http_timeout, context=context) as resp:
                return CheckResult(
                    id=tid, name=name, type="network", status="ok",
                    current_version=f"HTTP {resp.status}", update_summary="Reachable (generic probe)",
                )
        except urllib.error.HTTPError as exc:
            # 401/403/405 still confirms web UI is alive
            return CheckResult(
                id=tid, name=name, type="network", status="ok",
                current_version=f"HTTP {exc.code}", update_summary="Reachable (generic probe)",
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return CheckResult(
                id=tid, name=name, type="network", status="unreachable",
                warnings=[f"HTTP probe failed: {exc}"],
            )

    try:
        with socket.create_connection((host, port), timeout=ctx.http_timeout):
            return CheckResult(
                id=tid, name=name, type="network", status="ok",
                current_version=f"TCP {host}:{port}", update_summary="Reachable (generic probe)",
            )
    except OSError as exc:
        return CheckResult(
            id=tid, name=name, type="network", status="unreachable",
            warnings=[f"TCP {host}:{port} unreachable: {exc}"],
        )


def check(
    target: dict[str, Any],
    ctx: AdapterContext,
    check_updates: bool = False,
) -> CheckResult:
    driver = str(target.get("driver", "tcp_http")).lower()
    if driver == "openwrt_ssh":
        return _check_openwrt(target, ctx, check_updates)
    if driver == "mikrotik_ssh":
        return _check_mikrotik(target, ctx, check_updates)
    if driver == "unifi_api":
        return _check_unifi(target, ctx)
    return _check_tcp_http(target, ctx)
