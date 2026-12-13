"""Unit tests for the account predictor (port of beancount-import's NN)."""

from __future__ import annotations

import datetime
import unittest
from decimal import Decimal

from beancount.core import amount, data, flags

from importium.engine.predict import make_predictor

SOURCE = "Assets:Bourso:Checking"
FOOD = "Expenses:Personal:Food:Restaurants"
GROCERIES = "Expenses:Personal:Groceries"


def _journal_tx(
    payee: str,
    source: str,
    target: str,
    days_ago: int = 30,
    source_amount: str = "-17.85",
    meta: dict[str, object] | None = None,
) -> data.Transaction:
    """A two-posting journal transaction, ``days_ago`` before 2026-12-01."""
    today = datetime.date(2026, 12, 1)
    return data.Transaction(
        meta=meta or {},
        date=today - datetime.timedelta(days=days_ago),
        flag=flags.FLAG_OKAY,
        payee=payee,
        narration="",
        tags=frozenset(),
        links=frozenset(),
        postings=[
            data.Posting(
                source,
                amount.Amount(Decimal(source_amount), "EUR"),
                None,
                None,
                None,
                {},
            ),
            data.Posting(
                target,
                amount.Amount(Decimal(source_amount).copy_negate(), "EUR"),
                None,
                None,
                None,
                {},
            ),
        ],
    )


def _candidate(
    payee: str, source: str = SOURCE, source_amount: str = "-4.50"
) -> data.Transaction:
    """A candidate like the importers produce: source + FIXME residual."""
    units = Decimal(source_amount)
    return data.Transaction(
        meta={},
        date=datetime.date(2026, 12, 1),
        flag=flags.FLAG_OKAY,
        payee=payee,
        narration="",
        tags=frozenset(),
        links=frozenset(),
        postings=[
            data.Posting(source, amount.Amount(units, "EUR"), None, None, None, {}),
            data.Posting(
                "Expenses:FIXME",
                amount.Amount(units.copy_negate(), "EUR"),
                None,
                None,
                None,
                {},
            ),
        ],
    )


class PredictTest(unittest.TestCase):
    def test_same_merchant_predicted(self) -> None:
        """Different dates/amounts/card numbers, same merchant → predicted."""
        predictor = make_predictor(
            [
                _journal_tx("CARTE 28/10/26 QUICK BEAULIEU CB*5152", SOURCE, FOOD),
                _journal_tx("CARTE 29/10 SAS NPEV DISTRIB NANTES", SOURCE, GROCERIES),
            ]
        )
        predicted = predictor(_candidate("CARTE 30/11 QUICK BEAULIEU CB*1234"), SOURCE)
        # the second merchant still gets a tiny vote ('carte' overlaps), so
        # the prediction is a ranking: the right merchant must be first
        self.assertEqual(predicted[0][0], FOOD)
        self.assertGreater(predicted[0][1], 0)
        self.assertLessEqual(predicted[0][1], 1)

    def test_digit_run_identifies_counterparty(self) -> None:
        """Short digit runs are kept: the card ref disambiguates merchants."""
        predictor = make_predictor(
            [
                _journal_tx("PAIEMENT CARTE REF 1111", SOURCE, FOOD),
                _journal_tx("PAIEMENT CARTE REF 2222", SOURCE, GROCERIES),
            ]
        )
        predicted = predictor(_candidate("PAIEMENT CARTE REF 2222"), SOURCE)
        self.assertEqual(predicted[0][0], GROCERIES)

    def test_cardholder_prefix_stripped(self) -> None:
        """AMEX-style cardholder prefixes don't swamp merchant identity."""
        predictor = make_predictor(
            [
                _journal_tx("JANE DOE-1234-xA1B2C3D4 CORNER MARKET", SOURCE, FOOD),
            ]
        )
        predicted = predictor(
            _candidate("JANE DOE-9999-xDEADBEEF CORNER MARKET"), SOURCE
        )
        self.assertEqual([account for account, _ in predicted], [FOOD])

    def test_recency_breaks_ties(self) -> None:
        """Same merchant booked to two accounts: the recent choice wins."""
        predictor = make_predictor(
            [
                _journal_tx("NETFLIX", SOURCE, GROCERIES, days_ago=720),
                _journal_tx("NETFLIX", SOURCE, FOOD, days_ago=30),
            ]
        )
        predicted = predictor(_candidate("NETFLIX"), SOURCE)
        self.assertEqual([account for account, _ in predicted], [FOOD, GROCERIES])

    def test_no_text_overlap_still_votes(self) -> None:
        """Structural features (source account, amount bucket) always give
        the nearest neighbor a nonzero similarity, as in the web app — the
        vote then reflects whatever history exists, not just text matches."""
        predictor = make_predictor([_journal_tx("VIR SEPA OPENROUTER", SOURCE, FOOD)])
        predicted = predictor(_candidate("TOTALLY DIFFERENT MERCHANT"), SOURCE)
        self.assertEqual([account for account, _ in predicted], [FOOD])

    def test_empty_journal_no_prediction(self) -> None:
        predictor = make_predictor([])
        predicted = predictor(_candidate("ANY MERCHANT"), SOURCE)
        self.assertEqual(predicted, ())

    def test_fixme_never_predicted(self) -> None:
        """FIXME sides of history and the candidate's exclusion are honored."""
        predictor = make_predictor(
            [
                _journal_tx("QUICK BEAULIEU", SOURCE, "Expenses:FIXME"),
                _journal_tx("QUICK BEAULIEU", SOURCE, FOOD, days_ago=60),
            ]
        )
        predicted = predictor(_candidate("QUICK BEAULIEU"), SOURCE)
        self.assertEqual([account for account, _ in predicted], [FOOD])

    def test_learn_folds_accepted_transaction(self) -> None:
        """`learn` makes a newly accepted transaction predictable at once."""
        predictor = make_predictor(
            [_journal_tx("VIR SEPA OPENROUTER", SOURCE, FOOD, days_ago=10)]
        )
        # simulate the user having named the FIXME posting, then accepted
        accepted = _candidate("QUICK BEAULIEU", source_amount="-23.00")
        accepted = accepted._replace(
            postings=[
                accepted.postings[0],
                accepted.postings[1]._replace(account=GROCERIES),
            ]
        )
        predictor.learn(accepted)
        predicted = predictor(_candidate("QUICK BEAULIEU"), SOURCE)
        self.assertEqual(predicted[0][0], GROCERIES)

    def test_learn_skips_fixme_remaining(self) -> None:
        """An accepted transaction that kept its FIXME teaches nothing."""
        predictor = make_predictor([])
        predictor.learn(_candidate("QUICK BEAULIEU"))
        self.assertEqual(len(predictor), 0)

    def test_learn_is_incremental_and_deduped(self) -> None:
        """Each learn adds examples; re-learning the same entry adds none."""
        predictor = make_predictor([])
        accepted = _candidate("QUICK BEAULIEU", source_amount="-23.00")
        accepted = accepted._replace(
            postings=[
                accepted.postings[0],
                accepted.postings[1]._replace(account=GROCERIES),
            ]
        )
        predictor.learn(accepted)
        self.assertEqual(len(predictor), 2)
        predictor.learn(accepted)  # same entry folded again: no duplicates
        self.assertEqual(len(predictor), 2)

    def test_multi_posting_transactions_skipped(self) -> None:
        """Only two-known-posting transactions train the predictor."""
        entry = data.Transaction(
            meta={},
            date=datetime.date(2026, 11, 1),
            flag=flags.FLAG_OKAY,
            payee="QUICK BEAULIEU",
            narration="",
            tags=frozenset(),
            links=frozenset(),
            postings=[
                data.Posting(
                    SOURCE, amount.Amount(Decimal(-9), "EUR"), None, None, None, {}
                ),
                data.Posting(
                    FOOD, amount.Amount(Decimal(5), "EUR"), None, None, None, {}
                ),
                data.Posting(
                    GROCERIES, amount.Amount(Decimal(4), "EUR"), None, None, None, {}
                ),
            ],
        )
        predictor = make_predictor([entry])
        predicted = predictor(_candidate("QUICK BEAULIEU"), SOURCE)
        self.assertEqual(predicted, ())


if __name__ == "__main__":
    unittest.main()
