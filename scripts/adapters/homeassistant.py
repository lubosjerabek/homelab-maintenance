from __future__ import annotations

from typing import Any

from .base import AdapterContext, CheckResult, http_get_json, is_placeholder, run_ssh


def _check_pve_vm(target: dict[str, Any], ctx: AdapterContext) -> str | None:
    vmid = target.get("vmid")
    parent_ssh, parent_port = ctx.resolve_parent_ssh(target)
    if not vmid or is_placeholder(parent_ssh):
        return None
    rc, stdout, _ = run_ssh(
        parent_ssh,
        f"qm status {int(vmid)} 2>/dev/null || true",
        port=parent_port,
        timeout=ctx.ssh_timeout,
        shell="sh",
    )
    if rc == 0 and stdout.strip():
        return stdout.strip()
    return None


def check(
    target: dict[str, Any],
    ctx: AdapterContext,
    check_updates: bool = False,
) -> CheckResult:
    del check_updates  # HA exposes pending updates natively via update.* entities
    tid = target["id"]
    name = target.get("name", tid)
    url = (target.get("url") or "").rstrip("/")
    token_env = target.get("token_env", "HA_TOKEN")
    token = ctx.env.get(token_env, "").strip()
    insecure_tls = bool(target.get("insecure_tls", False))

    vm_status = _check_pve_vm(target, ctx)
    notes: list[str] = []
    warnings: list[str] = []

    if vm_status:
        notes.append(f"PVE VM {target.get('vmid')}: {vm_status}")
        if "stopped" in vm_status.lower():
            return CheckResult(
                id=tid,
                name=name,
                type="homeassistant",
                status="stopped",
                current_version=f"VM {target.get('vmid')} (stopped)",
                update_summary="Skipped (VM stopped)",
                notes=notes,
            )

    if is_placeholder(url) or not token:
        missing = []
        if is_placeholder(url):
            missing.append("set url in inventory.toml")
        if not token:
            missing.append(f"set {token_env} in .env (HA Long-Lived Access Token)")
        notes.append("Setup needed: " + " and ".join(missing))
        return CheckResult(
            id=tid,
            name=name,
            type="homeassistant",
            status="unconfigured",
            current_version="VM running (API unconfigured)" if vm_status else "-",
            update_summary="Unconfigured",
            notes=notes,
        )

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    code, cfg, err = http_get_json(
        f"{url}/api/config",
        headers=headers,
        timeout=ctx.http_timeout,
        insecure_tls=insecure_tls,
    )
    if code != 200 or not isinstance(cfg, dict):
        return CheckResult(
            id=tid,
            name=name,
            type="homeassistant",
            status="unreachable" if code is None else "error",
            warnings=[f"HA API /api/config failed: {err or code}"],
            notes=notes,
        )

    core_ver = str(cfg.get("version", "?"))
    ha_state = str(cfg.get("state", ""))
    if ha_state and ha_state.upper() != "RUNNING":
        warnings.append(f"Home Assistant state is {ha_state}")

    st_code, states, st_err = http_get_json(
        f"{url}/api/states",
        headers=headers,
        timeout=ctx.http_timeout,
        insecure_tls=insecure_tls,
    )
    if st_code != 200 or not isinstance(states, list):
        return CheckResult(
            id=tid,
            name=name,
            type="homeassistant",
            status="warning",
            current_version=f"Core {core_ver}",
            update_summary="Could not read update.* entities",
            warnings=[f"HA API /api/states failed: {st_err or st_code}"],
            notes=notes,
        )

    os_ver: str | None = None
    sup_ver: str | None = None
    pending: list[str] = []
    pending_entities: list[dict[str, Any]] = []
    reboot_req = False

    for ent in states:
        eid = str(ent.get("entity_id", ""))
        if not eid.startswith("update."):
            continue
        attrs = ent.get("attributes") or {}
        installed = attrs.get("installed_version")
        latest = attrs.get("latest_version")
        friendly = attrs.get("friendly_name") or eid

        if eid == "update.home_assistant_operating_system_update" and installed:
            os_ver = str(installed)
        elif eid == "update.home_assistant_supervisor_update" and installed:
            sup_ver = str(installed)

        if ent.get("state") == "on" and not attrs.get("skipped_version") == latest:
            pending.append(f"{friendly} ({installed} -> {latest})")
            pending_entities.append(
                {
                    "entity_id": eid,
                    "name": friendly,
                    "installed": installed,
                    "latest": latest,
                    "release_url": attrs.get("release_url"),
                }
            )
            if eid == "update.home_assistant_operating_system_update":
                reboot_req = True

    ver_parts = [f"Core {core_ver}"]
    if os_ver:
        ver_parts.append(f"OS {os_ver}")
    if sup_ver:
        ver_parts.append(f"Sup {sup_ver}")
    current_version = " / ".join(ver_parts)

    if pending:
        status = "updates_available"
        update_summary = f"{len(pending)} update(s): " + "; ".join(pending[:3])
        if len(pending) > 3:
            update_summary += f" (+{len(pending) - 3} more)"
        for item in pending:
            notes.append(f"Pending update: {item}")
    else:
        status = "warning" if warnings else "ok"
        update_summary = "Up to date"

    return CheckResult(
        id=tid,
        name=name,
        type="homeassistant",
        status=status,
        current_version=current_version,
        available_updates=len(pending),
        update_summary=update_summary,
        reboot_required=reboot_req,
        notes=notes,
        warnings=warnings,
        details={"pending_updates": pending_entities},
    )
