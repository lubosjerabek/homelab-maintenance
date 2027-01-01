from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from adapters import homeassistant  # noqa: E402
from adapters.base import AdapterContext, CheckResult  # noqa: E402


class HomeAssistantUpgradeBackupTests(unittest.TestCase):
    def _make_ctx_and_target(self) -> tuple[dict, AdapterContext]:
        pve_target = {
            "id": "pve-main",
            "name": "Proxmox VE",
            "type": "pve",
            "ssh_target": "root@192.168.1.101",
            "backup_storage": "local",
        }
        ha_target = {
            "id": "haos",
            "name": "Home Assistant OS",
            "type": "homeassistant",
            "hosted_on": "pve-main",
            "vmid": 100,
            "url": "https://homeassistant.jerabin:8123",
            "token_env": "HA_TOKEN",
            "backup_before_upgrade": True,
            "reboot_policy": "ask",
            "insecure_tls": True,
        }
        ctx = AdapterContext(
            targets_by_id={"pve-main": pve_target, "haos": ha_target},
            env={"HA_TOKEN": "test-token"},
        )
        return ha_target, ctx

    def _pending_os_check(self) -> CheckResult:
        return CheckResult(
            id="haos",
            name="Home Assistant OS",
            type="homeassistant",
            status="updates_available",
            current_version="Core 2026.12.4 / OS 18.4 / Sup 2026.12.4",
            available_updates=1,
            update_summary="1 update(s): Home Assistant Operating System Update (18.4 -> 19.0)",
            reboot_required=True,
            details={
                "pending_updates": [
                    {
                        "entity_id": "update.home_assistant_operating_system_update",
                        "name": "Home Assistant Operating System Update",
                        "installed": "18.4",
                        "latest": "19.0",
                        "release_url": "https://github.com/home-assistant/operating-system/releases/tag/19.0",
                    }
                ],
                "booted_os_version": "18.4",
                "staged_os_version": "18.4",
                "host_reboot_pending": False,
            },
        )

    def _staged_reboot_pending_check(self) -> CheckResult:
        return CheckResult(
            id="haos",
            name="Home Assistant OS",
            type="homeassistant",
            status="warning",
            current_version="Core 2026.12.4 / OS 18.4 (staged 19.0) / Sup 2026.12.4",
            available_updates=0,
            update_summary="Reboot pending (OS 18.4 -> 19.0)",
            reboot_required=True,
            warnings=["Host reboot pending: running OS 18.4, staged OS 19.0 awaits reboot"],
            details={
                "pending_updates": [],
                "booted_os_version": "18.4",
                "staged_os_version": "19.0",
                "host_reboot_pending": True,
            },
        )

    def test_check_detects_staged_os_awaiting_host_reboot(self) -> None:
        target, ctx = self._make_ctx_and_target()

        def fake_ssh(_ssh_target, cmd, **_kwargs):
            if cmd.startswith("qm status"):
                return 0, "status: running\n", ""
            if "get-osinfo" in cmd:
                return 0, json.dumps({"id": "haos", "version-id": "18.4"}), ""
            raise AssertionError(f"Unexpected SSH cmd: {cmd}")

        def fake_http_get(url: str, **_kwargs):
            if url.endswith("/api/config"):
                return 200, {"version": "2026.12.4", "state": "RUNNING"}, None
            if url.endswith("/api/states"):
                return (
                    200,
                    [
                        {
                            "entity_id": "update.home_assistant_operating_system_update",
                            "state": "off",
                            "attributes": {
                                "friendly_name": "Home Assistant Operating System Update",
                                "installed_version": "19.0",
                                "latest_version": "19.0",
                            },
                        },
                        {
                            "entity_id": "update.home_assistant_supervisor_update",
                            "state": "off",
                            "attributes": {
                                "friendly_name": "Home Assistant Supervisor Update",
                                "installed_version": "2026.12.4",
                                "latest_version": "2026.12.4",
                            },
                        },
                    ],
                    None,
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch.object(homeassistant, "run_ssh", side_effect=fake_ssh),
            mock.patch.object(homeassistant, "http_get_json", side_effect=fake_http_get),
        ):
            res = homeassistant.check(target, ctx)

        self.assertEqual(res.status, "warning")
        self.assertTrue(res.reboot_required)
        self.assertEqual(res.current_version, "Core 2026.12.4 / OS 18.4 (staged 19.0) / Sup 2026.12.4")
        self.assertEqual(res.update_summary, "Reboot pending (OS 18.4 -> 19.0)")
        self.assertTrue(res.details["host_reboot_pending"])
        self.assertEqual(res.details["booted_os_version"], "18.4")
        self.assertEqual(res.details["staged_os_version"], "19.0")
        self.assertTrue(any("Host reboot pending" in w for w in res.warnings))

    def test_check_ok_when_booted_os_matches_staged_os(self) -> None:
        target, ctx = self._make_ctx_and_target()

        def fake_ssh(_ssh_target, cmd, **_kwargs):
            if cmd.startswith("qm status"):
                return 0, "status: running\n", ""
            if "get-osinfo" in cmd:
                return 0, json.dumps({"id": "haos", "version-id": "19.0"}), ""
            raise AssertionError(f"Unexpected SSH cmd: {cmd}")

        def fake_http_get(url: str, **_kwargs):
            if url.endswith("/api/config"):
                return 200, {"version": "2026.12.4", "state": "RUNNING"}, None
            if url.endswith("/api/states"):
                return (
                    200,
                    [
                        {
                            "entity_id": "update.home_assistant_operating_system_update",
                            "state": "off",
                            "attributes": {
                                "friendly_name": "Home Assistant Operating System Update",
                                "installed_version": "19.0",
                                "latest_version": "19.0",
                            },
                        },
                    ],
                    None,
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch.object(homeassistant, "run_ssh", side_effect=fake_ssh),
            mock.patch.object(homeassistant, "http_get_json", side_effect=fake_http_get),
        ):
            res = homeassistant.check(target, ctx)

        self.assertEqual(res.status, "ok")
        self.assertFalse(res.reboot_required)
        self.assertFalse(res.details["host_reboot_pending"])
        self.assertEqual(res.current_version, "Core 2026.12.4 / OS 19.0")
        self.assertEqual(res.update_summary, "Up to date")

    def test_dry_run_shows_pve_vzdump_reboot_and_release_url(self) -> None:
        target, ctx = self._make_ctx_and_target()
        with mock.patch.object(homeassistant, "check", return_value=self._pending_os_check()):
            res = homeassistant.upgrade(target, ctx, apply=False)

        self.assertEqual(res.status, "dry_run")
        self.assertTrue(any("vzdump 100 -> 'local'" in n for n in res.notes))
        self.assertTrue(any("backup=true" in n for n in res.notes))
        self.assertTrue(any("hassio.host_reboot" in n for n in res.notes))
        self.assertTrue(any("releases/tag/19.0" in n for n in res.notes))

    def test_deferred_os_update_does_not_run_vzdump(self) -> None:
        target, ctx = self._make_ctx_and_target()
        with (
            mock.patch.object(homeassistant, "check", return_value=self._pending_os_check()),
            mock.patch.object(homeassistant, "run_ssh") as mock_ssh,
            mock.patch.object(homeassistant, "http_post_json") as mock_post,
        ):
            res = homeassistant.upgrade(target, ctx, apply=True, approve_reboot=False)

        self.assertEqual(res.status, "approval_required")
        mock_ssh.assert_not_called()
        mock_post.assert_not_called()

    def test_apply_runs_vzdump_install_host_reboot_and_verifies_booted_os(self) -> None:
        target, ctx = self._make_ctx_and_target()
        call_order: list[str] = []
        osinfo_calls = [0]

        def fake_ssh(ssh_target, cmd, **_kwargs):
            call_order.append(f"ssh:{ssh_target}:{cmd}")
            if "vzdump" in cmd:
                return 0, "INFO: Finished Backup of VM 100", ""
            if "get-osinfo" in cmd:
                osinfo_calls[0] += 1
                # First call right after update.install still shows 18.4; post-reboot shows 19.0
                ver = "18.4" if osinfo_calls[0] == 1 else "19.0"
                return 0, json.dumps({"id": "haos", "version-id": ver}), ""
            raise AssertionError(f"Unexpected SSH cmd: {cmd}")

        def fake_post(url, payload, **_kwargs):
            call_order.append(f"post:{url}:{payload}")
            return 200, [], None

        with (
            mock.patch.object(homeassistant, "check", return_value=self._pending_os_check()),
            mock.patch.object(homeassistant, "run_ssh", side_effect=fake_ssh),
            mock.patch.object(homeassistant, "http_post_json", side_effect=fake_post),
            mock.patch.object(homeassistant, "_wait_for_ha_api", return_value=(200, None)) as mock_wait,
        ):
            res = homeassistant.upgrade(target, ctx, apply=True, approve_reboot=True)

        self.assertEqual(res.status, "ok")
        self.assertEqual(res.reboot_action, "rebooted")
        self.assertEqual(res.backup_taken, "vzdump 100 -> local, HA update.install backup=true")
        self.assertEqual(res.smoke_test, "HA API OK (HTTP 200), booted OS 19.0")
        self.assertEqual(len(call_order), 5)
        self.assertIn("vzdump 100 --storage local --compress zstd --mode snapshot", call_order[0])
        self.assertIn("/api/services/update/install", call_order[1])
        self.assertIn("get-osinfo", call_order[2])
        self.assertIn("/api/services/hassio/host_reboot", call_order[3])
        self.assertIn("get-osinfo", call_order[4])
        self.assertTrue(mock_wait.call_args.kwargs.get("expect_down"))

    def test_apply_fails_when_booted_os_still_old_after_reboot(self) -> None:
        target, ctx = self._make_ctx_and_target()

        def fake_ssh(_ssh_target, cmd, **_kwargs):
            if "vzdump" in cmd:
                return 0, "INFO: Finished Backup of VM 100", ""
            if "get-osinfo" in cmd:
                return 0, json.dumps({"id": "haos", "version-id": "18.4"}), ""
            raise AssertionError(f"Unexpected SSH cmd: {cmd}")

        with (
            mock.patch.object(homeassistant, "check", return_value=self._pending_os_check()),
            mock.patch.object(homeassistant, "run_ssh", side_effect=fake_ssh),
            mock.patch.object(homeassistant, "http_post_json", return_value=(200, [], None)),
            mock.patch.object(homeassistant, "_wait_for_ha_api", return_value=(200, None)),
        ):
            res = homeassistant.upgrade(target, ctx, apply=True, approve_reboot=True)

        self.assertEqual(res.status, "error")
        self.assertEqual(res.reboot_action, "reboot_failed")
        self.assertTrue(any("still booted on OS 18.4 (expected 19.0)" in w for w in res.warnings))

    def test_apply_fails_when_host_reboot_service_returns_http_error(self) -> None:
        target, ctx = self._make_ctx_and_target()

        def fake_ssh(_ssh_target, cmd, **_kwargs):
            if "vzdump" in cmd:
                return 0, "INFO: Finished Backup of VM 100", ""
            if "get-osinfo" in cmd:
                return 0, json.dumps({"id": "haos", "version-id": "18.4"}), ""
            raise AssertionError(f"Unexpected SSH cmd: {cmd}")

        def fake_post(url, _payload, **_kwargs):
            if url.endswith("/update/install"):
                return 200, [], None
            if url.endswith("/hassio/host_reboot"):
                return 403, None, "HTTP 403: Forbidden"
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch.object(homeassistant, "check", return_value=self._pending_os_check()),
            mock.patch.object(homeassistant, "run_ssh", side_effect=fake_ssh),
            mock.patch.object(homeassistant, "http_post_json", side_effect=fake_post),
            mock.patch.object(homeassistant, "http_get_json", return_value=(200, {"message": "API running."}, None)),
        ):
            res = homeassistant.upgrade(target, ctx, apply=True, approve_reboot=True)

        self.assertEqual(res.status, "error")
        self.assertEqual(res.reboot_action, "reboot_failed")
        self.assertTrue(any("Failed to trigger HA host reboot" in w for w in res.warnings))

    def test_staged_reboot_only_dry_run_and_approval_gate(self) -> None:
        target, ctx = self._make_ctx_and_target()
        with (
            mock.patch.object(homeassistant, "check", return_value=self._staged_reboot_pending_check()),
            mock.patch.object(homeassistant, "run_ssh") as mock_ssh,
            mock.patch.object(homeassistant, "http_post_json") as mock_post,
        ):
            dry = homeassistant.upgrade(target, ctx, apply=False)
            gated = homeassistant.upgrade(target, ctx, apply=True, approve_reboot=False)

        self.assertEqual(dry.status, "dry_run")
        self.assertEqual(dry.reboot_action, "planned:approval_required")
        self.assertIn("OS 18.4 -> 19.0", dry.upgraded_summary)
        self.assertTrue(any("hassio.host_reboot" in n for n in dry.notes))

        self.assertEqual(gated.status, "approval_required")
        self.assertEqual(gated.reboot_action, "approval_required")
        mock_ssh.assert_not_called()
        mock_post.assert_not_called()

    def test_staged_reboot_only_apply_triggers_host_reboot_without_vzdump(self) -> None:
        target, ctx = self._make_ctx_and_target()
        posts: list[str] = []

        def fake_ssh(_ssh_target, cmd, **_kwargs):
            if "get-osinfo" in cmd:
                return 0, json.dumps({"id": "haos", "version-id": "19.0"}), ""
            raise AssertionError(f"Unexpected SSH cmd: {cmd}")

        def fake_post(url, _payload, **_kwargs):
            posts.append(url)
            # Simulate connection drop right as host shuts down
            return None, None, "Connection error: Remote end closed connection"

        with (
            mock.patch.object(homeassistant, "check", return_value=self._staged_reboot_pending_check()),
            mock.patch.object(homeassistant, "run_ssh", side_effect=fake_ssh),
            mock.patch.object(homeassistant, "http_post_json", side_effect=fake_post),
            mock.patch.object(homeassistant, "_wait_for_ha_api", return_value=(200, None)) as mock_wait,
        ):
            res = homeassistant.upgrade(target, ctx, apply=True, approve_reboot=True)

        self.assertEqual(res.status, "ok")
        self.assertEqual(res.reboot_action, "rebooted")
        self.assertIsNone(res.backup_taken)
        self.assertEqual(res.upgraded_summary, "Rebooted host to activate staged OS 19.0")
        self.assertEqual(res.smoke_test, "HA API OK (HTTP 200), booted OS 19.0")
        self.assertEqual(posts, ["https://homeassistant.jerabin:8123/api/services/hassio/host_reboot"])
        self.assertTrue(mock_wait.call_args.kwargs.get("expect_down"))

    def test_vzdump_failure_aborts_before_update_install(self) -> None:
        target, ctx = self._make_ctx_and_target()
        with (
            mock.patch.object(homeassistant, "check", return_value=self._pending_os_check()),
            mock.patch.object(homeassistant, "run_ssh", return_value=(1, "", "no space left on device")),
            mock.patch.object(homeassistant, "http_post_json") as mock_post,
        ):
            res = homeassistant.upgrade(target, ctx, apply=True, approve_reboot=True)

        self.assertEqual(res.status, "error")
        self.assertTrue(any("Pre-upgrade vzdump 100 failed" in w for w in res.warnings))
        mock_post.assert_not_called()

    def test_skip_backup_skips_vzdump_and_ha_backup(self) -> None:
        target, ctx = self._make_ctx_and_target()
        osinfo_calls = [0]

        def fake_ssh(_ssh_target, cmd, **_kwargs):
            if "get-osinfo" in cmd:
                osinfo_calls[0] += 1
                ver = "18.4" if osinfo_calls[0] == 1 else "19.0"
                return 0, json.dumps({"id": "haos", "version-id": ver}), ""
            raise AssertionError(f"Unexpected SSH cmd: {cmd}")

        with (
            mock.patch.object(homeassistant, "check", return_value=self._pending_os_check()),
            mock.patch.object(homeassistant, "run_ssh", side_effect=fake_ssh),
            mock.patch.object(homeassistant, "http_post_json", return_value=(200, [], None)) as mock_post,
            mock.patch.object(homeassistant, "_wait_for_ha_api", return_value=(200, None)),
        ):
            res = homeassistant.upgrade(target, ctx, apply=True, approve_reboot=True, skip_backup=True)

        self.assertEqual(res.status, "ok")
        self.assertIsNone(res.backup_taken)
        install_url, install_payload = mock_post.call_args_list[0][0]
        self.assertTrue(install_url.endswith("/api/services/update/install"))
        self.assertNotIn("backup", install_payload)

    def test_wait_for_ha_api_expect_down_waits_for_drop_then_recovery(self) -> None:
        responses = [
            (200, {}, None),  # still shutting down
            (None, None, "Connection refused"),  # down!
            (None, None, "Connection refused"),  # booting
            (200, {}, None),  # back up!
        ]
        with (
            mock.patch.object(homeassistant, "http_get_json", side_effect=responses) as mock_get,
            mock.patch.object(homeassistant.time, "sleep"),
        ):
            code, err = homeassistant._wait_for_ha_api(
                "https://ha.local:8123",
                {"Authorization": "Bearer x"},
                http_timeout=5,
                insecure_tls=True,
                initial_delay=1,
                max_wait=30,
                poll_interval=1,
                expect_down=True,
                down_wait=10,
            )

        self.assertEqual(code, 200)
        self.assertIsNone(err)
        self.assertEqual(mock_get.call_count, 4)


if __name__ == "__main__":
    unittest.main()
