"""Per-file import results from a source."""

from __future__ import annotations

import datetime
from collections.abc import Sequence
from dataclasses import dataclass

from beancount.core import data


@dataclass(frozen=True)
class ImportResult:
    """Entries extracted from one source file.

    ``source_name`` identifies the Source that produced them, ``account`` is
    the beancount account the source is responsible for, and ``filename`` is
    the file in ``inbox/`` they were extracted from.
    """

    date: datetime.date | None
    entries: Sequence[data.Directive]
    filename: str
    source_name: str
    account: str | None = None
