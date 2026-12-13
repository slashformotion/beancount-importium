"""Config validation tests (importium.config)."""

from __future__ import annotations

import os
import tempfile
import unittest

from beancount.core import data

from importium.config import Config, ConfigError, DataSourceConfig


class _FakeImporter:
    """Implements the beangulp interface without subclassing anything."""

    def identify(self, filepath: str) -> bool:
        return False

    def extract(self, filepath: str, existing: data.Entries) -> data.Entries:
        return []


class _NotAnImporter:
    """No identify/extract — must be rejected."""


def _valid_config(
    *,
    journal: str | None = None,
    transactions_output: str | None = None,
    accounts_output: str | None = None,
    open_account_output_map: list[tuple[str, str]] | None = None,
    data_sources: tuple[DataSourceConfig, ...] | None = None,
    max_dup_days: int = 3,
) -> Config:
    """A Config over a real temp tree; keyword overrides replace fields."""
    tmp = tempfile.mkdtemp()
    journal_path = os.path.join(tmp, "journal.beancount")
    with open(journal_path, "w", encoding="utf-8"):
        pass
    return Config(
        journal=journal or journal_path,
        transactions_output=transactions_output or os.path.join(tmp, "out.beancount"),
        accounts_output=accounts_output or os.path.join(tmp, "accounts.beancount"),
        open_account_output_map=open_account_output_map or (),
        data_sources=data_sources or (),
        max_dup_days=max_dup_days,
    )


class ConfigValidationTest(unittest.TestCase):
    def test_valid_config_passes(self) -> None:
        config = _valid_config(
            open_account_output_map=[
                ("Assets:.*", os.path.join(tempfile.mkdtemp(), "a.beancount"))
            ],
            data_sources=(
                DataSourceConfig(
                    importer=_FakeImporter(),
                    account="Assets:Bourso:Checking",
                    directory=tempfile.mkdtemp(),
                ),
            ),
            max_dup_days=3,
        )
        # regexes are stored compiled
        assert config.open_account_output_map[0][0].pattern == "Assets:.*"

    def test_missing_journal_reported(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _valid_config(journal="/nonexistent/journal.beancount")
        assert "journal" in str(ctx.exception)

    def test_output_parent_must_exist(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _valid_config(transactions_output="/nonexistent/dir/out.beancount")
        assert "transactions_output" in str(ctx.exception)

    def test_output_must_not_be_a_directory(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _valid_config(transactions_output=tempfile.mkdtemp())
        assert "transactions_output" in str(ctx.exception)

    def test_invalid_regex_reported(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _valid_config(open_account_output_map=[("Assets:[", "/tmp/x.beancount")])
        assert "Assets:[" in str(ctx.exception)

    def test_invalid_account_name_reported(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _valid_config(
                data_sources=(
                    DataSourceConfig(
                        importer=_FakeImporter(),
                        account="NotABeancountAccount",
                        directory=tempfile.mkdtemp(),
                    ),
                )
            )
        assert "valid" in str(ctx.exception)

    def test_non_importer_reported(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _valid_config(
                data_sources=(
                    DataSourceConfig(
                        importer=_NotAnImporter(),  # ty: ignore[invalid-argument-type]
                        account="Assets:X",
                        directory=tempfile.mkdtemp(),
                    ),
                )
            )
        assert "beangulp importer interface" in str(ctx.exception)

    def test_missing_source_directory_reported(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _valid_config(
                data_sources=(
                    DataSourceConfig(
                        importer=_FakeImporter(),
                        account="Assets:X",
                        directory="/nonexistent/inbox",
                    ),
                )
            )
        assert "/nonexistent/inbox" in str(ctx.exception)

    def test_negative_max_dup_days_reported(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _valid_config(max_dup_days=-1)
        assert "max_dup_days" in str(ctx.exception)

    def test_all_errors_reported_at_once(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _valid_config(
                journal="/no/journal.beancount",
                open_account_output_map=[("Expenses:[", "/tmp/x.beancount")],
                max_dup_days=-2,
            )
        message = str(ctx.exception)
        assert "journal" in message
        assert "Expenses:[" in message
        assert "max_dup_days" in message

    def test_config_is_immutable(self) -> None:
        config = _valid_config()
        with self.assertRaises(AttributeError):
            config.journal = "/other.beancount"  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
