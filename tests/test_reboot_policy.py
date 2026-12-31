from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from adapters.base import detect_reboot_needed, get_reboot_policy, resolve_reboot_decision  # noqa: E402
from adapters.qnap import _parse_mdstat  # noqa: E402


class RebootPolicyTests(unittest.TestCase):
    def test_default_and_invalid_policy_fall_back_to_ask(self) -> None:
        self.assertEqual(get_reboot_policy({}), "ask")
        self.assertEqual(get_reboot_policy({"reboot_policy": "invalid"}), "ask")
        self.assertEqual(get_reboot_policy({"reboot_policy": "IF_NEEDED"}), "if_needed")

    def test_detect_reboot_needed_triggers(self) -> None:
        needed, reasons = detect_reboot_needed(upgraded_packages=["vim", "tzdata", "curl"])
        self.assertFalse(needed)
        self.assertEqual(reasons, [])

        needed, reasons = detect_reboot_needed(upgraded_packages=["tzdata", "dbus-daemon", "libc6"])
        self.assertTrue(needed)
        self.assertTrue(any("dbus-daemon" in r and "libc6" in r for r in reasons))

        needed, _ = detect_reboot_needed(upgraded_packages=["proxmox-kernel-7.0.14-37-pve-signed"])
        self.assertTrue(needed)

        needed, _ = detect_reboot_needed(reboot_required_file=True)
        self.assertTrue(needed)

        needed, _ = detect_reboot_needed(needrestart_output="NEEDRESTART-KSTA: 3\n")
        self.assertTrue(needed)

    def test_resolve_reboot_decision_matrix(self) -> None:
        # ask
        self.assertEqual(
            resolve_reboot_decision(policy="ask", reboot_needed=False, changes_applied=True),
            "not_needed",
        )
        self.assertEqual(
            resolve_reboot_decision(policy="ask", reboot_needed=True, changes_applied=True, approve_reboot=False),
            "approval_required",
        )
        self.assertEqual(
            resolve_reboot_decision(policy="ask", reboot_needed=True, changes_applied=True, approve_reboot=True),
            "reboot",
        )

        # if_needed
        self.assertEqual(
            resolve_reboot_decision(policy="if_needed", reboot_needed=False, changes_applied=True),
            "not_needed",
        )
        self.assertEqual(
            resolve_reboot_decision(policy="if_needed", reboot_needed=True, changes_applied=True),
            "reboot",
        )

        # always
        self.assertEqual(
            resolve_reboot_decision(policy="always", reboot_needed=False, changes_applied=True),
            "reboot",
        )
        self.assertEqual(
            resolve_reboot_decision(policy="always", reboot_needed=False, changes_applied=False),
            "not_needed",
        )

        # never
        self.assertEqual(
            resolve_reboot_decision(policy="never", reboot_needed=True, changes_applied=True),
            "skipped_policy_never",
        )
        self.assertEqual(
            resolve_reboot_decision(policy="never", reboot_needed=False, changes_applied=True),
            "not_needed",
        )


class QnapMdstatTests(unittest.TestCase):
    def test_qnap_64_slot_system_arrays_are_healthy(self) -> None:
        sample = """
md1 : active raid1 sdb3[0]
      2920311616 blocks super 1.0 [1/1] [U]

md13 : active raid1 sdb4[0] sda4[64]
      458880 blocks super 1.0 [64/2] [UU______________________________________________________________]

md9 : active raid1 sdb1[0] sda1[64]
      530048 blocks super 1.0 [64/2] [UU______________________________________________________________]
"""
        healthy, warnings = _parse_mdstat(sample)
        self.assertEqual(warnings, [])
        self.assertEqual(healthy, ["md1", "md13", "md9"])

    def test_real_degraded_data_array_triggers_hard_stop(self) -> None:
        sample = """
md1 : active raid1 sda3[0]
      2920311616 blocks super 1.0 [2/1] [U_]
"""
        healthy, warnings = _parse_mdstat(sample)
        self.assertEqual(healthy, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("Degraded RAID array md1", warnings[0])


if __name__ == "__main__":
    unittest.main()
