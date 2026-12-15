"""Run offline queue fixtures with a local reservation ledger stub."""
import json
import os
from pathlib import Path
import runpy
import sys
from types import ModuleType


def install_ledger():
    module = ModuleType("dark_factory.budgets")

    def foreign_reservations(group, cwd):
        if not (path := os.environ.get("FIXTURE_HOLDS")):
            return {}
        records = json.loads(Path(path).read_text())
        totals = {}
        for owner, resources in records.items():
            if owner != group:
                for key, amount in resources.items():
                    totals[key] = totals.get(key, 0) + amount
        return totals

    module.foreign_reservations = foreign_reservations
    sys.modules[module.__name__] = module


if __name__ == "__main__":
    install_ledger()
    del sys.argv[0]
    runpy.run_path(sys.argv[0], run_name="__main__")
