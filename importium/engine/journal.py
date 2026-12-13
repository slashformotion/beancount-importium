"""Journal loading (read-only) and entry rendering/appending.

Scope note: my-tui never edits existing journal entries. The journal is loaded
once to (a) check candidates for duplicates and (b) know which accounts are
already open. Writing is append-only.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import beancount.parser.printer
from beancount.core import data
from beancount.loader import load_file


@dataclass(frozen=True)
class LoadedJournal:
    """Read-only view of the parsed journal."""

    entries: data.Entries
    #: accounts that have an Open directive
    open_accounts: frozenset[str]


def load_journal(journal_path: str) -> LoadedJournal:
    """Parse the journal (resolving includes); raises on loader errors."""
    entries, errors, _options_map = load_file(journal_path)
    if errors:
        details = "\n".join(str(error) for error in errors)
        raise ValueError(f"failed to load {journal_path}:\n{details}")
    open_accounts = frozenset(
        entry.account for entry in entries if isinstance(entry, data.Open)
    )
    return LoadedJournal(entries=entries, open_accounts=open_accounts)


def journal_transactions(journal: LoadedJournal) -> list[data.Transaction]:
    """All transactions of the journal, in entry order."""
    return [entry for entry in journal.entries if isinstance(entry, data.Transaction)]


def render_entries(entries: data.Entries) -> str:
    """Format entries as beancount text (pure)."""
    return "".join(beancount.parser.printer.format_entry(entry) for entry in entries)


def append_entries_to_file(path: str, entries: data.Entries) -> None:
    """Append rendered entries to ``path`` (the one deliberate side effect)."""
    text = render_entries(entries)
    with open(path, "a", encoding="utf-8") as file:
        if text and not text.endswith("\n"):
            text += "\n"
        file.write(text)


def missing_open_directives(
    entries: Sequence[data.Directive], open_accounts: Iterable[str]
) -> list[data.Open]:
    """Open directives to stage for accounts used by ``entries`` but not yet open.

    Pure: returns new Open directives dated at the earliest posting date of the
    account among these entries.
    """
    open_set = set(open_accounts)
    first_use: dict[str, data.Transaction] = {}
    for entry in entries:
        if not isinstance(entry, data.Transaction):
            continue
        for posting in entry.postings:
            if posting.account not in open_set and posting.account not in first_use:
                first_use[posting.account] = entry
    return [
        data.Open(
            meta={"filename": "", "lineno": 0},
            date=entry.date,
            account=account,
            currencies=[],
            booking=None,
        )
        for account, entry in sorted(first_use.items(), key=lambda kv: kv[1].date)
    ]
