"""A trivial beangulp-style importer for the test-bed (not production).

Reads demo ``*.tx.csv`` statements — lines of ``date,description,amount``
(amount signed from the payment account's perspective) — and emits
single-posting transactions; the source adds the ``Expenses:FIXME``
posting for the residual, which is what the review loop asks you to name.

An optional 4th column selects the directive kind (absent ⇒ transaction):
``date,account,amount,balance`` → a ``Balance`` directive,
``date,account,text,note``     → a ``Note`` directive,
``date,account,currency,open`` → an ``Open`` directive.
"""

from __future__ import annotations

import datetime
import os

from beancount.core import amount, data, flags


class DemoImporter:
    """Structural beangulp importer (identify + extract) for demo CSVs."""

    def __init__(self, account: str, currency: str = "EUR") -> None:
        self.account = account
        self.currency = currency

    def identify(self, filepath: str) -> bool:
        return filepath.endswith(".tx.csv")

    def extract(self, filepath: str, existing: data.Entries) -> data.Entries:
        entries: data.Entries = []
        with open(filepath, encoding="utf-8") as statement:
            for lineno, line in enumerate(statement, start=1):
                line = line.strip()
                if not line:
                    continue
                fields = line.split(",", maxsplit=3)
                if len(fields) == 4:
                    entries.append(self._directive(filepath, lineno, *fields))
                else:
                    date_text, description, amount_text = fields
                    entries.append(
                        self._transaction(
                            filepath, lineno, date_text, description, amount_text
                        )
                    )
        return entries

    def _transaction(
        self,
        filepath: str,
        lineno: int,
        date_text: str,
        description: str,
        amount_text: str,
    ) -> data.Transaction:
        return data.Transaction(
            meta={
                "filename": filepath,
                "lineno": lineno,
                "source": os.path.basename(filepath),
            },
            date=datetime.date.fromisoformat(date_text),
            flag=flags.FLAG_OKAY,
            payee=description,
            narration="",
            tags=frozenset(),
            links=frozenset(),
            postings=[
                data.Posting(
                    self.account,
                    amount.Amount(data.Decimal(amount_text), self.currency),
                    None,
                    None,
                    None,
                    {},
                )
            ],
        )

    def _directive(
        self,
        filepath: str,
        lineno: int,
        date_text: str,
        account: str,
        detail: str,
        kind: str,
    ) -> data.Directive:
        """Emit the non-transaction directive the 4-column row describes."""
        meta = {
            "filename": filepath,
            "lineno": lineno,
            "source": os.path.basename(filepath),
        }
        date = datetime.date.fromisoformat(date_text)
        if kind == "balance":
            return data.Balance(
                meta,
                date,
                account,
                amount.Amount(data.Decimal(detail), self.currency),
                None,
                None,
            )
        if kind == "note":
            return data.Note(meta, date, account, detail, frozenset(), frozenset())
        if kind == "open":
            return data.Open(meta, date, account, detail.split(), None)
        raise ValueError(f"{filepath}:{lineno}: unknown directive kind {kind!r}")
