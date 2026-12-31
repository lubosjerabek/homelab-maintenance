from __future__ import annotations

import json
import re
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

VALID_REBOOT_POLICIES = {"ask", "if_needed", "always", "never"}

REBOOT_TRIGGER_PREFIXES = (
    "proxmox-kernel-",
    "linux-image-",
    "systemd",
    "dbus",
    "libc6",
    "zfsutils-linux",
    "zfs-initramfs",
    "libzfs",
)


@dataclass
class CheckResult:
    id: str
    name: str
    type: str
    status: str  # ok | updates_available | warning | error | unreachable | unconfigured | stopped
    current_version: str = "-"
    available_updates: int | None = None
    update_summary: str = "-"
    reboot_required: bool = False
    disk_health: str = "-"
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "status": self.status,
            "current_version": self.current_version,
            "available_updates": self.available_updates,
            "update_summary": self.update_summary,
            "reboot_required": self.reboot_required,
            "disk_health": self.disk_health,
            "notes": self.notes,
            "warnings": self.warnings,
            "details": self.details,
        }


@dataclass
class UpgradeResult:
    id: str
    name: str
    type: str
    mode: str  # dry_run | applied
    status: str  # ok | dry_run | up_to_date | approval_required | blocked | manual_required | error | stopped | unconfigured
    reboot_policy: str = "ask"
    reboot_needed: bool = False
    reboot_reasons: list[str] = field(default_factory=list)
    reboot_action: str = "not_needed"  # not_needed | rebooted | approval_required | skipped_policy_never | planned
    backup_taken: str | None = None
    upgraded_summary: str = "-"
    smoke_test: str = "-"
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "mode": self.mode,
            "status": self.status,
            "reboot_policy": self.reboot_policy,
            "reboot_needed": self.reboot_needed,
            "reboot_reasons": self.reboot_reasons,
            "reboot_action": self.reboot_action,
            "backup_taken": self.backup_taken,
            "upgraded_summary": self.upgraded_summary,
            "smoke_test": self.smoke_test,
            "notes": self.notes,
            "warnings": self.warnings,
            "details": self.details,
        }


@dataclass
class AdapterContext:
    targets_by_id: dict[str, dict[str, Any]]
    env: dict[str, str]
    ssh_timeout: int = 10
    http_timeout: int = 10
    default_backup_storage: str = "local"

    def resolve_parent_ssh(self, target: dict[str, Any]) -> tuple[str | None, int]:
        parent_id = target.get("hosted_on")
        if not parent_id:
            return None, 22
        parent = self.targets_by_id.get(parent_id)
        if not parent:
            return None, 22
        return parent.get("ssh_target"), int(parent.get("ssh_port", 22))

    def resolve_backup_storage(self, target: dict[str, Any]) -> str:
        if target.get("backup_storage"):
            return str(target["backup_storage"])
        parent_id = target.get("hosted_on")
        if parent_id and parent_id in self.targets_by_id:
            parent_storage = self.targets_by_id[parent_id].get("backup_storage")
            if parent_storage:
                return str(parent_storage)
        return self.default_backup_storage


def get_reboot_policy(target: dict[str, Any]) -> str:
    raw = str(target.get("reboot_policy", "ask")).strip().lower()
    return raw if raw in VALID_REBOOT_POLICIES else "ask"


def detect_reboot_needed(
    *,
    upgraded_packages: list[str] | None = None,
    reboot_required_file: bool = False,
    needrestart_output: str = "",
) -> tuple[bool, list[str]]:
    """Deterministically detect whether a host or container needs a reboot."""
    reasons: list[str] = []
    if reboot_required_file:
        reasons.append("/var/run/reboot-required is present")

    if re.search(r"^NEEDRESTART-KSTA:\s*[23]\b", needrestart_output, re.MULTILINE):
        reasons.append("needrestart reports pending kernel/ABI reboot")

    matched_pkgs: list[str] = []
    for pkg in upgraded_packages or []:
        clean = pkg.strip().split(":")[0]
        if any(clean == p or clean.startswith(p) for p in REBOOT_TRIGGER_PREFIXES):
            if clean not in matched_pkgs:
                matched_pkgs.append(clean)
    if matched_pkgs:
        reasons.append(f"core package(s) upgraded: {', '.join(matched_pkgs[:6])}")

    return bool(reasons), reasons


def resolve_reboot_decision(
    *,
    policy: str,
    reboot_needed: bool,
    changes_applied: bool,
    approve_reboot: bool = False,
) -> str:
    """Resolve deterministic reboot action from (policy, reboot_needed, changes_applied, approve_reboot).

    Returns one of: 'reboot' | 'approval_required' | 'skipped_policy_never' | 'not_needed'.
    """
    policy = policy.strip().lower() if policy else "ask"
    if policy not in VALID_REBOOT_POLICIES:
        policy = "ask"

    if policy == "never":
        return "skipped_policy_never" if reboot_needed else "not_needed"

    if policy == "always":
        if not changes_applied and not reboot_needed:
            return "not_needed"
        return "reboot"

    # policy is "ask" or "if_needed"
    if not reboot_needed:
        return "not_needed"

    if policy == "if_needed" or approve_reboot:
        return "reboot"

    return "approval_required"


def is_placeholder(value: str | None) -> bool:
    if not value or not value.strip():
        return True
    lowered = value.strip().lower()
    return (
        "192.0.2." in lowered
        or "example." in lowered
        or "<" in lowered
        or "changeme" in lowered
    )


def run_ssh(
    ssh_target: str,
    remote_script: str,
    *,
    port: int = 22,
    timeout: int = 10,
    cmd_timeout: int | None = None,
    shell: str = "sh",
) -> tuple[int, str, str]:
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout}",
        "-p",
        str(port),
        ssh_target,
        f"{shell} -s",
    ]
    effective_timeout = cmd_timeout if cmd_timeout is not None else max(timeout + 25, 35)
    try:
        proc = subprocess.run(
            cmd,
            input=remote_script,
            text=True,
            capture_output=True,
            timeout=effective_timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"SSH command timed out after {effective_timeout}s"
    except OSError as exc:
        return 127, "", str(exc)


def wait_for_ssh(
    ssh_target: str,
    *,
    port: int = 22,
    initial_delay: int = 15,
    max_wait: int = 180,
    poll_interval: int = 5,
) -> bool:
    time.sleep(initial_delay)
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        rc, _, _ = run_ssh(ssh_target, "true", port=port, timeout=5, cmd_timeout=10, shell="sh")
        if rc == 0:
            return True
        time.sleep(poll_interval)
    return False


def http_get_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 10,
    insecure_tls: bool = False,
) -> tuple[int | None, Any, str | None]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    context = None
    if insecure_tls and url.lower().startswith("https://"):
        context = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw), None
    except urllib.error.HTTPError as exc:
        return exc.code, None, f"HTTP {exc.code}: {exc.reason}"
    except urllib.error.URLError as exc:
        return None, None, f"Connection error: {exc.reason}"
    except (json.JSONDecodeError, TimeoutError, OSError) as exc:
        return None, None, str(exc)


def http_post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    insecure_tls: bool = False,
) -> tuple[int | None, Any, str | None]:
    data = json.dumps(payload).encode("utf-8")
    merged_headers = {"Content-Type": "application/json"}
    if headers:
        merged_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=merged_headers, method="POST")
    context = None
    if insecure_tls and url.lower().startswith("https://"):
        context = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else None
            return resp.status, parsed, None
    except urllib.error.HTTPError as exc:
        return exc.code, None, f"HTTP {exc.code}: {exc.reason}"
    except urllib.error.URLError as exc:
        return None, None, f"Connection error: {exc.reason}"
    except (json.JSONDecodeError, TimeoutError, OSError) as exc:
        return None, None, str(exc)


def check_dns(dns_ip: str, query_host: str = "deb.debian.org") -> tuple[bool, str]:
    dig_bin = shutil.which("dig")
    if not dig_bin:
        return True, "dig not installed (skipped DNS probe)"
    try:
        proc = subprocess.run(
            [dig_bin, "+short", "+time=2", "+tries=1", f"@{dns_ip}", query_host],
            text=True,
            capture_output=True,
            timeout=5,
        )
        answers = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if proc.returncode == 0 and answers:
            return True, f"DNS OK ({query_host} -> {answers[0]})"
        err = proc.stderr.strip() or proc.stdout.strip() or "no answer"
        return False, f"DNS probe failed against {dns_ip}: {err}"
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"DNS probe error against {dns_ip}: {exc}"


def parse_sections(output: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in output.splitlines():
        if line.startswith("=== ") and line.endswith(" ==="):
            current = line[4:-4].strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return {k: "\n".join(v).strip() for k, v in sections.items()}


def parse_apt_inst_packages(apt_sim_output: str) -> list[str]:
    """Extract package names from `apt-get -s dist-upgrade` Inst lines."""
    return re.findall(r"^Inst\s+([^\s]+)", apt_sim_output, re.MULTILINE)
