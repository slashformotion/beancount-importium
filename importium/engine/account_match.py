"""Fuzzy account matching for the interactive loop (pure).

The UI (``importium.ui.textual_app``) uses ``fuzzy_match_accounts`` to rank the
suggestions shown in its dropdown. This module knows nothing about beancount
or any TUI library.
"""

from __future__ import annotations

import difflib

#: Metadata-free placeholder account used by the importers.
FIXME_ACCOUNT = "Expenses:FIXME"


def fuzzy_match_accounts(query: str, accounts: list[str], limit: int = 10) -> list[str]:
    """Accounts best matching ``query``, best first (pure).

    Score = difflib similarity + a bonus when the query is a substring of the
    account (case-insensitive) or of one of its components, so ``rent``
    ranks ``Expenses:Housing:Rent`` highly. ``limit=0`` means no limit.
    """
    query_lower = query.lower()
    scored: list[tuple[float, str]] = []
    for account in accounts:
        account_lower = account.lower()
        score = difflib.SequenceMatcher(None, query_lower, account_lower).ratio()
        if query_lower in account_lower:
            score += 0.5
        elif any(query_lower in component.lower() for component in account.split(":")):
            score += 0.25
        scored.append((score, account))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    matches = [account for score, account in scored if score > 0]
    return matches[:limit] if limit else matches
