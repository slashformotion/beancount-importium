"""Test-bed launcher: run the app against the example ledger.

Run with ``just testbed`` (from the repo root). Appended entries land in
``existing_ledger/state/`` (committed, included by the ledger) —
``just testbed-reset`` wipes them back to empty for a clean round. The
ledger itself is never modified by the app.
"""

from __future__ import annotations

from pathlib import Path

from importium.cli import run_import
from importium.config import Config, DataSourceConfig
from testbed.demo_importer import DemoImporter

here = Path(__file__).parent


def make_config() -> Config:
    """The test-bed Config"""
    return Config(
        journal=str(here / "existing_ledger" / "ledger.beancount"),
        transactions_output=str(
            here / "existing_ledger" / "state" / "tx_import.beancount"
        ),
        accounts_output=str(here / "existing_ledger" / "state" / "accounts.beancount"),
        open_account_output_map=[
            (
                f"{top}:.*",
                str(here / "existing_ledger" / "state" / f"{top.lower()}.beancount"),
            )
            for top in ("Assets", "Expenses", "Income", "Liabilities", "Equity")
        ],
        data_sources=[
            DataSourceConfig(
                importer=DemoImporter("Assets:US:BofA:Checking", currency="USD"),
                account="Assets:US:BofA:Checking",
                directory=str(here / "existing_ledger" / "inbox"),
            )
        ],
    )


if __name__ == "__main__":
    raise SystemExit(run_import(make_config()))
