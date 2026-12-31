#!/usr/bin/env python3
"""Modular Homelab Maintenance CLI.

Reads inventory.toml + optional .env, auto-discovers adapters in scripts/adapters/,
runs read-only health/update checks, plans dependency-safe maintenance, and
executes deterministic policy-driven upgrades (dry-run by default).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib
import json
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from adapters.base import AdapterContext, CheckResult, UpgradeResult, get_reboot_policy  # noqa: E402

STATUS_BADGE = {
    "ok": "OK",
    "updates_available": "UPDATES",
    "warning": "WARN",
    "error": "ERROR",
    "unreachable": "DOWN",
    "unconfigured": "SETUP",
    "stopped": "STOPPED",
    "dry_run": "DRY-RUN",
    "up_to_date": "UP-TO-DATE",
    "approval_required": "NEEDS-REBOOT-OK",
    "blocked": "BLOCKED",
    "manual_required": "MANUAL",
}


def load_env(env_path: Path) -> dict[str, str]:
    merged = dict(os.environ)
    if not env_path.is_file():
        return merged
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in merged:
            merged[k] = v
    return merged


def load_inventory(inv_path: Path) -> dict[str, Any]:
    if not inv_path.is_file():
        print(
            f"ERROR: Inventory file not found at {inv_path}\n"
            f"Copy {REPO_ROOT / 'inventory.example.toml'} to {inv_path} and edit your hosts.",
            file=sys.stderr,
        )
        sys.exit(2)
    with inv_path.open("rb") as fh:
        return tomllib.load(fh)


def discover_adapters() -> list[str]:
    adapters_dir = SCRIPT_DIR / "adapters"
    names = []
    for path in sorted(adapters_dir.glob("*.py")):
        if path.stem not in ("__init__", "base"):
            names.append(path.stem)
    return names


def run_target_check(
    target: dict[str, Any],
    ctx: AdapterContext,
    check_updates: bool,
) -> CheckResult:
    adapter_type = str(target.get("type", "")).strip()
    tid = target.get("id", "unknown")
    name = target.get("name", tid)
    try:
        mod = importlib.import_module(f"adapters.{adapter_type}")
    except ModuleNotFoundError:
        return CheckResult(
            id=tid,
            name=name,
            type=adapter_type or "?",
            status="error",
            warnings=[
                f"No adapter found for type '{adapter_type}'. "
                f"Create scripts/adapters/{adapter_type}.py to support it."
            ],
        )
    try:
        return mod.check(target, ctx, check_updates=check_updates)
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            id=tid,
            name=name,
            type=adapter_type,
            status="error",
            warnings=[f"Adapter crashed: {exc}"],
        )


def run_target_upgrade(
    target: dict[str, Any],
    ctx: AdapterContext,
    *,
    apply: bool,
    skip_backup: bool,
    approve_reboot: bool,
    entities: list[str] | None,
) -> UpgradeResult:
    adapter_type = str(target.get("type", "")).strip()
    tid = target.get("id", "unknown")
    name = target.get("name", tid)
    policy = get_reboot_policy(target)
    try:
        mod = importlib.import_module(f"adapters.{adapter_type}")
    except ModuleNotFoundError:
        return UpgradeResult(
            id=tid, name=name, type=adapter_type or "?",
            mode="applied" if apply else "dry_run", status="error", reboot_policy=policy,
            warnings=[f"No adapter found for type '{adapter_type}'."],
        )
    upgrade_fn = getattr(mod, "upgrade", None)
    if not callable(upgrade_fn):
        return UpgradeResult(
            id=tid, name=name, type=adapter_type,
            mode="applied" if apply else "dry_run", status="manual_required", reboot_policy=policy,
            upgraded_summary=f"Adapter '{adapter_type}' is check-only (no automated upgrade() implemented)",
        )
    try:
        return upgrade_fn(
            target,
            ctx,
            apply=apply,
            skip_backup=skip_backup,
            approve_reboot=approve_reboot,
            entities=entities,
        )
    except Exception as exc:  # noqa: BLE001
        return UpgradeResult(
            id=tid, name=name, type=adapter_type,
            mode="applied" if apply else "dry_run", status="error", reboot_policy=policy,
            warnings=[f"Upgrade adapter crashed: {exc}"],
        )


def compute_maintenance_order(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def score(t: dict[str, Any]) -> tuple[int, int, str]:
        provides = t.get("provides") or []
        if "hypervisor" in provides:
            tier = 60
        elif "gateway" in provides or "lan" in provides:
            tier = 80
        elif "dns" in provides:
            tier = 40
        elif "storage" in provides:
            tier = 70
        else:
            tier = 20
        has_host = 0 if t.get("hosted_on") else 1
        return (tier, has_host, str(t.get("id", "")))

    return sorted(targets, key=score)


def render_markdown(
    results: list[CheckResult],
    targets_by_id: dict[str, dict[str, Any]],
) -> str:
    lines: list[str] = []
    lines.append("## Homelab Health & Update Dashboard")
    lines.append("")
    lines.append("| Target | Type | Status | Current Version | Updates | Disk / Storage | Reboot? |")
    lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
    for r in results:
        badge = STATUS_BADGE.get(r.status, r.status.upper())
        reboot = "Yes" if r.reboot_required else "No"
        lines.append(
            f"| `{r.id}` ({r.name}) | `{r.type}` | **{badge}** | {r.current_version} | "
            f"{r.update_summary} | {r.disk_health} | {reboot} |"
        )

    warnings_block: list[str] = []
    notes_block: list[str] = []
    for r in results:
        for w in r.warnings:
            warnings_block.append(f"- **`{r.id}`**: {w}")
        for n in r.notes:
            notes_block.append(f"- **`{r.id}`**: {n}")

    if warnings_block:
        lines.append("")
        lines.append("### Warnings & Action Needed")
        lines.extend(warnings_block)

    if notes_block:
        lines.append("")
        lines.append("### Notes & Setup Hints")
        lines.extend(notes_block)

    impacted = [r for r in results if r.status in ("updates_available", "warning")]
    dep_notes: list[str] = []
    for r in impacted:
        dependents = [
            tid
            for tid, t in targets_by_id.items()
            if t.get("hosted_on") == r.id or r.id in (t.get("depends_on") or [])
        ]
        if dependents:
            dep_notes.append(
                f"- Updating/rebooting **`{r.id}`** affects: {', '.join(f'`{d}`' for d in dependents)}"
            )
    if dep_notes:
        lines.append("")
        lines.append("### Dependency Impact")
        lines.extend(dep_notes)

    return "\n".join(lines)


def render_upgrade_markdown(results: list[UpgradeResult]) -> str:
    mode_label = "Applied" if any(r.mode == "applied" for r in results) else "Dry Run (no changes made)"
    lines: list[str] = []
    lines.append(f"## Homelab Upgrade Report — {mode_label}")
    lines.append("")
    lines.append("| Target | Status | Changes | Backup | Reboot Policy | Reboot Action | Smoke Test |")
    lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
    for r in results:
        badge = STATUS_BADGE.get(r.status, r.status.upper())
        backup = r.backup_taken or "-"
        lines.append(
            f"| `{r.id}` ({r.name}) | **{badge}** | {r.upgraded_summary} | "
            f"{backup} | `{r.reboot_policy}` | `{r.reboot_action}` | {r.smoke_test} |"
        )

    warnings_block = [f"- **`{r.id}`**: {w}" for r in results for w in r.warnings]
    notes_block = [f"- **`{r.id}`**: {n}" for r in results for n in r.notes]

    if warnings_block:
        lines.append("")
        lines.append("### Warnings")
        lines.extend(warnings_block)
    if notes_block:
        lines.append("")
        lines.append("### Details")
        lines.extend(notes_block)
    return "\n".join(lines)


def _make_context(inv: dict[str, Any], env_path: Path) -> tuple[AdapterContext, list[dict[str, Any]], dict[str, dict[str, Any]]]:
    settings = inv.get("settings") or {}
    all_targets = [t for t in (inv.get("targets") or []) if t.get("enabled", True)]
    targets_by_id = {t["id"]: t for t in all_targets}
    ctx = AdapterContext(
        targets_by_id=targets_by_id,
        env=load_env(env_path),
        ssh_timeout=int(settings.get("ssh_timeout_seconds", 10)),
        http_timeout=int(settings.get("http_timeout_seconds", 10)),
        default_backup_storage=str(settings.get("default_backup_storage", "local")),
    )
    return ctx, all_targets, targets_by_id


def cmd_check(args: argparse.Namespace) -> int:
    inv = load_inventory(Path(args.inventory))
    ctx, all_targets, targets_by_id = _make_context(inv, Path(args.env))

    selected = all_targets
    if args.target:
        selected = [t for t in selected if t["id"] in args.target]
    if args.type:
        selected = [t for t in selected if t.get("type") in args.type]

    if not selected:
        print("No matching enabled targets in inventory.", file=sys.stderr)
        return 1

    results_map: dict[str, CheckResult] = {}
    max_workers = min(6, len(selected))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_to_id = {
            pool.submit(run_target_check, t, ctx, args.check_updates): t["id"]
            for t in selected
        }
        for fut in concurrent.futures.as_completed(future_to_id):
            tid = future_to_id[fut]
            results_map[tid] = fut.result()

    ordered_results = [results_map[t["id"]] for t in selected]

    if args.format == "json":
        print(json.dumps([r.to_dict() for r in ordered_results], indent=2))
    else:
        print(render_markdown(ordered_results, targets_by_id))

    return 0


def cmd_upgrade(args: argparse.Namespace) -> int:
    inv = load_inventory(Path(args.inventory))
    ctx, all_targets, _ = _make_context(inv, Path(args.env))

    selected = all_targets
    if args.target:
        selected = [t for t in selected if t["id"] in args.target]
    if args.type:
        selected = [t for t in selected if t.get("type") in args.type]

    if not selected:
        print("No matching enabled targets in inventory.", file=sys.stderr)
        return 1

    # Always run upgrades sequentially in dependency-safe order
    ordered = compute_maintenance_order(selected)
    results: list[UpgradeResult] = []
    for t in ordered:
        res = run_target_upgrade(
            t,
            ctx,
            apply=args.apply,
            skip_backup=args.skip_backup,
            approve_reboot=args.approve_reboot,
            entities=args.entity,
        )
        results.append(res)
        # Halt multi-target applied rollout immediately if a target errors or blocks
        if args.apply and res.status in ("error", "blocked"):
            break

    if args.format == "json":
        print(json.dumps([r.to_dict() for r in results], indent=2))
    else:
        print(render_upgrade_markdown(results))

    return 1 if any(r.status in ("error", "blocked") for r in results) else 0


def cmd_plan(args: argparse.Namespace) -> int:
    inv = load_inventory(Path(args.inventory))
    targets = [t for t in (inv.get("targets") or []) if t.get("enabled", True)]
    ordered = compute_maintenance_order(targets)
    print("## Recommended Dependency-Safe Maintenance Order\n")
    print("1. **Verify storage health & take pre-flight backups** (HA backup, AdGuard config, PVE `vzdump` snapshots).")
    for idx, t in enumerate(ordered, start=2):
        provides = ", ".join(t.get("provides") or [])
        hosted = f" (hosted on `{t['hosted_on']}`)" if t.get("hosted_on") else ""
        role = f" — provides: {provides}" if provides else ""
        policy = get_reboot_policy(t)
        print(f"{idx}. **`{t['id']}`** (`{t.get('type')}`, `reboot_policy={policy}`){hosted}{role}")
    return 0


def cmd_adapters(_args: argparse.Namespace) -> int:
    print("Available adapters:")
    for name in discover_adapters():
        print(f"  - {name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Modular Homelab Maintenance CLI")
    parser.add_argument(
        "--inventory",
        default=str(REPO_ROOT / "inventory.toml"),
        help="Path to inventory.toml (default: <repo>/inventory.toml)",
    )
    parser.add_argument(
        "--env",
        default=str(REPO_ROOT / ".env"),
        help="Path to optional .env secrets file (default: <repo>/.env)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Run read-only health and optional update checks")
    p_check.add_argument("--check-updates", action="store_true", help="Also run package/upstream update checks")
    p_check.add_argument("--target", action="append", help="Filter by target id (repeatable)")
    p_check.add_argument("--type", action="append", help="Filter by adapter type (repeatable)")
    p_check.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p_check.set_defaults(func=cmd_check)

    p_upg = sub.add_parser("upgrade", help="Run deterministic policy-driven upgrades (dry-run by default)")
    p_upg.add_argument("--target", action="append", help="Target id to upgrade (repeatable)")
    p_upg.add_argument("--type", action="append", help="Filter by adapter type (repeatable)")
    p_upg.add_argument("--apply", action="store_true", help="Actually execute backups/upgrades (default is dry-run)")
    p_upg.add_argument("--approve-reboot", action="store_true", help="Authorize reboot for targets with reboot_policy='ask'")
    p_upg.add_argument("--skip-backup", action="store_true", help="Skip pre-upgrade snapshot/config backup")
    p_upg.add_argument("--entity", action="append", help="Home Assistant only: restrict to specific update.* entity IDs")
    p_upg.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p_upg.set_defaults(func=cmd_upgrade)

    p_plan = sub.add_parser("plan", help="Show dependency-safe maintenance order and reboot policies")
    p_plan.set_defaults(func=cmd_plan)

    p_adapters = sub.add_parser("adapters", help="List auto-discovered device adapters")
    p_adapters.set_defaults(func=cmd_adapters)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
