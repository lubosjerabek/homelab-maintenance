from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import homelab  # noqa: E402
from adapters import adguard, homeassistant, pve  # noqa: E402
from adapters.base import AdapterContext  # noqa: E402


class ReleaseUrlSurfacingTests(unittest.TestCase):
    def test_homeassistant_surfaces_release_url_in_markdown_notes(self) -> None:
        target = {
            "id": "haos",
            "name": "Home Assistant OS",
            "type": "homeassistant",
            "url": "http://192.168.1.50:8123",
            "token_env": "HA_TOKEN",
        }
        ctx = AdapterContext(targets_by_id={"haos": target}, env={"HA_TOKEN": "test-token"})
        release_url = "https://github.com/home-assistant/operating-system/releases/tag/19.0"

        def fake_http_get(url: str, **_kwargs):
            if url.endswith("/api/config"):
                return 200, {"version": "2026.12.4", "state": "RUNNING"}, None
            if url.endswith("/api/states"):
                return (
                    200,
                    [
                        {
                            "entity_id": "update.home_assistant_operating_system_update",
                            "state": "on",
                            "attributes": {
                                "friendly_name": "Home Assistant Operating System Update",
                                "installed_version": "18.4",
                                "latest_version": "19.0",
                                "release_url": release_url,
                            },
                        },
                        {
                            "entity_id": "update.some_addon_update",
                            "state": "on",
                            "attributes": {
                                "friendly_name": "Some Add-on",
                                "installed_version": "1.0",
                                "latest_version": "1.1",
                                "release_url": None,
                            },
                        },
                    ],
                    None,
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(homeassistant, "http_get_json", side_effect=fake_http_get):
            res = homeassistant.check(target, ctx, check_updates=True)

        self.assertEqual(res.status, "updates_available")
        self.assertTrue(any(release_url in n for n in res.notes))
        self.assertTrue(any("Pending update: Some Add-on (1.0 -> 1.1)" == n for n in res.notes))
        md = homelab.render_markdown([res], {"haos": target})
        self.assertIn(release_url, md)

    def test_adguard_surfaces_github_release_url_when_update_available(self) -> None:
        target = {
            "id": "adguard",
            "name": "AdGuard Home",
            "type": "adguard",
            "ssh_target": "root@192.168.1.102",
        }
        ctx = AdapterContext(targets_by_id={"adguard": target}, env={})
        fake_stdout = "\n".join(
            [
                "=== AGH_VERSION ===",
                "AdGuard Home, version v0.107.55",
                "=== AGH_SERVICE ===",
                "active",
                "PROC=running",
                "=== OS ===",
                'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"',
                "=== DISK ===",
                "Filesystem Size Used Avail Use% Mounted on",
                "/dev/sda1 10G 5G 5G 50% /",
                "=== PKG ===",
                "PKG_MGR=apt",
                "0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.",
            ]
        )
        gh_url = "https://github.com/AdguardTeam/AdGuardHome/releases/tag/v0.107.56"

        with (
            mock.patch.object(adguard, "run_ssh", return_value=(0, fake_stdout, "")),
            mock.patch.object(
                adguard,
                "http_get_json",
                return_value=(200, {"tag_name": "v0.107.56", "html_url": gh_url}, None),
            ),
        ):
            res = adguard.check(target, ctx, check_updates=True)

        self.assertEqual(res.status, "updates_available")
        self.assertTrue(any(gh_url in n for n in res.notes))
        self.assertEqual(res.details["pending_updates"][0]["release_url"], gh_url)
        md = homelab.render_markdown([res], {"adguard": target})
        self.assertIn(gh_url, md)

    def test_pve_surfaces_roadmap_url_only_for_core_pve_updates(self) -> None:
        target = {
            "id": "pve-main",
            "name": "Proxmox VE",
            "type": "pve",
            "ssh_target": "root@192.168.1.101",
        }
        ctx = AdapterContext(targets_by_id={"pve-main": target}, env={})
        base_sections = "\n".join(
            [
                "=== PVE_VERSION ===",
                "proxmox-ve: 9.3.0 (running kernel: 7.0.14-37-pve)",
                "pve-manager: 9.3.1 (running version: 9.3.1/abc)",
                "=== OS_RELEASE ===",
                'DEBIAN_VERSION_FULL="13.8"',
                "=== KERNEL ===",
                "7.0.14-37-pve",
                "REBOOT_REQUIRED=no",
                "=== DISK ===",
                "Filesystem Size Used Avail Use% Mounted on",
                "/dev/sda1 100G 20G 80G 20% /",
                "=== GUESTS ===",
                "=== KERNELS_INSTALLED ===",
                "proxmox-kernel-7.0.14-37-pve",
            ]
        )

        # Case 1: Core PVE / kernel update present -> roadmap URL surfaced
        with_core_update = base_sections + "\n" + "\n".join(
            [
                "=== APT_SIM ===",
                "Inst pve-manager [9.3.1] (9.3.2 Proxmox)",
                "Inst proxmox-kernel-7.0.14-38-pve (7.0.14-38 Proxmox)",
                "1 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.",
            ]
        )
        with mock.patch.object(pve, "run_ssh", return_value=(0, with_core_update, "")):
            res_core = pve.check(target, ctx, check_updates=True)
        self.assertIn("https://pve.proxmox.com/wiki/Roadmap", homelab.render_markdown([res_core], {"pve-main": target}))
        self.assertEqual(res_core.details.get("release_urls"), ["https://pve.proxmox.com/wiki/Roadmap"])

        # Case 2: Up to date -> no roadmap URL noise
        up_to_date = base_sections + "\n" + "\n".join(
            [
                "=== APT_SIM ===",
                "0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.",
            ]
        )
        with mock.patch.object(pve, "run_ssh", return_value=(0, up_to_date, "")):
            res_clean = pve.check(target, ctx, check_updates=True)
        self.assertNotIn("Roadmap", homelab.render_markdown([res_clean], {"pve-main": target}))


if __name__ == "__main__":
    unittest.main()
