"""Configuration for my-tui.

``Config`` is the single object handed to :func:`importium.cli.run_import`.
It is built once, validated eagerly, and never modified afterwards:

- every referenced file must exist (or be creatable, for outputs);
- every regex in ``open_account_output_map`` must compile (patterns are
  stored compiled);
- every data source must be a beangulp importer with a valid beancount
  account name and an existing directory.

Invalid configuration raises :class:`ConfigError` listing **all** problems
at once, before any file is read or written.

Sources are configured in the root launcher script (``mytui.py``),
mirroring ``autoimport.py``: one :class:`DataSourceConfig` per importer,
with the same fields as beancount-import's ``data_sources`` entries.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast

from beancount.core import account as account_mod

from importium.sources.generic_importer import BeangulpImporter


class ConfigError(ValueError):
    """A Config failed validation; the message lists every problem found."""


@dataclass(frozen=True)
class DataSourceConfig:
    """One data source: a beangulp importer, the account its entries are
    credited to, and the directory it scans (same shape as beancount-import's
    ``data_sources`` entries)."""

    importer: BeangulpImporter
    account: str
    directory: str

    def validation_errors(self) -> list[str]:
        """Everything wrong with this source (empty when valid). Pure."""
        errors: list[str] = []
        if not isinstance(self.importer, BeangulpImporter):
            errors.append(
                f"data source for {self.account!r}: importer"
                f" {type(self.importer).__name__!r} does not implement the"
                " beangulp importer interface (identify + extract)"
            )
        if not account_mod.is_valid(self.account):
            errors.append(
                f"data source account {self.account!r} is not a valid"
                " beancount account name"
            )
        if not os.path.isdir(self.directory):
            errors.append(
                f"data source for {self.account!r}: directory"
                f" {self.directory!r} does not exist"
            )
        return errors


def _compile_rules(
    rules: Sequence[tuple[str, str]],
) -> tuple[tuple[tuple[re.Pattern[str], str], ...], list[str]]:
    """Compile ``(regex, filename)`` pairs; returns (compiled, errors)."""
    compiled: list[tuple[re.Pattern[str], str]] = []
    errors: list[str] = []
    for pattern, filename in rules:
        try:
            compiled.append((re.compile(pattern), filename))
        except re.error as error:
            errors.append(
                f"open_account_output_map: invalid regex {pattern!r}: {error}"
            )
    return tuple(compiled), errors


def _readable_file_errors(label: str, path: str) -> list[str]:
    """Errors for a file that must already exist (the journal). Pure."""
    if os.path.isfile(path):
        return []
    return [f"{label}: file {path!r} does not exist"]


def _writable_file_errors(label: str, path: str) -> list[str]:
    """Errors for an append-target file: it may not exist yet, but its
    parent directory must, and it must not be a directory itself. Pure."""
    directory = os.path.dirname(path) or "."
    if not os.path.isdir(directory):
        return [f"{label}: directory {directory!r} does not exist"]
    if os.path.isdir(path):
        return [f"{label}: {path!r} is a directory"]
    return []


class Config:
    """Validated, immutable my-tui configuration.

    Construct with keyword arguments; ``ConfigError`` lists every problem
    found. Attributes are the normalized form the rest of the code
    consumes: compiled regex patterns, ``DataSourceConfig`` tuples.
    """

    journal: str
    transactions_output: str
    accounts_output: str
    #: compiled regex → filename rules for Open directives, first match wins
    open_account_output_map: tuple[tuple[re.Pattern[str], str], ...]
    #: convenience fallback when the map above is empty: Open directives go
    #: to ``<accounts_directory>/<type>.beancount``.
    accounts_directory: str | None
    data_sources: tuple[DataSourceConfig, ...]
    #: max days between a candidate's date and a journal transaction's date
    #: for the duplicate heuristic
    max_dup_days: int

    def __init__(
        self,
        *,
        journal: str,
        transactions_output: str,
        accounts_output: str,
        open_account_output_map: Sequence[tuple[str, str]] = (),
        accounts_directory: str | None = None,
        data_sources: Sequence[DataSourceConfig] = (),
        max_dup_days: int = 3,
    ) -> None:
        rules, errors = _compile_rules(open_account_output_map)
        errors.extend(_readable_file_errors("journal", journal))
        errors.extend(_writable_file_errors("transactions_output", transactions_output))
        errors.extend(_writable_file_errors("accounts_output", accounts_output))
        for pattern, filename in rules:
            errors.extend(
                _writable_file_errors(
                    f"open_account_output_map {pattern.pattern!r}", filename
                )
            )
        if accounts_directory is not None and not os.path.isdir(accounts_directory):
            errors.append(f"accounts_directory {accounts_directory!r} does not exist")
        for source in data_sources:
            errors.extend(source.validation_errors())
        if max_dup_days < 0:
            errors.append(f"max_dup_days {max_dup_days} must be >= 0")
        if errors:
            raise ConfigError("invalid configuration:\n" + "\n".join(errors))
        self.journal = journal
        self.transactions_output = transactions_output
        self.accounts_output = accounts_output
        self.open_account_output_map = rules
        self.accounts_directory = accounts_directory
        self.data_sources = tuple(data_sources)
        self.max_dup_days = max_dup_days
        self._initialized = True

    def __setattr__(self, name: str, value: object) -> None:
        if getattr(self, "_initialized", False):
            raise AttributeError("Config is immutable")
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Config is immutable")


def data_source_from_spec(spec: dict[str, object]) -> DataSourceConfig:
    """Adapt a raw spec dict (``importer``/``account``/``directory`` keys)
    into a DataSourceConfig.

    Missing or malformed values are kept as-is for Config validation to
    report (no KeyError); unknown keys (e.g. ``module``) are ignored.
    """
    return DataSourceConfig(
        importer=cast(BeangulpImporter, spec.get("importer")),
        account=str(spec.get("account", "")),
        directory=str(spec.get("directory", "")),
    )
