"""Unit tests for the reconciler's prediction pre-fill."""

from __future__ import annotations

import datetime
import os
import tempfile
import unittest
from decimal import Decimal

from beancount.core import amount, data, flags

from importium.config import Config
from importium.engine.journal import LoadedJournal
from importium.engine.predict import make_predictor
from importium.engine.reconciler import directives_to_stage, reconcile
from importium.sources.base import SourceResults
from importium.sources.import_result import ImportResult

SOURCE = "Assets:Bourso:Checking"
FOOD = "Expenses:Personal:Food:Restaurants"
FIXME = "Expenses:FIXME"


def _journal_tx(payee: str, source: str, target: str) -> data.Transaction:
    return data.Transaction(
        meta={},
        date=datetime.date(2026, 11, 1),
        flag=flags.FLAG_OKAY,
        payee=payee,
        narration="",
        tags=frozenset(),
        links=frozenset(),
        postings=[
            data.Posting(
                source, amount.Amount(Decimal("-4.50"), "EUR"), None, None, None, {}
            ),
            data.Posting(
                target, amount.Amount(Decimal("4.50"), "EUR"), None, None, None, {}
            ),
        ],
    )


def _candidate_tx(payee: str, fixme_accounts: list[str]) -> data.Transaction:
    postings = [
        data.Posting(
            SOURCE, amount.Amount(Decimal("-4.50"), "EUR"), None, None, None, {}
        )
    ]
    for name in fixme_accounts:
        postings.append(
            data.Posting(
                name, amount.Amount(Decimal("4.50"), "EUR"), None, None, None, {}
            )
        )
    return data.Transaction(
        meta={},
        date=datetime.date(2026, 12, 1),
        flag=flags.FLAG_OKAY,
        payee=payee,
        narration="",
        tags=frozenset(),
        links=frozenset(),
        postings=postings,
    )


def _results(entry: data.Transaction) -> list[SourceResults]:
    results = SourceResults()
    results.add_pending(
        ImportResult(
            date=entry.date,
            entries=[entry],
            filename="inbox/x.pdf",
            source_name="test",
            account=SOURCE,
        )
    )
    return [results]


def _tmp_config() -> Config:
    """A valid Config over a temp tree (paths only need to exist)."""
    tmp = tempfile.mkdtemp()
    journal = os.path.join(tmp, "journal.beancount")
    with open(journal, "w", encoding="utf-8"):
        pass
    return Config(
        journal=journal,
        transactions_output=os.path.join(tmp, "out.beancount"),
        accounts_output=os.path.join(tmp, "accounts.beancount"),
    )


CONFIG = _tmp_config()


class PredictionFillTest(unittest.TestCase):
    def test_single_fixme_prefilled_with_top_prediction(self) -> None:
        journal = LoadedJournal(
            entries=data.Entries(),
            open_accounts=frozenset({SOURCE, FOOD}),
        )
        predictor = make_predictor([_journal_tx("QUICK BEAULIEU", SOURCE, FOOD)])
        reconciliation = reconcile(
            journal,
            _results(_candidate_tx("QUICK BEAULIEU", [FIXME])),
            CONFIG,
            predictor,
        )
        (candidate,) = reconciliation.candidates
        self.assertEqual(candidate.entry.postings[1].account, FOOD)
        self.assertEqual(candidate.predicted, (FOOD,))

    def test_without_predictor_fixme_stays(self) -> None:
        journal = LoadedJournal(
            entries=data.Entries(), open_accounts=frozenset({SOURCE, FOOD})
        )
        reconciliation = reconcile(
            journal, _results(_candidate_tx("QUICK BEAULIEU", [FIXME])), CONFIG
        )
        (candidate,) = reconciliation.candidates
        self.assertEqual(candidate.entry.postings[1].account, FIXME)
        self.assertEqual(candidate.predicted, ())

    def test_prediction_only_fills_open_accounts(self) -> None:
        """A prediction for a closed (or unknown) account is not filled."""
        journal = LoadedJournal(
            entries=data.Entries(),
            open_accounts=frozenset({SOURCE}),  # FOOD is NOT open
        )
        predictor = make_predictor([_journal_tx("QUICK BEAULIEU", SOURCE, FOOD)])
        reconciliation = reconcile(
            journal,
            _results(_candidate_tx("QUICK BEAULIEU", [FIXME])),
            CONFIG,
            predictor,
        )
        (candidate,) = reconciliation.candidates
        self.assertEqual(candidate.entry.postings[1].account, FIXME)
        self.assertEqual(candidate.predicted, ())

    def test_multiple_fixme_not_prefilled(self) -> None:
        journal = LoadedJournal(
            entries=data.Entries(), open_accounts=frozenset({SOURCE, FOOD})
        )
        predictor = make_predictor([_journal_tx("QUICK BEAULIEU", SOURCE, FOOD)])
        reconciliation = reconcile(
            journal,
            _results(_candidate_tx("QUICK BEAULIEU", [FIXME, FIXME])),
            CONFIG,
            predictor,
        )
        (candidate,) = reconciliation.candidates
        self.assertEqual(
            [posting.account for posting in candidate.entry.postings[1:]],
            [FIXME, FIXME],
        )
        self.assertEqual(candidate.predicted, ())


class NonTransactionDirectiveTest(unittest.TestCase):
    """Non-transaction importer entries are collected, not reviewed.

    Balance/Note/Open never enter the review loop; ``reconcile`` returns them
    in ``Reconciliation.directives`` and the CLI auto-appends them at the end
    of the run (see ``DirectivesToStageTest``).
    """

    def _source_results(self) -> list[SourceResults]:
        results = SourceResults()
        results.add_pending(
            ImportResult(
                date=datetime.date(2026, 12, 1),
                entries=[
                    _candidate_tx("QUICK BEAULIEU", [FIXME]),
                    data.Balance(
                        {},
                        datetime.date(2026, 12, 1),
                        SOURCE,
                        amount.Amount(Decimal("1234.56"), "EUR"),
                        None,
                        None,
                    ),
                    data.Note(
                        {},
                        datetime.date(2026, 12, 1),
                        SOURCE,
                        "closing balance confirmed",
                        frozenset(),
                        frozenset(),
                    ),
                    data.Open({}, datetime.date(2026, 12, 1), SOURCE, ["EUR"], None),
                ],
                filename="inbox/x.csv",
                source_name="test",
                account=SOURCE,
            )
        )
        return [results]

    def test_reconcile_collects_directives(self) -> None:
        journal = LoadedJournal(
            entries=data.Entries(), open_accounts=frozenset({SOURCE, FOOD})
        )
        reconciliation = reconcile(journal, self._source_results(), CONFIG, None)
        self.assertEqual(len(reconciliation.candidates), 1)
        self.assertEqual(reconciliation.errors, ())
        self.assertEqual(len(reconciliation.directives), 3)
        self.assertIsInstance(reconciliation.directives[0], data.Balance)
        self.assertIsInstance(reconciliation.directives[1], data.Note)
        self.assertIsInstance(reconciliation.directives[2], data.Open)


class DirectivesToStageTest(unittest.TestCase):
    """Auto-staging of importer-emitted directives."""

    def _balance(self) -> data.Balance:
        return data.Balance(
            {},
            datetime.date(2026, 12, 1),
            SOURCE,
            amount.Amount(Decimal("1234.56"), "EUR"),
            None,
            None,
        )

    def test_balance_note_go_to_transactions_output(self) -> None:
        journal = LoadedJournal(
            entries=data.Entries(), open_accounts=frozenset({SOURCE, FOOD})
        )
        staged = directives_to_stage([self._balance(), _note()], journal, CONFIG)
        self.assertEqual(list(staged.by_file), [CONFIG.transactions_output])
        self.assertEqual(
            staged.by_file[CONFIG.transactions_output], [self._balance(), _note()]
        )
        self.assertEqual(staged.skipped_already_open, 0)
        self.assertEqual(staged.skipped_duplicates, 0)

    def test_directive_already_in_journal_is_skipped(self) -> None:
        journal = LoadedJournal(
            entries=data.Entries([self._balance()]),
            open_accounts=frozenset({SOURCE, FOOD}),
        )
        staged = directives_to_stage([self._balance()], journal, CONFIG)
        self.assertEqual(staged.by_file, {})
        self.assertEqual(staged.skipped_duplicates, 1)

    def test_journal_meta_differences_do_not_block_dedupe(self) -> None:
        with_meta = data.Note(
            {"filename": "inbox/x.csv", "lineno": 3},
            datetime.date(2026, 12, 1),
            SOURCE,
            "closing balance confirmed",
            frozenset(),
            frozenset(),
        )
        journal = LoadedJournal(
            entries=data.Entries([with_meta]),
            open_accounts=frozenset({SOURCE, FOOD}),
        )
        staged = directives_to_stage([_note()], journal, CONFIG)
        self.assertEqual(staged.by_file, {})
        self.assertEqual(staged.skipped_duplicates, 1)

    def test_open_routed_by_open_account_output_map(self) -> None:
        config = _tmp_config()
        target = os.path.join(os.path.dirname(config.journal), "liab.beancount")
        config = Config(
            journal=config.journal,
            transactions_output=config.transactions_output,
            accounts_output=config.accounts_output,
            open_account_output_map=((r"Liabilities:.*", target),),
        )
        journal = LoadedJournal(entries=data.Entries(), open_accounts=frozenset())
        staged = directives_to_stage(
            [data.Open({}, datetime.date(2026, 12, 1), "Liabilities:X", ["EUR"], None)],
            journal,
            config,
        )
        self.assertEqual(list(staged.by_file), [target])
        self.assertEqual(staged.skipped_already_open, 0)

    def test_open_for_already_open_account_skipped(self) -> None:
        journal = LoadedJournal(
            entries=data.Entries(), open_accounts=frozenset({SOURCE})
        )
        staged = directives_to_stage(
            [data.Open({}, datetime.date(2026, 12, 1), SOURCE, ["EUR"], None)],
            journal,
            CONFIG,
        )
        self.assertEqual(staged.by_file, {})
        self.assertEqual(staged.skipped_already_open, 1)

    def test_open_deduped_within_one_run(self) -> None:
        journal = LoadedJournal(entries=data.Entries(), open_accounts=frozenset())
        staged = directives_to_stage(
            [
                data.Open({}, datetime.date(2026, 12, 1), SOURCE, ["EUR"], None),
                data.Open({}, datetime.date(2026, 12, 2), SOURCE, ["EUR"], None),
            ],
            journal,
            CONFIG,
            frozenset({SOURCE}),
        )
        self.assertEqual(staged.by_file, {})
        self.assertEqual(staged.skipped_already_open, 2)


def _note() -> data.Note:
    return data.Note(
        {},
        datetime.date(2026, 12, 1),
        SOURCE,
        "closing balance confirmed",
        frozenset(),
        frozenset(),
    )


if __name__ == "__main__":
    unittest.main()
