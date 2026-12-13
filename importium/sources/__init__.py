"""Data sources: adapters that extract entries from files.

Simplified from beancount-import's Source protocol (no account authority, no
clearing metadata round-trip): a source scans its directory once per run and
returns per-file ``ImportResult`` lists. Idempotency comes from the duplicate
check against the journal, not from metadata round-tripping.
"""

from __future__ import annotations

from importium.sources.base import Source, SourceResults
from importium.sources.import_result import ImportResult

__all__ = ["ImportResult", "Source", "SourceResults"]
