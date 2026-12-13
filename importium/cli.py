"""Interactive CLI loop for my-tui.

Flow: load journal → extract from sources → review candidates in the Textual
UI (``importium.ui``, which returns plain decisions) → append accepted entries
to output files. All file side effects happen here, at the edge.
"""

from __future__ import annotations

import argparse
import collections
import sys

from beancount.core import data

from importium.config import Config, ConfigError, data_source_from_spec
from importium.engine import journal as journal_mod
from importium.engine.predict import make_predictor
from importium.engine.reconciler import (
    directives_to_stage,
    entries_to_stage,
    reconcile,
)
from importium.sources.generic_importer import GenericImporterSource
from importium.ui.textual_app import run_review


def require_tty() -> str | None:
    """Error message when not running in an interactive terminal, else None.

    my-tui is an interactive tool (single-keypress prompts, fuzzy account
    finder); it does not support non-TTY environments.
    """
    if sys.stdin.isatty() and sys.stdout.isatty():
        return None
    return (
        "my-tui requires an interactive terminal (stdin and stdout must be a\n"
        "TTY). Run it inside a terminal, e.g. `just mytui` — not piped,\n"
        "redirected, or from a non-interactive context."
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="my-tui",
        description="Import transactions from inbox files into the journal.",
    )
    parser.add_argument("journal", help="path to the root beancount file")
    parser.add_argument(
        "--transactions-output",
        default="ledger/tx_import.beancount",
        help="file accepted transactions are appended to",
    )
    parser.add_argument(
        "--accounts-output",
        default="ledger/accounts.beancount",
        help="fallback file for auto-staged Open directives",
    )
    parser.add_argument(
        "--open-account-output-map",
        action="append",
        nargs=2,
        default=[],
        metavar=("PATTERN", "FILE"),
        help="regex → file for Open directives, first match wins; repeatable",
    )
    parser.add_argument(
        "--accounts-directory",
        default="ledger/accounts",
        help="fallback when the map above is empty: Open directives are "
        "appended to <dir>/<type>.beancount (e.g. assets.beancount)",
    )
    parser.add_argument(
        "--source",
        action="append",
        default=[],
        help=(
            "Python expression building a source spec dict with "
            "'importer'/'account'/'directory' keys, e.g. \"{'importer': ..., "
            "'account': 'Assets:X', 'directory': 'inbox'}\"; repeatable"
        ),
    )
    return parser


def _load_journal_validated(journal: str) -> journal_mod.LoadedJournal | None:
    """Load the journal; on validation failure print help and return None.

    my-tui appends to the ledger, so it refuses to run on an invalid one.
    """
    try:
        return journal_mod.load_journal(journal)
    except ValueError as error:
        print("The ledger is invalid — my-tui refuses to run. Fix it first:\n")
        print(error)
        return None


def run_import(config: Config) -> int:
    """Programmatic entry point: a fully validated Config (see importium.config).

    Returns 0 on success, 1 if the ledger failed validation or the
    environment is not a TTY.
    """
    tty_error = require_tty()
    if tty_error is not None:
        print(tty_error)
        return 1
    # First thing on startup: validate the existing ledger.
    loaded_journal = _load_journal_validated(config.journal)
    if loaded_journal is None:
        return 1
    sources = [
        GenericImporterSource(
            importer=source.importer,
            account=source.account,
            directory=source.directory,
        )
        for source in config.data_sources
    ]
    return _run_loop(config, loaded_journal, sources)


def _run_loop(
    config: Config,
    loaded_journal: journal_mod.LoadedJournal,
    sources: list[GenericImporterSource],
) -> int:
    source_results = [source.extract_all() for source in sources]
    # predictor first: reconcile uses it to pre-fill single unknown postings
    predictor = make_predictor(journal_mod.journal_transactions(loaded_journal))
    reconciliation = reconcile(loaded_journal, source_results, config, predictor)
    for error in reconciliation.errors:
        print(f"ERROR: {error}")
    accounts = sorted(loaded_journal.open_accounts)
    outcome = run_review(
        reconciliation.candidates, accounts, predictor, reconciliation.directives
    )
    accepted = list(outcome.accepted)
    print(f"{len(accepted)} accepted, {len(outcome.skipped)} skipped.")
    by_file = entries_to_stage(accepted, loaded_journal, config)
    for filename, entries in by_file.items():
        journal_mod.append_entries_to_file(filename, entries)
        print(f"appended {len(entries)} entry(ies) to {filename}")
    staged_open_accounts = frozenset(
        entry.account
        for entries in by_file.values()
        for entry in entries
        if isinstance(entry, data.Open)
    )
    staged_directives = directives_to_stage(
        reconciliation.directives, loaded_journal, config, staged_open_accounts
    )
    for filename, entries in staged_directives.by_file.items():
        journal_mod.append_entries_to_file(filename, entries)
        counts = collections.Counter(type(entry).__name__ for entry in entries)
        detail = ", ".join(f"{n} {kind}" for kind, n in sorted(counts.items()))
        print(f"appended {len(entries)} directive(s) to {filename}: {detail}")
    skipped = (
        staged_directives.skipped_already_open + staged_directives.skipped_duplicates
    )
    if skipped:
        print(
            f"skipped {skipped} directive(s): already in the journal "
            "(or account already open)"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    tty_error = require_tty()
    if tty_error is not None:
        print(tty_error)
        return 1
    try:
        config = Config(
            journal=args.journal,
            transactions_output=args.transactions_output,
            accounts_output=args.accounts_output,
            open_account_output_map=tuple(args.open_account_output_map),
            accounts_directory=args.accounts_directory,
            data_sources=tuple(data_source_from_spec(spec) for spec in args.source),
        )
    except ConfigError as error:
        print(error)
        return 1
    loaded_journal = _load_journal_validated(args.journal)
    if loaded_journal is None:
        return 1
    sources = [
        GenericImporterSource(
            importer=source.importer,
            account=source.account,
            directory=source.directory,
        )
        for source in config.data_sources
    ]
    return _run_loop(config, loaded_journal, sources)


if __name__ == "__main__":
    raise SystemExit(main())
