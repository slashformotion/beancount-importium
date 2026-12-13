"""Source protocol and result accumulator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from importium.sources.import_result import ImportResult


@dataclass
class SourceResults:
    """Accumulator that ``Source.extract_all()`` fills in."""

    pending: list[ImportResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def add_pending(self, result: ImportResult) -> None:
        self.pending.append(result)

    def add_error(self, message: str) -> None:
        self.errors.append(message)


@runtime_checkable
class Source(Protocol):
    """A data source: scans a directory and extracts entries from its files."""

    @property
    def name(self) -> str: ...

    def extract_all(self) -> SourceResults:
        """Extract entries from every identifiable file. Reading files is the
        source's inherent job; no other side effects are allowed."""
        ...
