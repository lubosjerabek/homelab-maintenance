"""Pluggable homelab maintenance adapters.

Any module placed in this package exposing:
    def check(target: dict, ctx: AdapterContext, check_updates: bool = False) -> CheckResult
is auto-discovered by scripts/homelab.py when referenced as `type = "<module_name>"`
in inventory.toml.
"""
