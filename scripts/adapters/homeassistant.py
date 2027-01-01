from __future__ import annotations

from typing import Any

import time

from .base import (
    AdapterContext,
    CheckResult,
    UpgradeResult,
    get_reboot_policy,
    http_get_json,
    http_post_json,
    is_placeholder,
    resolve_reboot_decision,
    run_ssh,
)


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
        for entry in pending_entities:
            note = f"Pending update: {entry['name']} ({entry['installed']} -> {entry['latest']})"
            release_url = entry.get("release_url")
            if release_url:
                note += f" — release notes: {release_url}"
            notes.append(note)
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


def upgrade(
    target: dict[str, Any],
    ctx: AdapterContext,
    *,
    apply: bool = False,
    skip_backup: bool = False,
    approve_reboot: bool = False,
    entities: list[str] | None = None,
) -> UpgradeResult:
    tid = target["id"]
    name = target.get("name", tid)
    policy = get_reboot_policy(target)
    url = (target.get("url") or "").rstrip("/")
    token_env = target.get("token_env", "HA_TOKEN")
    token = ctx.env.get(token_env, "").strip()
    insecure_tls = bool(target.get("insecure_tls", False))
    do_backup = bool(target.get("backup_before_upgrade", True)) and not skip_backup

    if is_placeholder(url) or not token:
        return UpgradeResult(
            id=tid, name=name, type="homeassistant", mode="dry_run" if not apply else "applied",
            status="unconfigured", reboot_policy=policy,
            notes=[f"Set url in inventory.toml and {token_env} in .env."],
        )

    cur = check(target, ctx, check_updates=True)
    if cur.status in ("unreachable", "error", "stopped"):
        return UpgradeResult(
            id=tid, name=name, type="homeassistant", mode="dry_run" if not apply else "applied",
            status=cur.status if cur.status == "stopped" else "error",
            reboot_policy=policy, warnings=cur.warnings, notes=cur.notes,
        )

    pending: list[dict[str, Any]] = list(cur.details.get("pending_updates") or [])
    if entities:
        allowed = set(entities)
        pending = [p for p in pending if p.get("entity_id") in allowed]

    if not pending:
        return UpgradeResult(
            id=tid, name=name, type="homeassistant", mode="dry_run" if not apply else "applied",
            status="up_to_date", reboot_policy=policy,
            upgraded_summary="Up to date (0 pending update.* entities)",
            smoke_test="Not needed",
        )

    # Order updates safely: Add-ons/integrations first, then Core, then OS (which reboots)
    def _ha_order(item: dict[str, Any]) -> tuple[int, str]:
        eid = str(item.get("entity_id", ""))
        if eid == "update.home_assistant_operating_system_update":
            return (30, eid)
        if eid == "update.home_assistant_core_update":
            return (20, eid)
        return (10, eid)

    pending.sort(key=_ha_order)
    os_update_present = any(
        p.get("entity_id") == "update.home_assistant_operating_system_update" for p in pending
    )
    core_update_present = any(
        p.get("entity_id") == "update.home_assistant_core_update" for p in pending
    )
    reboot_reasons = []
    if os_update_present:
        reboot_reasons.append("Home Assistant OS update triggers VM/host reboot")
    if core_update_present:
        reboot_reasons.append("Home Assistant Core update restarts HA Core")

    reboot_needed = os_update_present
    decision = resolve_reboot_decision(
        policy=policy, reboot_needed=reboot_needed, changes_applied=bool(pending), approve_reboot=approve_reboot,
    )

    summary_items = [f"{p['entity_id']} ({p['installed']}->{p['latest']})" for p in pending]
    if not apply:
        notes = [f"Update order: {', '.join(summary_items)}"]
        for p in pending:
            if p.get("release_url"):
                notes.append(f"Release notes ({p['entity_id']}): {p['release_url']}")
        if do_backup:
            notes.append("Would request HA backup=true on each update.install call")
        notes.append(f"Under reboot_policy='{policy}': {decision}")
        return UpgradeResult(
            id=tid, name=name, type="homeassistant", mode="dry_run", status="dry_run",
            reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
            reboot_action=f"planned:{decision}",
            upgraded_summary=f"{len(pending)} update(s): {', '.join(summary_items[:3])}",
            notes=notes,
        )

    # Gate OS update behind reboot_policy before installing it (since HAOS update auto-reboots)
    notes: list[str] = []
    warnings: list[str] = []
    if os_update_present and decision in ("approval_required", "skipped_policy_never"):
        pending = [p for p in pending if p.get("entity_id") != "update.home_assistant_operating_system_update"]
        notes.append(
            f"Deferred update.home_assistant_operating_system_update under reboot_policy='{policy}' ({decision})."
        )
        if not pending:
            return UpgradeResult(
                id=tid, name=name, type="homeassistant", mode="applied",
                status="approval_required" if decision == "approval_required" else "ok",
                reboot_policy=policy, reboot_needed=True, reboot_reasons=reboot_reasons,
                reboot_action=decision, upgraded_summary="OS update deferred awaiting reboot approval",
                notes=notes,
            )

    headers = {"Authorization": f"Bearer {token}"}
    installed_ok: list[str] = []
    for item in pending:
        eid = item["entity_id"]
        payload: dict[str, Any] = {"entity_id": eid}
        if do_backup:
            payload["backup"] = True
        code, _, err = http_post_json(
            f"{url}/api/services/update/install",
            payload,
            headers=headers,
            timeout=120,
            insecure_tls=insecure_tls,
        )
        if code and 200 <= code < 300:
            installed_ok.append(eid)
        else:
            warnings.append(f"Failed to install {eid}: {err or code}")

    # Wait briefly and verify HA API responds
    if core_update_present or (os_update_present and decision == "reboot"):
        time.sleep(20)
    code, _, err = http_get_json(f"{url}/api/", headers=headers, timeout=ctx.http_timeout, insecure_tls=insecure_tls)
    smoke = "HA API OK (HTTP 200)" if code == 200 else f"HA API check: {err or code}"

    return UpgradeResult(
        id=tid, name=name, type="homeassistant", mode="applied",
        status="error" if warnings else ("approval_required" if os_update_present and decision == "approval_required" else "ok"),
        reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
        reboot_action="rebooted" if (os_update_present and decision == "reboot") else decision,
        backup_taken="HA update.install backup=true" if do_backup else None,
        upgraded_summary=f"Installed {len(installed_ok)}/{len(pending)}: {', '.join(installed_ok)}",
        smoke_test=smoke, notes=notes, warnings=warnings,
    )
