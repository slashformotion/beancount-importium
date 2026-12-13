"""Simple duplicate detection between extracted candidates and the journal.

Pure functions only. The heuristic: a candidate is a likely duplicate of a
journal transaction when the journal transaction already has a posting to the
same account, with the same weight (units), within ``max_days`` of the
candidate's date.
"""

from __future__ import annotations

from dataclasses import dataclass

from beancount.core import data
from beancount.core.amount import Amount


@dataclass(frozen=True)
class DuplicateWarning:
    candidate: data.Transaction
    journal_transaction: data.Transaction
    reason: str

    def describe(self) -> str:
        journal = self.journal_transaction
        return (
            f"same {self.reason} as journal transaction "
            f"{journal.date} {journal.narration!r}"
        )


def _posting_weight(posting: data.Posting) -> Amount | None:
    """Units, or cost-weighted units when cost is present."""
    units = posting.units
    if units is None or units.number is None:
        return None
    cost = posting.cost
    if isinstance(cost, data.Cost) and cost.number is not None:
        return Amount(units.number * cost.number, cost.currency or units.currency)
    return units


def _same_amount(a: Amount, b: Amount) -> bool:
    return a.currency == b.currency and a.number == b.number


def find_duplicates(
    candidate: data.Transaction,
    journal_transactions: list[data.Transaction],
    account: str,
    max_days: int = 3,
) -> list[DuplicateWarning]:
    """Journal transactions that likely already record ``candidate``.

    ``account`` is the imported account the candidate belongs to.
    """
    warnings: list[DuplicateWarning] = []
    candidate_amounts = [
        weight
        for posting in candidate.postings
        if (weight := _posting_weight(posting)) is not None
        and posting.account == account
    ]
    for journal_transaction in journal_transactions:
        if abs((journal_transaction.date - candidate.date).days) > max_days:
            continue
        for posting in journal_transaction.postings:
            if posting.account != account:
                continue
            weight = _posting_weight(posting)
            if weight is None:
                continue
            if any(_same_amount(weight, c) for c in candidate_amounts):
                warnings.append(
                    DuplicateWarning(
                        candidate=candidate,
                        journal_transaction=journal_transaction,
                        reason="amount",
                    )
                )
                break
    return warnings
