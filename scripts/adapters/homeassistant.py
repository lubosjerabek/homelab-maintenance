from __future__ import annotations

import json
import time
from typing import Any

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


def _get_pve_guest_osinfo(target: dict[str, Any], ctx: AdapterContext) -> dict[str, Any] | None:
    vmid = target.get("vmid")
    parent_ssh, parent_port = ctx.resolve_parent_ssh(target)
    if not vmid or is_placeholder(parent_ssh):
        return None
    rc, stdout, _ = run_ssh(
        parent_ssh,
        f"qm agent {int(vmid)} get-osinfo 2>/dev/null || true",
        port=parent_port,
        timeout=ctx.ssh_timeout,
        shell="sh",
    )
    if rc != 0 or not stdout.strip():
        return None
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _wait_for_pve_guest_osinfo(
    target: dict[str, Any],
    ctx: AdapterContext,
    *,
    max_wait: int = 30,
    poll_interval: int = 5,
) -> dict[str, Any] | None:
    deadline = time.monotonic() + max_wait
    while True:
        info = _get_pve_guest_osinfo(target, ctx)
        if info:
            return info
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_interval)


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

    guest_osinfo = _get_pve_guest_osinfo(target, ctx)
    booted_os_ver = str(guest_osinfo.get("version-id") or "").strip() if guest_osinfo else None
    booted_os_ver = booted_os_ver or None
    host_reboot_pending = bool(booted_os_ver and os_ver and booted_os_ver != os_ver)
    if host_reboot_pending:
        reboot_req = True
        warnings.append(
            f"Host reboot pending: running OS {booted_os_ver}, staged OS {os_ver} awaits reboot"
        )

    ver_parts = [f"Core {core_ver}"]
    if host_reboot_pending:
        ver_parts.append(f"OS {booted_os_ver} (staged {os_ver})")
    elif os_ver:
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
        update_summary = (
            f"Reboot pending (OS {booted_os_ver} -> {os_ver})"
            if host_reboot_pending
            else "Up to date"
        )

    details: dict[str, Any] = {
        "pending_updates": pending_entities,
        "host_reboot_pending": host_reboot_pending,
    }
    if booted_os_ver:
        details["booted_os_version"] = booted_os_ver
    if os_ver:
        details["staged_os_version"] = os_ver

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
        details=details,
    )


def _wait_for_ha_api(
    url: str,
    headers: dict[str, str],
    *,
    http_timeout: int,
    insecure_tls: bool,
    initial_delay: int = 20,
    max_wait: int = 240,
    poll_interval: int = 10,
    expect_down: bool = False,
    down_wait: int = 30,
) -> tuple[int | None, str | None]:
    if expect_down:
        down_deadline = time.monotonic() + down_wait
        while time.monotonic() < down_deadline:
            code, _, _ = http_get_json(
                f"{url}/api/",
                headers=headers,
                timeout=min(http_timeout, 5),
                insecure_tls=insecure_tls,
            )
            if code != 200:
                break
            time.sleep(2)

    time.sleep(initial_delay)
    deadline = time.monotonic() + max_wait
    last_code: int | None = None
    last_err: str | None = None
    while True:
        code, _, err = http_get_json(
            f"{url}/api/",
            headers=headers,
            timeout=http_timeout,
            insecure_tls=insecure_tls,
        )
        if code == 200:
            return code, None
        last_code, last_err = code, err
        if time.monotonic() >= deadline:
            return last_code, last_err
        time.sleep(poll_interval)


def _trigger_ha_host_reboot(
    url: str,
    headers: dict[str, str],
    *,
    http_timeout: int,
    insecure_tls: bool,
) -> tuple[bool, str]:
    code, _, err = http_post_json(
        f"{url}/api/services/hassio/host_reboot",
        {},
        headers=headers,
        timeout=max(http_timeout, 30),
        insecure_tls=insecure_tls,
    )
    if code is not None and 200 <= code < 300:
        return True, "Triggered HA host reboot via hassio.host_reboot"
    if code is None:
        return (
            True,
            f"Triggered HA host reboot via hassio.host_reboot (connection closed during shutdown: {err})",
        )
    return False, f"Failed to trigger HA host reboot (hassio.host_reboot): {err or code}"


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
    vmid = target.get("vmid")
    parent_ssh, parent_port = ctx.resolve_parent_ssh(target)
    pve_backup_enabled = bool(vmid and target.get("hosted_on") and not is_placeholder(parent_ssh))
    backup_storage = ctx.resolve_backup_storage(target)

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

    host_reboot_pending = bool(cur.details.get("host_reboot_pending", False))
    booted_os_before = cur.details.get("booted_os_version")
    staged_os_before = cur.details.get("staged_os_version")

    if not pending and not host_reboot_pending:
        return UpgradeResult(
            id=tid, name=name, type="homeassistant", mode="dry_run" if not apply else "applied",
            status="up_to_date", reboot_policy=policy,
            upgraded_summary="Up to date (0 pending update.* entities)",
            smoke_test="Not needed",
        )

    # Order updates safely: Add-ons/integrations first, then Core, then OS (which requires host reboot)
    def _ha_order(item: dict[str, Any]) -> tuple[int, str]:
        eid = str(item.get("entity_id", ""))
        if eid == "update.home_assistant_operating_system_update":
            return (30, eid)
        if eid == "update.home_assistant_core_update":
            return (20, eid)
        return (10, eid)

    pending.sort(key=_ha_order)
    os_item = next(
        (p for p in pending if p.get("entity_id") == "update.home_assistant_operating_system_update"),
        None,
    )
    os_update_present = os_item is not None
    core_update_present = any(
        p.get("entity_id") == "update.home_assistant_core_update" for p in pending
    )
    target_os_version: str | None = None
    if os_item and os_item.get("latest"):
        target_os_version = str(os_item["latest"]).strip()
    elif host_reboot_pending and staged_os_before:
        target_os_version = str(staged_os_before).strip()

    reboot_reasons: list[str] = []
    if os_update_present:
        reboot_reasons.append("Home Assistant OS update requires host reboot")
    elif host_reboot_pending:
        reboot_reasons.append(
            f"Staged Home Assistant OS {staged_os_before} awaits host reboot (running {booted_os_before})"
        )
    if core_update_present:
        reboot_reasons.append("Home Assistant Core update restarts HA Core")

    reboot_needed = os_update_present or host_reboot_pending
    decision = resolve_reboot_decision(
        policy=policy, reboot_needed=reboot_needed, changes_applied=bool(pending), approve_reboot=approve_reboot,
    )

    summary_items = [f"{p['entity_id']} ({p['installed']}->{p['latest']})" for p in pending]
    if not apply:
        notes: list[str] = []
        if pending:
            notes.append(f"Update order: {', '.join(summary_items)}")
            for p in pending:
                if p.get("release_url"):
                    notes.append(f"Release notes ({p['entity_id']}): {p['release_url']}")
            if do_backup:
                if pve_backup_enabled:
                    notes.append(
                        f"Would run PVE vzdump {int(vmid)} -> '{backup_storage}' (--compress zstd --mode snapshot)"
                    )
                notes.append("Would request HA backup=true on each update.install call")
        if reboot_needed:
            if host_reboot_pending and not os_update_present:
                notes.append(
                    f"Host reboot pending: running OS {booted_os_before}, staged OS {staged_os_before}"
                )
            notes.append("Would trigger HA host reboot via hassio.host_reboot and verify booted OS")
        notes.append(f"Under reboot_policy='{policy}': {decision}")
        dry_summary = (
            f"{len(pending)} update(s): {', '.join(summary_items[:3])}"
            if pending
            else f"Host reboot pending (OS {booted_os_before} -> {staged_os_before})"
        )
        return UpgradeResult(
            id=tid, name=name, type="homeassistant", mode="dry_run", status="dry_run",
            reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
            reboot_action=f"planned:{decision}",
            upgraded_summary=dry_summary,
            notes=notes,
        )

    # Gate OS update / pending host reboot behind reboot_policy before making changes
    notes = []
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
    elif not pending and host_reboot_pending and decision in ("approval_required", "skipped_policy_never"):
        notes.append(
            f"Deferred host reboot for staged OS {staged_os_before} under reboot_policy='{policy}' ({decision})."
        )
        return UpgradeResult(
            id=tid, name=name, type="homeassistant", mode="applied",
            status="approval_required" if decision == "approval_required" else "ok",
            reboot_policy=policy, reboot_needed=True, reboot_reasons=reboot_reasons,
            reboot_action=decision,
            upgraded_summary=f"Host reboot deferred (staged OS {staged_os_before} awaiting reboot)",
            notes=notes,
        )

    backup_parts: list[str] = []
    if pending and do_backup and pve_backup_enabled:
        b_cmd = f"vzdump {int(vmid)} --storage {backup_storage} --compress zstd --mode snapshot"
        b_rc, b_out, b_err = run_ssh(
            parent_ssh,
            b_cmd,
            port=parent_port,
            timeout=ctx.ssh_timeout,
            cmd_timeout=900,
        )
        if b_rc != 0:
            return UpgradeResult(
                id=tid,
                name=name,
                type="homeassistant",
                mode="applied",
                status="error",
                reboot_policy=policy,
                reboot_needed=reboot_needed,
                reboot_reasons=reboot_reasons,
                reboot_action="not_needed",
                warnings=[
                    f"Pre-upgrade vzdump {int(vmid)} failed (rc={b_rc}): {(b_err or b_out).strip()[-300:]}"
                ],
                notes=notes,
            )
        pve_backup_desc = f"vzdump {int(vmid)} -> {backup_storage}"
        backup_parts.append(pve_backup_desc)
        notes.append(f"Pre-upgrade PVE backup succeeded: {pve_backup_desc}")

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
            timeout=300,
            insecure_tls=insecure_tls,
        )
        if code and 200 <= code < 300:
            installed_ok.append(eid)
        else:
            warnings.append(f"Failed to install {eid}: {err or code}")

    if do_backup and installed_ok:
        backup_parts.append("HA update.install backup=true")

    os_update_installed = "update.home_assistant_operating_system_update" in installed_ok
    core_update_installed = "update.home_assistant_core_update" in installed_ok
    should_host_reboot = (os_update_installed or host_reboot_pending) and decision == "reboot"

    reboot_action = decision if reboot_needed else "not_needed"
    if should_host_reboot:
        already_rebooted = False
        need_explicit_reboot = True
        if os_update_installed and pve_backup_enabled and target_os_version:
            post_osinfo = _get_pve_guest_osinfo(target, ctx)
            post_os_ver = str(post_osinfo.get("version-id") or "").strip() if post_osinfo else None
            if post_osinfo is None and booted_os_before:
                need_explicit_reboot = False
                notes.append("HAOS host reboot already in progress after update.install")
            elif post_os_ver == target_os_version:
                already_rebooted = True
                need_explicit_reboot = False
                notes.append(f"Host already booted into Home Assistant OS {target_os_version}")

        if need_explicit_reboot:
            reboot_ok, reboot_msg = _trigger_ha_host_reboot(
                url,
                headers,
                http_timeout=ctx.http_timeout,
                insecure_tls=insecure_tls,
            )
            if reboot_ok:
                notes.append(reboot_msg)
            else:
                warnings.append(reboot_msg)
        else:
            reboot_ok = True

        if already_rebooted:
            code, _, err = http_get_json(
                f"{url}/api/",
                headers=headers,
                timeout=ctx.http_timeout,
                insecure_tls=insecure_tls,
            )
        elif reboot_ok:
            code, err = _wait_for_ha_api(
                url,
                headers,
                http_timeout=ctx.http_timeout,
                insecure_tls=insecure_tls,
                initial_delay=15,
                max_wait=240,
                poll_interval=10,
                expect_down=need_explicit_reboot,
                down_wait=30,
            )
        else:
            code, _, err = http_get_json(
                f"{url}/api/",
                headers=headers,
                timeout=ctx.http_timeout,
                insecure_tls=insecure_tls,
            )

        if not reboot_ok:
            reboot_action = "reboot_failed"
            smoke = "HA API OK (HTTP 200)" if code == 200 else f"HA API check: {err or code}"
        elif code != 200:
            reboot_action = "rebooted"
            warnings.append(f"HA API did not recover after host reboot: {err or code}")
            smoke = f"HA API check: {err or code}"
        elif pve_backup_enabled and target_os_version:
            final_osinfo = _wait_for_pve_guest_osinfo(target, ctx)
            final_booted_os = str(final_osinfo.get("version-id") or "").strip() if final_osinfo else None
            if final_booted_os == target_os_version:
                reboot_action = "rebooted"
                notes.append(f"Verified booted OS via PVE guest agent: Home Assistant OS {final_booted_os}")
                smoke = f"HA API OK (HTTP 200), booted OS {final_booted_os}"
            elif final_booted_os:
                reboot_action = "reboot_failed"
                warnings.append(
                    f"Post-reboot verification failed: VM {int(vmid)} still booted on OS {final_booted_os} "
                    f"(expected {target_os_version})"
                )
                smoke = f"HA API OK (HTTP 200), booted OS still {final_booted_os} (expected {target_os_version})"
            else:
                reboot_action = "rebooted"
                smoke = "HA API OK (HTTP 200)"
        else:
            reboot_action = "rebooted"
            smoke = "HA API OK (HTTP 200)"
    else:
        if core_update_installed:
            code, err = _wait_for_ha_api(
                url,
                headers,
                http_timeout=ctx.http_timeout,
                insecure_tls=insecure_tls,
                initial_delay=20,
                max_wait=120,
                poll_interval=10,
            )
        else:
            code, _, err = http_get_json(
                f"{url}/api/",
                headers=headers,
                timeout=ctx.http_timeout,
                insecure_tls=insecure_tls,
            )
        smoke = "HA API OK (HTTP 200)" if code == 200 else f"HA API check: {err or code}"
        if os_update_present and not os_update_installed and not host_reboot_pending:
            reboot_action = "not_needed"

    if pending:
        upgraded_summary = f"Installed {len(installed_ok)}/{len(pending)}: {', '.join(installed_ok)}"
    elif reboot_action == "rebooted":
        upgraded_summary = f"Rebooted host to activate staged OS {target_os_version}"
    else:
        upgraded_summary = f"Failed to reboot host for staged OS {target_os_version}"

    return UpgradeResult(
        id=tid, name=name, type="homeassistant", mode="applied",
        status="error" if warnings else ("approval_required" if reboot_needed and decision == "approval_required" else "ok"),
        reboot_policy=policy, reboot_needed=reboot_needed, reboot_reasons=reboot_reasons,
        reboot_action=reboot_action,
        backup_taken=", ".join(backup_parts) or None,
        upgraded_summary=upgraded_summary,
        smoke_test=smoke, notes=notes, warnings=warnings,
    )
