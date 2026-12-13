"""Smoke tests for the test-bed (demo importer + launcher config)."""

from __future__ import annotations

import unittest

from beancount.core import data

from importium.config import Config
from testbed.demo_importer import DemoImporter
from testbed.launcher import make_config

INBOX_A = "testbed/existing_ledger/inbox/statement-a.tx.csv"


class TestBedTest(unittest.TestCase):
    def test_config_validates(self) -> None:
        config = make_config()
        self.assertIsInstance(config, Config)
        self.assertEqual(len(config.data_sources), 1)
        self.assertEqual(config.data_sources[0].account, "Assets:US:BofA:Checking")

    def test_demo_importer_extracts(self) -> None:
        importer = DemoImporter("Assets:US:BofA:Checking", currency="USD")
        self.assertTrue(importer.identify(INBOX_A))
        self.assertFalse(importer.identify("testbed/existing_ledger/ledger.beancount"))
        entries = importer.extract(INBOX_A, [])
        self.assertEqual(len(entries), 8)
        # The 4-column directive rows: balance first, then note and open.
        self.assertIsInstance(entries[0], data.Balance)
        self.assertIsInstance(entries[6], data.Note)
        self.assertIsInstance(entries[7], data.Open)
        first = entries[1]
        assert isinstance(first, data.Transaction)
        self.assertEqual(first.payee, "BANK FEES")
        self.assertEqual(first.postings[0].account, "Assets:US:BofA:Checking")
        units = first.postings[0].units
        assert units is not None
        self.assertEqual(str(units.number), "-4.00")
        self.assertEqual(units.currency, "USD")


if __name__ == "__main__":
    unittest.main()
