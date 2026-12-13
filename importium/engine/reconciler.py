"""The import flow: extract → annotate with duplicates → accept.

Simplified from beancount-import's Reconciler: no incremental index updates,
no pending-vs-journal merging. ``reconcile`` produces candidates (pure); the
CLI applies accepted ones via append-only writes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from beancount.core import data

from importium.config import Config
from importium.engine.candidates import Candidate, fill_prediction
from importium.engine.dup_check import find_duplicates
from importium.engine.journal import (
    LoadedJournal,
    journal_transactions,
    missing_open_directives,
)
from importium.engine.predict import AccountPredictor
from importium.sources.base import SourceResults
from importium.sources.import_result import ImportResult


@dataclass(frozen=True)
class Reconciliation:
    """Everything the interactive loop needs (pure result of ``reconcile``)."""

    candidates: tuple[Candidate, ...]
    errors: tuple[str, ...]
    directives: tuple[data.Directive, ...] = ()


def reconcile(
    journal: LoadedJournal,
    source_results: list[SourceResults],
    config: Config,
    predictor: AccountPredictor | None = None,
) -> Reconciliation:
    """Build reviewed candidates from extracted entries.

    Each extracted transaction becomes one ``Candidate`` annotated with
    duplicate warnings against the journal. When a predictor is given, single
    unknown-posting candidates get their FIXME pre-filled with the top
    prediction (recorded in ``Candidate.predicted``, never silent).
    Non-transaction directives (Balance, Note, Open, ...) are not reviewable;
    they are collected in ``Reconciliation.directives`` for auto-staging.
    """
    transactions = journal_transactions(journal)
    candidate_lists: list[list[Candidate]] = []
    directives: list[data.Directive] = []
    errors: list[str] = []
    for results in source_results:
        errors.extend(results.errors)
        candidate_lists.append(
            [
                candidate
                for result in results.pending
                for candidate in _candidates_from_import_result(
                    result, transactions, config.max_dup_days, journal, predictor
                )
            ]
        )
        directives.extend(
            entry
            for result in results.pending
            for entry in result.entries
            if not isinstance(entry, data.Transaction)
        )
    flat = [candidate for sublist in candidate_lists for candidate in sublist]
    flat.sort(key=lambda candidate: candidate.entry.date)
    return Reconciliation(
        candidates=tuple(flat), errors=tuple(errors), directives=tuple(directives)
    )


def _candidates_from_import_result(
    import_result: ImportResult,
    journal_transactions_: list[data.Transaction],
    max_dup_days: int,
    journal: LoadedJournal,
    predictor: AccountPredictor | None,
) -> list[Candidate]:
    """One Candidate per extracted transaction, annotated and predicted."""
    candidates: list[Candidate] = []
    for entry in import_result.entries:
        if not isinstance(entry, data.Transaction):
            continue
        if import_result.account is None:
            continue
        warnings = find_duplicates(
            candidate=entry,
            journal_transactions=journal_transactions_,
            account=import_result.account,
            max_days=max_dup_days,
        )
        predicted: tuple[str, ...] = ()
        prediction_score: float | None = None
        if predictor is not None:
            fill = _predicted_fill(
                entry, import_result.account, predictor, journal.open_accounts
            )
            if fill is not None:
                predicted_account, score = fill
                entry = fill_prediction(entry, predicted_account)
                predicted = (predicted_account,)
                prediction_score = score
        candidates.append(
            Candidate(
                entry=entry,
                filename=import_result.filename,
                account=import_result.account,
                duplicates=tuple(warnings),
                predicted=predicted,
                prediction_score=prediction_score,
            )
        )
    return candidates


def _predicted_fill(
    entry: data.Transaction,
    account: str,
    predictor: AccountPredictor,
    open_accounts: frozenset[str],
) -> tuple[str, float] | None:
    """Top prediction to pre-fill, only for single-FIXME candidates (pure).

    Returns ``(account, vote share)``, or ``None`` when the candidate has
    zero or several FIXME postings, or no open-account prediction.
    """
    fixme = [
        posting
        for posting in entry.postings
        if posting.account.startswith("Expenses:FIXME")
    ]
    if len(fixme) != 1:
        return None
    predictions = predictor(entry, account)
    if predictions and predictions[0][0] in open_accounts:
        return predictions[0]
    return None


def entries_to_stage(
    accepted: list[Candidate], journal: LoadedJournal, config: Config
) -> dict[str, data.Entries]:
    """Group accepted transactions + missing Open directives by output file.

    Pure: returns ``{filename: entries}`` ready for ``append_entries_to_file``.
    Transactions go to ``transactions_output``; ``Open`` directives go to
    ``<accounts_directory>/<top-level>.beancount`` (e.g.
    ``ledger/accounts/assets.beancount``), falling back to
    ``accounts_output`` for unknown top-level account types.
    """
    by_file: dict[str, data.Entries] = {}
    for candidate in accepted:
        by_file.setdefault(config.transactions_output, []).append(candidate.entry)
    all_accepted = [candidate.entry for candidate in accepted]
    for open_entry in missing_open_directives(all_accepted, journal.open_accounts):
        by_file.setdefault(_open_target(open_entry, config), []).append(open_entry)
    return by_file


def _open_target(open_entry: data.Open, config: Config) -> str:
    """Destination file for an Open directive.

    Resolution order:
    1. ``open_account_output_map`` regex rules, first match wins;
    2. ``accounts_directory`` per-type file (assets.beancount, ...);
    3. ``accounts_output`` fallback.
    """
    for pattern, filename in config.open_account_output_map:
        if pattern.match(open_entry.account):
            return filename
    if config.accounts_directory:
        top_level = open_entry.account.split(":", 1)[0].lower()
        return f"{config.accounts_directory}/{top_level}.beancount"
    return config.accounts_output


@dataclass(frozen=True)
class DirectiveStaging:
    """Where auto-staged importer directives go, and what was skipped."""

    by_file: dict[str, data.Entries]
    skipped_already_open: int
    skipped_duplicates: int


def directives_to_stage(
    directives: Sequence[data.Directive],
    journal: LoadedJournal,
    config: Config,
    staged_open_accounts: frozenset[str] = frozenset(),
) -> DirectiveStaging:
    """Stage importer-emitted non-transaction directives for appending (pure).

    Directives are never shown in the review loop; they are appended
    automatically after the accepted transactions:

    - ``Open`` → routed like auto-staged Opens (``_open_target``); skipped
      when the account is already open in the journal, already staged this
      run, or present in ``staged_open_accounts`` (a duplicate Open would
      invalidate the ledger);
    - everything else → ``transactions_output``;
    - any directive already in the journal (same type, date, account and
      payload, meta ignored) is skipped, so repeated runs append nothing new.
    """
    journal_keys = {
        _directive_key(entry)
        for entry in journal.entries
        if not isinstance(entry, data.Transaction)
    }
    by_file: dict[str, data.Entries] = {}
    seen_open_accounts: set[str] = set(staged_open_accounts)
    skipped_already_open = 0
    skipped_duplicates = 0
    for entry in directives:
        if isinstance(entry, data.Open):
            if (
                entry.account in journal.open_accounts
                or entry.account in seen_open_accounts
            ):
                skipped_already_open += 1
                continue
            seen_open_accounts.add(entry.account)
            by_file.setdefault(_open_target(entry, config), []).append(entry)
            continue
        if _directive_key(entry) in journal_keys:
            skipped_duplicates += 1
            continue
        by_file.setdefault(config.transactions_output, []).append(entry)
    return DirectiveStaging(
        by_file=by_file,
        skipped_already_open=skipped_already_open,
        skipped_duplicates=skipped_duplicates,
    )


def _directive_key(entry: data.Directive) -> tuple[object, ...]:
    """Type + payload identity of a directive, ignoring ``meta`` (pure)."""
    if isinstance(entry, data.Balance):
        return ("balance", entry.date, entry.account, entry.amount, entry.tolerance)
    if isinstance(entry, data.Note):
        return ("note", entry.date, entry.account, entry.comment)
    if isinstance(entry, data.Open):
        return ("open", entry.date, entry.account)
    return ("other", repr(entry._replace(meta={})))
