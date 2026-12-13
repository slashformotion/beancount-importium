"""Candidates: extracted transactions ready for review.

A candidate is one extracted transaction plus provenance (source file, target
account) and any duplicate warnings. Edits return new candidates (pure).
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from beancount.core import data

from importium.engine import journal
from importium.engine.dup_check import DuplicateWarning


@dataclass(frozen=True)
class Candidate:
    """One extracted transaction proposed for import."""

    entry: data.Transaction
    #: file in inbox/ the entry was extracted from
    filename: str
    #: the beancount account this file belongs to
    account: str
    duplicates: tuple[DuplicateWarning, ...] = ()
    #: accounts the predictor pre-filled in place of ``Expenses:FIXME``
    #: (posting order); still editable like FIXME postings, and shown as a
    #: ``PREDICTED:`` line by ``format_candidate``
    predicted: tuple[str, ...] = ()
    #: normalized vote share of the prediction fill (``predicted[0]``), if any
    prediction_score: float | None = None
    #: indices of postings whose account was set by a review selection
    #: (``with_unknown_accounts``); they stay editable, so an account chosen
    #: during review can be changed again — not just FIXME/predicted ones
    edited: tuple[int, ...] = ()

    def has_unknown_posting(self) -> bool:
        return any(
            self._is_unknown(index, posting.account)
            for index, posting in enumerate(self.entry.postings)
        )

    def _is_unknown(self, index: int, account: str) -> bool:
        """FIXME, prediction-filled and review-chosen postings are editable."""
        return (
            account.startswith("Expenses:FIXME")
            or account in self.predicted
            or index in self.edited
        )

    def unknown_posting_accounts(self) -> list[str]:
        """Accounts of the editable postings, in posting order."""
        return [
            posting.account
            for index, posting in enumerate(self.entry.postings)
            if self._is_unknown(index, posting.account)
        ]

    def with_entry(self, entry: data.Transaction) -> Candidate:
        """Return a copy with a (possibly edited) transaction."""
        return replace(self, entry=entry)

    def with_unknown_accounts(self, chosen: list[str]) -> Candidate:
        """Copy with each editable posting renamed (pure).

        ``chosen`` must contain one name per editable posting, in order.
        The renamed postings are recorded in ``edited``, so a name chosen
        during review stays editable and can be changed again.
        """
        indices = tuple(
            index
            for index, posting in enumerate(self.entry.postings)
            if self._is_unknown(index, posting.account)
        )
        entry = set_unknown_accounts(self.entry, chosen, self.predicted, indices)
        merged = tuple(sorted(set(self.edited) | set(indices)))
        return replace(self, entry=entry, edited=merged)

    def with_header(
        self, payee: str, narration: str, tags: str, links: str
    ) -> Candidate:
        """Copy with edited payee/narration/tags/links (pure)."""
        return self.with_entry(with_header(self.entry, payee, narration, tags, links))


def parse_names(text: str) -> frozenset[str]:
    """Comma-separated text → set of names (pure; raises on whitespace).

    Names are beancount tokens (tags, links): they may not contain spaces.
    """
    names = []
    for part in text.split(","):
        name = part.strip()
        if not name:
            continue
        if any(char.isspace() for char in name):
            raise ValueError(f"{name!r} contains spaces (separate with commas)")
        names.append(name)
    return frozenset(names)


def with_header(
    entry: data.Transaction,
    payee: str,
    narration: str,
    tags: str,
    links: str,
) -> data.Transaction:
    """Copy of ``entry`` with an edited header (pure).

    An empty ``payee`` becomes *no* payee (``None``); ``tags``/``links`` are
    comma-separated names (see ``parse_names``). The date is deliberately not
    editable here.
    """
    return entry._replace(
        payee=payee.strip() or None,
        narration=narration.strip(),
        tags=parse_names(tags),
        links=parse_names(links),
    )


def display_amount(candidate: Candidate) -> str:
    """``number currency`` of the posting on the candidate's account (pure).

    The first posting on the candidate's ``account`` wins; falls back to the
    first posting with units (importers always emit units).
    """
    fallback = ""
    for posting in candidate.entry.postings:
        if posting.units is None:
            continue
        text = f"{posting.units.number} {posting.units.currency}"
        if posting.account == candidate.account:
            return text
        if not fallback:
            fallback = text
    return fallback or "?"


def set_unknown_accounts(
    entry: data.Transaction,
    accounts: list[str],
    predicted: tuple[str, ...] = (),
    edited: tuple[int, ...] = (),
) -> data.Transaction:
    """Replace each editable posting's account with the given names.

    Editable means ``Expenses:FIXME``, one of the predictor-filled accounts
    (``predicted``) or a posting at an index in ``edited`` (a name chosen
    during review stays changeable). Pure. ``accounts`` must contain one
    name per editable posting, in order.
    """

    def is_unknown(index: int, account: str) -> bool:
        return (
            account.startswith("Expenses:FIXME")
            or account in predicted
            or index in edited
        )

    new_postings = []
    unknown_i = 0
    for index, posting in enumerate(entry.postings):
        if is_unknown(index, posting.account):
            posting = posting._replace(account=accounts[unknown_i])
            unknown_i += 1
        new_postings.append(posting)
    if unknown_i != len(accounts):
        raise ValueError(
            f"expected {unknown_i} accounts for unknown postings, got {len(accounts)}"
        )
    return entry._replace(postings=new_postings)


def fill_prediction(entry: data.Transaction, account: str) -> data.Transaction:
    """Copy of ``entry`` with its single ``Expenses:FIXME`` posting filled in.

    Pure. Only for candidates with exactly one FIXME posting (the caller
    checks); more than one FIXME raises, so the invariant cannot drift.
    """
    fixme = [
        posting
        for posting in entry.postings
        if posting.account.startswith("Expenses:FIXME")
    ]
    if len(fixme) != 1:
        raise ValueError(
            f"prediction fill needs exactly one FIXME posting, got {len(fixme)}"
        )
    return set_unknown_accounts(entry, [account])


def format_candidate(candidate: Candidate) -> str:
    """Text view of one candidate transaction (pure).

    The UI renders this verbatim; duplicate warnings have their own formatter
    so they can be styled differently. Prediction-filled postings get an
    explicit ``PREDICTED:`` line — the fill must never be silent.
    """
    lines = [f"# from {candidate.filename}"]
    for account in candidate.predicted:
        if candidate.prediction_score is not None:
            share = round(candidate.prediction_score * 100)
            lines.append(f"PREDICTED: {account} ({share}%)")
        else:
            lines.append(f"PREDICTED: {account}")
    lines.append(journal.render_entries([candidate.entry]).rstrip())
    return "\n".join(lines)


def format_duplicates(candidate: Candidate) -> str:
    """``DUPLICATE:`` lines with the journal location under each warning,
    empty when there are none (pure)."""
    lines: list[str] = []
    for warning in candidate.duplicates:
        lines.append(f"DUPLICATE: {warning.describe()}")
        location = _journal_location(warning.journal_transaction)
        if location is not None:
            lines.append(f"  {location}")
    return "\n".join(lines)


def _journal_location(entry: data.Transaction) -> str | None:
    """``file:line`` of a journal directive from its beancount meta (pure).

    beancount v3 records the source as ``filename``/``lineno``; v2's
    ``__file__``/``__line__`` is accepted too.
    """
    source = entry.meta.get("filename", entry.meta.get("__file__"))
    if source is None:
        return None
    line = entry.meta.get("lineno", entry.meta.get("__line__"))
    if line is None:
        return str(source)
    return f"{source}:{line}"
