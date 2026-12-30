from __future__ import annotations

import json
import shutil
import ssl
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any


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
class AdapterContext:
    targets_by_id: dict[str, dict[str, Any]]
    env: dict[str, str]
    ssh_timeout: int = 10
    http_timeout: int = 10

    def resolve_parent_ssh(self, target: dict[str, Any]) -> tuple[str | None, int]:
        parent_id = target.get("hosted_on")
        if not parent_id:
            return None, 22
        parent = self.targets_by_id.get(parent_id)
        if not parent:
            return None, 22
        return parent.get("ssh_target"), int(parent.get("ssh_port", 22))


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
    try:
        proc = subprocess.run(
            cmd,
            input=remote_script,
            text=True,
            capture_output=True,
            timeout=max(timeout + 25, 35),
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"SSH command timed out after {max(timeout + 25, 35)}s"
    except OSError as exc:
        return 127, "", str(exc)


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
