"""Nearest-neighbor account prediction — port of beancount-import.

Faithful port of ``beancount_import.classifier.NearestNeighborClassifier``
(master, minus the optional TripletEncoder, which needs numpy/scipy; with
the encoder unset the web app scores identically — pure TF-IDF cosine):

- every journal transaction with exactly two known postings yields two
  training examples (each side as source, the other side as target);
- features are the web app's: per-metadata-field word unigrams, bigrams,
  1–3-word prefixes, the full normalized phrase alone and paired with the
  source account, digit runs of 2–6 (card numbers), amount sign and log2
  magnitude bucket; tokens containing digits collapse to ``#``;
- prediction: TF-IDF-weighted cosine similarity against all examples,
  restricted to same-kind examples when any exist, source account excluded,
  top-k=10 neighbors vote with ``similarity**4 × 0.5**(age_days/365)``;
- the ranked vote winners reorder the account selector's initial
  (empty-query) suggestions (SPEC §6).

Pure: no I/O, no numpy. ``kind`` is always ``("indirect",)`` — our pipeline
only produces source-account examples (direct/posting-metadata examples do
not exist in our importers).
"""

from __future__ import annotations

import datetime
import itertools
import math
import re
from collections.abc import Callable, Sequence
from typing import NamedTuple

from beancount.core import data

#: how many predicted accounts float to the top of the empty-query dropdown
MAX_PREDICTIONS = 3

#: hyperparameters, ported from NearestNeighborClassifier's defaults
_K = 10
_POWER = 4.0
_HALF_LIFE_DAYS = 365.0

#: ``("indirect",)``: every example has a source account (see module doc)
_KIND: tuple[str, ...] = ("indirect",)

#: ``(account, vote share)`` pairs, best first; shares are normalized vote
#: weights (they sum to 1 across the accounts that received votes)
Predictions = tuple[tuple[str, float], ...]

#: ``(entry, exclude_account) -> predictions, best first``
Predictor = Callable[[data.Transaction, str], Predictions]

# --- feature extraction (port of classifier.get_features) -----------------

_SPLIT_RE = re.compile(r'[\s*#/,;:()\[\]"]+')
_DIGIT_RE = re.compile(r"\d")
_NUMBER_RE = re.compile(r"[^0-9]+")
# Some card feeds (AMEX) prefix the memo with the cardholder name, account
# suffix and a per-transaction reference, e.g.
# "JANE DOE-12345-xA1B2C3D4 squareup.com/receipts AplPay CORNER MARKET".
# Left in, every such memo looks alike; the merchant is what follows.
_CARDHOLDER_PREFIX_RE = re.compile(
    r"^[A-Z][A-Z .'-]+-\d{4,6}-\S+\s*(?:squareup\.com/receipts\s*)?"
)


def _words(value: str) -> list[str]:
    """Lower-cases and tokenizes; tokens containing digits collapse to ``#``."""
    out = []
    for word in _SPLIT_RE.split(value.lower()):
        word = word.strip("-.'")
        if not word:
            continue
        if _DIGIT_RE.search(word) and (
            word.replace(".", "").replace("-", "").isdigit()
            or sum(char.isdigit() for char in word) > 2
        ):
            word = "#"
        out.append(word)
    return out


def _strip_cardholder_prefix(value: str) -> str:
    stripped = _CARDHOLDER_PREFIX_RE.sub("", value)
    return stripped or value


#: one prediction input, mirroring the web app's ``training.PredictionInput``
class PredictionInput(NamedTuple):
    source_account: str
    amount: data.Amount
    date: datetime.date
    key_value_pairs: dict[str, str]


def get_features(example: PredictionInput) -> dict[str, float]:
    """Sparse features for similarity (port of the web app's function)."""
    features: dict[str, float] = {}
    account = example.source_account
    features["acct=" + account] = 1
    number = example.amount.number if example.amount is not None else None
    if number is None:
        number = data.Decimal(0)
    sign = "neg" if number < 0 else "pos"
    magnitude = math.floor(math.log2(abs(float(number)) + 1))
    features["sign=" + sign] = 1
    features[f"amt={sign}{magnitude}"] = 1
    features[f"acctsign={account}|{sign}"] = 1
    for key, values in example.key_value_pairs.items():
        if isinstance(values, str):
            values = (values,)
        features["has=" + key] = 1
        for value in values:
            value = _strip_cardholder_prefix(value)
            words = _words(value)
            full = " ".join(words)
            features[f"full={key}:{full}"] = 1
            features[f"full+acct={account}:{key}:{full}"] = 1
            for word in words:
                features[f"w={key}:{word}"] = 1
                features[f"w={word}"] = 0.5
            for number_run in re.split(_NUMBER_RE, value):
                if 2 <= len(number_run) <= 6:
                    features[f"n={key}:{number_run}"] = 1
            for a, b in itertools.pairwise(words):
                features[f"b={key}:{a} {b}"] = 1
            for n in (1, 2, 3):
                if len(words) >= n:
                    features[f"pre{n}={key}:{' '.join(words[:n])}"] = 1
    return features


# --- prediction inputs -----------------------------------------------------

#: metadata keys used as prediction text. ``source_desc`` is our importers'
#: copy of the payee — like the web app's OFX ``desc`` it is redundant, so it
#: is only kept when it differs from the payee (see ``_key_value_pairs``).
#: ``filename``/``lineno`` are beancount bookkeeping and ``file_source`` is a
#: filename; neither carries merchant identity.
_EXAMPLE_META_KEYS = ("tx_type", "source_desc")


def _is_unknown_account(account: str) -> bool:
    return account.startswith("Expenses:FIXME")


def _key_value_pairs(entry: data.Transaction) -> dict[str, str]:
    """Prediction text of a transaction: payee, narration, example meta."""
    pairs: dict[str, str] = {}
    if entry.payee:
        pairs["payee"] = entry.payee
    if entry.narration:
        pairs["narration"] = entry.narration
    for key in _EXAMPLE_META_KEYS:
        value = entry.meta.get(key)
        if isinstance(value, str) and value and value not in pairs.values():
            pairs[key] = value
    return pairs


def _posting_date(entry: data.Transaction, posting: data.Posting) -> datetime.date:
    """The posting's ``date`` metadata when set, else the entry date."""
    value = posting.meta.get("date") if posting.meta else None
    if isinstance(value, datetime.date):
        return value
    return entry.date


def _known_posting(entry: data.Transaction) -> data.Posting | None:
    """The candidate's known (non-FIXME) posting with units, if any."""
    for posting in entry.postings:
        if not _is_unknown_account(posting.account) and posting.units is not None:
            return posting
    return None


# --- the nearest-neighbor index --------------------------------------------


class _NeighborIndex:
    """TF-IDF cosine index over journal examples (pure).

    Mirrors ``NearestNeighborClassifier`` without feature hashing (plain
    string-keyed dicts; hashing exists for memory, not semantics).
    """

    def __init__(self) -> None:
        self._features: list[dict[str, float]] = []
        self._targets: list[str] = []
        self._ordinals: list[int] = []
        self._kinds: list[tuple[str, ...]] = []
        self._rows: list[dict[str, float]] | None = None
        self._df: dict[str, int] = {}

    def add(
        self, example: PredictionInput, target_account: str, kind: tuple[str, ...]
    ) -> None:
        self._features.append(get_features(example))
        self._targets.append(target_account)
        self._ordinals.append(example.date.toordinal())
        self._kinds.append(kind)
        self._rows = None  # invalidate the built index

    def _build(self) -> list[dict[str, float]]:
        """IDF-weighted, L2-normalized feature rows (smoothed IDF, as sklearn)."""
        if self._rows is None:
            df: dict[str, int] = {}
            for row_features in self._features:
                for name in row_features:
                    df[name] = df.get(name, 0) + 1
            self._df = df
            n = len(self._features)
            self._rows = []
            for row_features in self._features:
                weighted = self._idf_weight(row_features, n, df)
                norm = math.sqrt(sum(value * value for value in weighted.values()))
                self._rows.append(
                    {name: value / norm for name, value in weighted.items()}
                    if norm
                    else {}
                )
        return self._rows

    @staticmethod
    def _idf_weight(
        features: dict[str, float], n: int, df: dict[str, int]
    ) -> dict[str, float]:
        """Smoothed IDF weighting (``log((1+n)/(1+df)) + 1``), as sklearn."""
        return {
            name: value * (math.log((1 + n) / (1 + df[name])) + 1)
            for name, value in features.items()
            if name in df
        }
        # features no example has get no idf — they cannot match a row, so
        # dropping them changes nothing (the web app keeps them via the
        # FeatureHasher, where they contribute zero to every cosine).

    def predict_scores(
        self, example: PredictionInput, kind: tuple[str, ...]
    ) -> dict[str, float]:
        """Account -> normalized vote weight (sums to 1), or ``{}``."""
        if not self._targets:
            return {}
        rows = self._build()
        query_features = self._idf_weight(
            get_features(example), len(self._features), self._df
        )
        query_norm = math.sqrt(sum(value * value for value in query_features.values()))
        if query_norm == 0:
            return {}
        query = {name: value / query_norm for name, value in query_features.items()}
        # cosine against every row (both sides are unit-normalized)
        sims = [
            (
                index,
                sum(value * row[name] for name, value in query.items() if name in row),
            )
            for index, row in enumerate(rows)
        ]
        sims = [(index, sim) for index, sim in sims if sim > 0]
        if not sims:
            return {}
        # the unknown posting is opposite the source posting; predicting the
        # source account itself is never right
        if example.source_account:
            sims = [
                (index, sim)
                for index, sim in sims
                if self._targets[index] != example.source_account
            ]
            if not sims:
                return {}
        same_kind = [(index, sim) for index, sim in sims if self._kinds[index] == kind]
        if same_kind:
            sims = same_kind
        top = sorted(sims, key=lambda pair: -pair[1])[:_K]
        ordinal = example.date.toordinal()
        scores: dict[str, float] = {}
        for index, sim in top:
            age = max(0, ordinal - self._ordinals[index])
            account = self._targets[index]
            scores[account] = scores.get(account, 0.0) + (
                sim**_POWER * 0.5 ** (age / _HALF_LIFE_DAYS)
            )
        total = sum(scores.values())
        return (
            {account: score / total for account, score in scores.items()}
            if total
            else {}
        )


# --- public API --------------------------------------------------------------


def _add_transaction_examples(
    index: _NeighborIndex,
    entry: data.Transaction,
    seen: set[tuple[str, ...]] | None = None,
) -> int:
    """Fold ``entry``'s two-known-posting examples into ``index`` (pure).

    Each two-known-posting transaction yields two examples (each side as
    source account, the other as target); transactions with ``Expenses:FIXME``
    postings or with any other posting count contribute nothing, as in the
    web app's indirect path. When ``seen`` is given, examples already in it
    are skipped (and added to it) — this makes repeated ``learn`` calls on
    the same entry idempotent. Returns how many examples were added.
    """
    known = [
        posting
        for posting in entry.postings
        if not _is_unknown_account(posting.account)
    ]
    if len(known) != 2:
        return 0
    pairs = _key_value_pairs(entry)
    if not pairs:
        return 0
    added = 0
    for i in (0, 1):
        posting, other = known[i], known[1 - i]
        if posting.units is None or _is_unknown_account(other.account):
            continue  # never train toward an unknown (FIXME) account
        example = PredictionInput(
            source_account=posting.account,
            amount=posting.units,
            date=_posting_date(entry, posting),
            key_value_pairs=pairs,
        )
        key = (
            example.source_account,
            other.account,
            example.date.isoformat(),
            str(example.amount.number),
            example.amount.currency,
            *(
                f"{name}={value}"
                for name, value in sorted(example.key_value_pairs.items())
            ),
        )
        if seen is not None:
            if key in seen:
                continue
            seen.add(key)
        index.add(example, target_account=other.account, kind=_KIND)
        added += 1
    return added


class AccountPredictor:
    """Predictor over the journal, with the web app's incremental learning.

    Callable as ``(entry, exclude_account) -> predicted accounts, best
    first``. ``learn(entry)`` folds one accepted transaction into the index
    immediately (the web app's ``add``), so it can benefit the very next
    prediction without any retraining step.
    """

    def __init__(self, journal_transactions: Sequence[data.Transaction]) -> None:
        self._index = _NeighborIndex()
        self._seen: set[tuple[str, ...]] = set()
        for entry in journal_transactions:
            _add_transaction_examples(self._index, entry)

    def __call__(self, entry: data.Transaction, exclude_account: str) -> Predictions:
        source = _known_posting(entry)
        pairs = _key_value_pairs(entry)
        if source is None or source.units is None or not pairs:
            return ()
        example = PredictionInput(
            source_account=source.account,
            amount=source.units,
            date=_posting_date(entry, source),
            key_value_pairs=pairs,
        )
        scores = self._index.predict_scores(example, kind=_KIND)
        ranked = sorted(
            (account for account in scores if account != exclude_account),
            key=lambda account: (-scores[account], account),
        )
        return tuple((account, scores[account]) for account in ranked[:MAX_PREDICTIONS])

    def learn(self, entry: data.Transaction) -> int:
        """Fold one accepted transaction into the index (pure-ish edge).

        Returns how many examples were newly added; re-learning an entry
        already folded (same date/payee/amounts/accounts) adds nothing.
        """
        return _add_transaction_examples(self._index, entry, self._seen)

    def __len__(self) -> int:
        """Number of training examples in the index."""
        return len(self._index._targets)


def make_predictor(
    journal_transactions: Sequence[data.Transaction],
) -> AccountPredictor:
    """Build a predictor over the journal (pure)."""
    return AccountPredictor(journal_transactions)
