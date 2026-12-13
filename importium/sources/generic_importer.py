"""Adapts a beangulp importer into a Source.

Scans ``directory`` for files the importer identifies, extracts their entries,
and returns one ``ImportResult`` per file. No metadata round-tripping: repeat
runs simply re-propose what is still in the directory, and the duplicate check
against the journal flags already-imported transactions.
"""

import datetime
import os
from collections.abc import Sequence
from typing import Protocol, cast, runtime_checkable

from beancount.core import data

from importium.sources.base import SourceResults
from importium.sources.import_result import ImportResult


@runtime_checkable
class BeangulpImporter(Protocol):
    """Structural type for the beangulp importers we wrap (parameter names
    match beangulp's ``Importer`` so subclasses check)."""

    def identify(self, filepath: str) -> bool: ...

    def extract(self, filepath: str, existing: data.Entries) -> data.Entries: ...


class GenericImporterSource:
    """Wraps one beangulp importer + account + directory."""

    def __init__(
        self, importer: BeangulpImporter, account: str, directory: str
    ) -> None:
        self.importer = importer
        self.account = account
        self.directory = directory

    @property
    def name(self) -> str:
        return f"{type(self.importer).__module__}.{type(self.importer).__name__}"

    def extract_all(self) -> SourceResults:
        results = SourceResults()
        for filename in self._files():
            try:
                entries = list(self.importer.extract(filename, []))
            except Exception as error:  # noqa: BLE001  one bad file must not stop the run
                results.add_error(f"{filename}: {type(error).__name__}: {error}")
                continue
            balanced = [balance_transaction(entry) for entry in entries]
            results.add_pending(
                ImportResult(
                    date=_min_date(balanced),
                    entries=balanced,
                    filename=filename,
                    source_name=self.name,
                    account=self.account,
                )
            )
        return results

    def _files(self) -> list[str]:
        """All files under ``directory`` (recursively) the importer identifies."""
        found: list[str] = []
        for root, _dirs, filenames in os.walk(self.directory):
            for filename in sorted(filenames):
                path = os.path.join(root, filename)
                if self.importer.identify(path):
                    found.append(path)
        return found


def _min_date(entries: Sequence[data.Directive]) -> datetime.date | None:
    dates = [entry.date for entry in entries if entry.date is not None]
    return min(dates) if dates else None


FIXME_ACCOUNT = "Expenses:FIXME"
ZERO = data.Decimal("0")


def balance_transaction(transaction: data.Directive) -> data.Directive:
    """Append an ``Expenses:FIXME`` posting for any per-currency residual.

    Pure. This mirrors ``generic_importer_source.balance_amounts``: the
    importers emit single-posting transactions; the unknown residual posting
    is what the interactive loop asks the user to name. Non-transaction
    entries (e.g. statement ``Balance`` directives) pass through unchanged.
    """
    if not isinstance(transaction, data.Transaction):
        return transaction
    residuals: dict[str, data.Decimal] = {}
    for posting in transaction.postings:
        units = posting.units
        if units is None or units.number is None:
            continue
        residuals[units.currency] = residuals.get(units.currency, ZERO) + units.number
    new_postings = list(transaction.postings)
    for currency, residual in sorted(residuals.items()):
        if residual == ZERO:
            continue
        new_postings.append(
            data.Posting(
                account=FIXME_ACCOUNT,
                units=data.Amount(_quantize(-residual), currency),
                cost=None,
                price=None,
                flag=None,
                meta={},
            )
        )
    return transaction._replace(postings=new_postings)


def _quantize(number: data.Decimal) -> data.Decimal:
    return number.quantize(data.Decimal("0.01"))


def load(spec: dict[str, object]) -> GenericImporterSource:
    return GenericImporterSource(
        importer=cast(BeangulpImporter, spec["importer"]),
        account=str(spec["account"]),
        directory=str(spec["directory"]),
    )
