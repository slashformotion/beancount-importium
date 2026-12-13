"""Textual review UI for my-tui.

A thin adapter over the pure engine (``importium.engine``): the App renders
engine data (candidates) and collects decisions, then exits with a plain
``ReviewOutcome``. The App never calls beancount directly and never touches
the filesystem — file appends stay in ``cli.py``.

Keybinds (SPEC §6):

- review: ``y``/Enter accept as-is · ``a`` edit account(s) (unknown ones,
  predicted ones and any already chosen during the review) · ``n``
  edit payee/narration/tags/links · ``s`` skip · ``o`` candidate overview ·
  ``O`` directives viewport · ``d`` duplicate side-by-side view · ``t``
  retrain predictor · ``q`` quit; unbound keys do nothing.
- account selector: type to filter (≤10 fuzzy suggestions visible
  immediately); Tab/→ take a suggestion, Enter too (even on an empty query
  while one is highlighted); two-phase confirm; a confirmed name without
  ``:`` is rejected; ctrl-c/Escape cancel (keep ``Expenses:FIXME``).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import ClassVar

from beancount.core import data
from beancount.parser import printer
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.color import Color, ColorParseError
from textual.containers import ScrollableContainer, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Input, OptionList, Static

from importium.engine.account_match import fuzzy_match_accounts
from importium.engine.candidates import (
    Candidate,
    _journal_location,
    display_amount,
    format_candidate,
    format_duplicates,
    parse_names,
)
from importium.engine.dup_check import DuplicateWarning
from importium.engine.predict import AccountPredictor

#: maximum number of suggestions shown in the dropdown
MAX_SUGGESTIONS = 10

#: review actions disabled while an overlay (selector / header form /
#: overview) is open, so the keys go to the overlay's inputs instead
OVERLAY_ACTIONS = frozenset(
    {
        "accept",
        "accept_enter",
        "edit_accounts",
        "edit_header",
        "overview",
        "retrain",
        "skip",
        "quit_loop",
        "tx_page_up",
        "tx_page_down",
    }
)

#: Textual's App/Widget BINDINGS type (list invariance requires the exact form)
BindingsList = list[Binding | tuple[str, str] | tuple[str, str, str]]


@dataclass(frozen=True)
class ReviewOutcome:
    """Decisions collected during one review run."""

    accepted: tuple[Candidate, ...]
    skipped: tuple[Candidate, ...]


class AccountSelectScreen(Vertical):
    """Two-phase account selector for one unknown posting (SPEC §6).

    A single instance lives in the App (shown/hidden via ``display`` and
    ``disabled``, reset per posting by ``reset``) — no mount/remove races.

    Phase ``type``: typing filters; the dropdown shows ≤10 matches immediately
    (first accounts when the query is empty). ↑/↓ move the dropdown highlight
    (``j``/``k`` keep typing); Tab/→ copy the highlighted suggestion into the
    input (editable), and so does Enter — even with an empty query, whenever
    a suggestion is highlighted. A query without ``:`` goes to the confirm
    round first (a full name goes straight to it). Phase ``confirm``: the
    next Enter commits. A confirmed name without ``:`` is rejected and stays
    in the input. Escape and ctrl-c cancel (keep ``Expenses:FIXME``).
    """

    BINDINGS: ClassVar[BindingsList] = [
        Binding("tab", "take_suggestion", show=False, priority=True),
        Binding("right", "take_suggestion", show=False, priority=True),
        # the Input binds neither up nor down, so plain bindings suffice
        Binding("down", "cursor_down", show=False),
        Binding("up", "cursor_up", show=False),
        Binding("escape", "cancel", show=False),
        # priority: Input binds ctrl+c to copy, which would swallow the key
        Binding("ctrl+c", "cancel", show=False, priority=True),
    ]

    def __init__(
        self,
        accounts: list[str],
        on_done: Callable[[str | None], None],
    ) -> None:
        super().__init__()
        self.all_accounts = accounts
        self.on_done = on_done
        self.phase = "type"  # "type" → "confirm" (two-phase confirm)
        #: predicted accounts (best first); only affect the empty-query order
        self._predicted: tuple[str, ...] = ()

    def compose(self) -> ComposeResult:
        yield Static("", id="selector-label")
        yield Input(id="account-input", placeholder="account: type to filter…")
        yield OptionList(id="account-dropdown")

    def reset(self, label: str, predicted: tuple[str, ...] = ()) -> None:
        """Show the selector for a new posting: clear state and focus."""
        self.phase = "type"
        self._predicted = predicted
        self.query_one("#selector-label", Static).update(label)
        self.query_one("#account-input", Input).value = ""
        self._update_suggestions("")
        self.query_one("#account-input", Input).focus()

    @property
    def input(self) -> Input:
        return self.query_one(Input)

    @property
    def dropdown(self) -> OptionList:
        return self.query_one(OptionList)

    def _update_suggestions(self, query: str) -> None:
        if not query.strip():
            matches = self._initial_suggestions()
        else:
            matches = fuzzy_match_accounts(query, self.all_accounts, MAX_SUGGESTIONS)
        self.dropdown.styles.max_height = self._max_dropdown_height()
        self.dropdown.clear_options()
        for match in matches:
            self.dropdown.add_option(match)
        self.dropdown.display = bool(matches)
        if matches:
            self.dropdown.highlighted = 0

    def _max_dropdown_height(self) -> int:
        """Dropdown height that keeps the whole selector above the footer.

        The chrome around the dropdown takes ~5 rows (progress bar, the
        transaction pane's minimum, the label, the input, the footer) and
        the dropdown carries ~2 rows of its own padding — hence the -7.
        Never more than :data:`MAX_SUGGESTIONS`, never fewer than 1.
        """
        return max(1, min(MAX_SUGGESTIONS, self.app.size.height - 7))

    def _initial_suggestions(self) -> list[str]:
        """Empty query: predicted accounts first, then alphabetical (pure).

        Predictions are only an ordering of the same completion set — accounts
        not open in the journal (and not in the candidate's postings) are
        dropped. While a query is typed, plain fuzzy ranking applies.
        """
        predicted = [
            account for account in self._predicted if account in self.all_accounts
        ]
        rest = sorted(set(self.all_accounts) - set(predicted))
        return (predicted + rest)[:MAX_SUGGESTIONS]

    @on(Input.Changed)
    def _on_changed(self, event: Input.Changed) -> None:
        self._update_suggestions(event.value)

    @on(Input.Submitted)
    def _on_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            if self.dropdown.display and self.dropdown.highlighted is not None:
                # no query typed, but a suggestion is highlighted (arrows):
                # Enter takes it, like Tab, then goes to the confirm round
                self.action_take_suggestion()
                self.phase = "confirm"
                return
            self.on_done(None)  # nothing highlighted: cancel keeps FIXME
            return
        if self.phase == "type":
            if (
                ":" not in text
                and self.dropdown.display
                and self.dropdown.highlighted is not None
            ):
                # a query is typed: Enter takes the highlighted suggestion,
                # like Tab, then goes to the confirm round
                self.action_take_suggestion()
                self.phase = "confirm"
                return
            # a full account name is typed: re-show it, prefilled and editable
            self.phase = "confirm"
            self.input.value = text
            self.input.cursor_position = len(text)
            return
        if ":" not in text:
            self.notify(f"{text!r} is not a valid account name (needs ':')")
            return  # rejected: stays in the input
        self.on_done(text)

    def action_cursor_down(self) -> None:
        self.dropdown.action_cursor_down()

    def action_cursor_up(self) -> None:
        self.dropdown.action_cursor_up()

    def action_take_suggestion(self) -> None:
        highlighted = self.dropdown.highlighted
        if highlighted is not None:
            option = self.dropdown.get_option_at_index(highlighted)
            self.input.value = str(option.prompt)
            self.input.cursor_position = len(self.input.value)

    def action_cancel(self) -> None:
        self.on_done(None)  # ctrl-c/Escape keeps Expenses:FIXME


class HeaderEditScreen(Vertical):
    """Form editing payee/narration/tags/links of the current candidate.

    A single instance lives in the App (shown/hidden via ``display`` and
    ``disabled``, reset per candidate). Inputs are single-row (compact), so
    the whole form fits above the footer even on small screens (the overview
    panel is hidden while it is open). Fields are prefilled from the
    candidate; Tab/Shift+Tab and ↑/↓ cycle fields (wrapping around), Enter
    (from any field) saves and
    Escape/ctrl-c cancels without changes. Saving is rejected — the form
    stays open — when both payee and narration are empty, and when tags or
    links contain spaces (beancount tags/links are single tokens). No date
    editing (dates come from statements).
    """

    BINDINGS: ClassVar[BindingsList] = [
        Binding("escape", "cancel", show=False),
        # the Input binds neither up nor down, so plain bindings suffice;
        # these mirror Tab/Shift+Tab field cycling (both wrap around).
        # action_focus_next lives on App, not Widget — hence these methods
        Binding("down", "focus_down", show=False),
        Binding("up", "focus_up", show=False),
        # priority: the focused Input binds ctrl+c to copy
        Binding("ctrl+c", "cancel", show=False, priority=True),
    ]

    #: form fields, in Tab order
    FIELDS: ClassVar[tuple[str, str, str, str]] = (
        "payee",
        "narration",
        "tags",
        "links",
    )

    def __init__(
        self, on_done: Callable[[tuple[str, str, str, str] | None], None]
    ) -> None:
        super().__init__()
        self.on_done = on_done

    def compose(self) -> ComposeResult:
        yield Static("edit header (Enter saves, Escape cancels):", id="header-label")
        for name in self.FIELDS:
            yield Static(name, classes="field-label")
            yield Input(id=f"field-{name}")

    def reset(self, candidate: Candidate) -> None:
        """Show the form prefilled from ``candidate``'s header."""
        entry = candidate.entry
        payee_value = entry.payee if entry.payee is not None else ""
        narration_value = entry.narration if entry.narration is not None else ""
        values: dict[str, str] = {
            "payee": payee_value,
            "narration": narration_value,
            "tags": ", ".join(sorted(entry.tags or frozenset())),
            "links": ", ".join(sorted(entry.links or frozenset())),
        }
        for name in self.FIELDS:
            self.query_one(f"#field-{name}", Input).value = values[name]
        self.query_one("#field-payee", Input).focus()

    def _field_values(self) -> tuple[str, str, str, str]:
        payee = self.query_one("#field-payee", Input).value.strip()
        narration = self.query_one("#field-narration", Input).value.strip()
        tags = self.query_one("#field-tags", Input).value.strip()
        links = self.query_one("#field-links", Input).value.strip()
        return payee, narration, tags, links

    def action_focus_down(self) -> None:
        self.app.action_focus_next()

    def action_focus_up(self) -> None:
        self.app.action_focus_previous()

    @on(Input.Submitted)
    def _on_submitted(self, event: Input.Submitted) -> None:
        payee, narration, tags, links = self._field_values()
        if not payee and not narration:
            self.notify("payee or narration is required.")
            return  # rejected: the form stays open
        try:
            # validate now (form stays open on error); the app applies them
            parse_names(tags)
            parse_names(links)
        except ValueError as exc:
            self.notify(str(exc))
            return  # rejected: the form stays open
        self.on_done((payee, narration, tags, links))

    def action_cancel(self) -> None:
        self.on_done(None)  # no changes


def _directive_counts(directives: Sequence[data.Directive]) -> str:
    """Per-type counts of the given directives, e.g. ``1 Balance, 2 Note``
    (pure)."""
    counts = Counter(type(entry).__name__ for entry in directives)
    return ", ".join(f"{n} {kind}" for kind, n in sorted(counts.items()))


def _side_by_side(left: str, right: str, gutter: str = " │ ") -> str:
    """Two text blocks as aligned columns: ``left`` padded to its widest
    line, ``right`` appended to every row (pure)."""
    left_lines = left.splitlines()
    right_lines = right.splitlines()
    width = max(len(line) for line in left_lines) if left_lines else 0
    rows = [
        (left_lines[i] if i < len(left_lines) else "").ljust(width)
        + gutter
        + (right_lines[i] if i < len(right_lines) else "")
        for i in range(max(len(left_lines), len(right_lines)))
    ]
    return "\n".join(rows)


def _directives_title(directives: Sequence[data.Directive]) -> str:
    """Header line of the directives modal (pure)."""
    return (
        f"{_directive_counts(directives)} · appended at the end of the run · "
        "Esc/Q closes, ↑/↓/PgUp/PgDn scroll"
    )


class DirectivesModal(ModalScreen[None]):
    """Read-only viewport over the importer's non-transaction directives.

    Opened with ``O``: the directives are rendered beancount-formatted —
    exactly what will be appended to the output files at the end of the
    run. Esc/Q dismisses; the review loop continues untouched.
    """

    BINDINGS: ClassVar[BindingsList] = [
        Binding("escape", "close", "close", show=False),
        Binding("q", "close", show=False),
        Binding("ctrl+c", "close", show=False),
    ]

    def __init__(self, directives: Sequence[data.Directive]) -> None:
        self.directives = tuple(directives)
        super().__init__()

    def compose(self) -> ComposeResult:
        with Vertical(id="directives-dialog"):
            yield Static(_directives_title(self.directives), id="directives-title")
            with VerticalScroll(id="directives-view"):
                yield Static(
                    "".join(printer.format_entry(entry) for entry in self.directives),
                    id="directives-text",
                )

    def on_mount(self) -> None:
        self.query_one("#directives-view", VerticalScroll).focus()

    def action_close(self) -> None:
        self.dismiss(None)


def _dup_pair_text(warning: DuplicateWarning, palette: Palette) -> Text:
    """One duplicate warning as a side-by-side pair: header line, then the
    candidate (left) next to the journal transaction (right), both
    beancount-printer formatted (pure)."""
    header = Text(warning.describe(), style=f"bold {palette['error']}")
    location = _journal_location(warning.journal_transaction)
    if location is not None:
        header.append(f"  {location}", style=palette["error_muted"])
    body = _side_by_side(
        printer.format_entry(warning.candidate),
        printer.format_entry(warning.journal_transaction),
    )
    return Text("\n").join([header, Text(body)])


def _dup_view_text(warnings: Sequence[DuplicateWarning], palette: Palette) -> Text:
    """All duplicate warnings, one blank line between pairs (pure)."""
    blocks = [_dup_pair_text(warning, palette) for warning in warnings]
    return Text("\n\n").join(blocks)


def _dup_title(warnings: Sequence[DuplicateWarning]) -> str:
    """Header line of the duplicate modal (pure)."""
    return (
        f"{len(warnings)} potential duplicate(s) · left: candidate, "
        "right: journal · Esc/Q closes, ↑/↓/PgUp/PgDn scroll"
    )


class DupModal(ModalScreen[None]):
    """Read-only side-by-side view of the current candidate and the journal
    transactions flagged as potential duplicates.

    Opened with ``d``: each warning renders as a pair — the candidate
    beancount-formatted on the left, the existing journal entry on the
    right — so "same transaction?" is one glance. Esc/Q dismisses; the
    review loop continues untouched.
    """

    BINDINGS: ClassVar[BindingsList] = [
        Binding("escape", "close", "close", show=False),
        Binding("q", "close", show=False),
        Binding("ctrl+c", "close", show=False),
    ]

    def __init__(self, warnings: Sequence[DuplicateWarning]) -> None:
        self.warnings = tuple(warnings)
        super().__init__()

    def compose(self) -> ComposeResult:
        with Vertical(id="dups-dialog"):
            yield Static(_dup_title(self.warnings), id="dups-title")
            with VerticalScroll(id="dups-view"):
                yield Static(
                    _dup_view_text(self.warnings, _tx_palette(self.app)),
                    id="dups-text",
                )

    def on_mount(self) -> None:
        self.query_one("#dups-view", VerticalScroll).focus()

    def action_close(self) -> None:
        self.dismiss(None)


def _status_text(status: str, current: bool, palette: Palette) -> Text:
    """Colored status cell (pure): dim green accepted, muted skipped, bold
    arrow for the current candidate; colors from the theme palette."""
    if current:
        if status == "accepted":
            return Text(f"→ {status}", style=f"bold dim {palette['success']}")
        if status == "skipped":
            return Text(f"→ {status}", style=f"bold {palette['muted']}")
        return Text(f"→ {status}", style="bold")
    if status == "accepted":
        return Text(status, style=f"dim {palette['success']}")
    if status == "skipped":
        return Text(status, style=palette["muted"])
    return Text(status)


def _duplicates_text(candidate: Candidate, palette: Palette) -> Text:
    """Warning block (pure): ``DUPLICATE:`` lines bold error-red, the
    journal ``file:line`` location under each muted red."""
    text = Text()
    for line in format_duplicates(candidate).splitlines():
        if line.lstrip().startswith("DUPLICATE:"):
            text.append(line, style=f"bold {palette['error']}")
        else:
            text.append(line, style=palette["error_muted"])
        text.append("\n")
    text.rstrip()
    return text


def _dups_text(candidate: Candidate, palette: Palette) -> Text:
    """Duplicate-count cell (pure): ``N potential`` in bold error-red when
    the candidate has potential duplicates, empty otherwise."""
    count = len(candidate.duplicates)
    if not count:
        return Text("")
    return Text(f"{count} potential", style=f"bold {palette['error']}")


class CandidateView(ScrollableContainer):
    """Scrollable pane for the current transaction block.

    Not focusable: the overview table owns the keyboard; scrolling happens
    via the app-level pageup/pagedown bindings and the mouse wheel.
    """

    can_focus = False


class OverviewPanel(Vertical):
    """Permanent overview of all candidates (bottom panel, SPEC §6).

    One row per candidate, in review order, with its decision status; the
    current candidate gets an arrow. Highlighting any row (↑/↓ or a click)
    immediately makes it the current candidate — no confirm step — so the
    top view shows it too; Enter on a pending row accepts (same as ``y``).
    Enter on a decided row starts
    a confirm round: a second Enter on the same row reopens it (back to
    pending, editable again). Decided rows are displayed read-only:
    ``y``/``s``/``a``/``n`` on them do nothing (a notice points to the
    reopen round). The panel is
    always mounted; ``o`` toggles its visibility. It holds no bindings:
    review keys keep working while the table is focused (they are
    app-level), and the DataTable consumes ↑/↓/Enter for itself.
    """

    def __init__(
        self,
        on_jump: Callable[[int], None],
        on_reopen: Callable[[int], None],
        on_accept: Callable[[int], None],
    ) -> None:
        super().__init__()
        self.on_jump = on_jump
        self.on_reopen = on_reopen
        self.on_accept = on_accept
        self.decisions: dict[int, str] = {}
        self._pending_reopen: int | None = None
        self.tx_height = 3  # updated on every reset (see reset)
        self._built = False

    def compose(self) -> ComposeResult:
        yield Static(
            "candidates (↑/↓ switch — any row · Enter accepts pending"
            " · Enter twice on a decided row reopens it):",
            id="overview-label",
        )
        yield DataTable(id="candidates-table")

    def on_resize(self, event: object) -> None:
        """Keep the 4/7 cap in sync with the screen size."""
        self._schedule_height_cap()

    def _schedule_height_cap(self) -> None:
        """Recompute the cap after the next layout refresh.

        Sibling heights (duplicates line, label) settle only after a
        refresh, so measuring immediately would use stale values and let
        the table overflow onto the footer.
        """
        self.call_after_refresh(self._apply_height_cap, self.tx_height)

    def _apply_height_cap(self, tx_height: int = 0) -> None:
        """Cap the table at 4/7 of the screen height (minus the label and
        its margin, so the whole panel stays within 4/7); rows beyond the
        cap scroll inside the table. When the transaction block needs more
        room than a 3-line minimum — long transactions with metadata
        postings, duplicates, prediction lines — the cap shrinks further
        so the whole block fits; only on very short screens does the tx
        pane scroll instead."""
        screen_height = self.app.size.height
        progress = self.screen.query_one("#progress", Static)
        duplicates = self.screen.query_one("#duplicates", Static)
        footer = self.screen.query_one(Footer)
        label = self.query_one("#overview-label", Static)
        chrome = (
            progress.size.height
            + progress.styles.margin.top
            + progress.styles.margin.bottom
            + duplicates.size.height
            + footer.size.height
            + label.size.height
            + label.styles.margin.top
            + label.styles.margin.bottom
        )
        tx_want = max(3, tx_height)  # never fewer than 3 tx lines
        cap = max(
            3,
            min(screen_height * 4 // 7 - 2, screen_height - chrome - tx_want),
        )
        self.query_one("#candidates-table", DataTable).styles.max_height = cap

    def reset(
        self,
        candidates: tuple[Candidate, ...],
        decisions: dict[int, str],
        cursor: int | None,
        tx_height: int = 3,
    ) -> None:
        """Sync the table with the current review state.

        Rows are keyed and cells updated in place — a full rebuild resets
        column widths and glitches the layout on every jump. The table
        cursor is deliberately not touched: moving it would post a
        ``RowHighlighted`` that re-enters the jump handler (the app cursor
        is kept in sync by ``_advance`` instead).
        """
        self.decisions = dict(decisions)
        self._pending_reopen = None
        self.tx_height = tx_height
        self._schedule_height_cap()
        palette = _tx_palette(self.app)
        table = self.query_one("#candidates-table", DataTable)
        if not self._built:
            table.cursor_type = "row"
            for label, key in (
                ("#", "index"),
                ("date", "date"),
                ("payee / narration", "payee"),
                ("amount", "amount"),
                ("dups", "dups"),
                ("status", "status"),
            ):
                table.add_column(label, key=key)
            for index in range(len(candidates)):
                table.add_row("", "", "", "", "", key=str(index))
            self._built = True
        for index, candidate in enumerate(candidates):
            status = _status_text(
                decisions.get(index, "pending"), index == cursor, palette
            )
            entry = candidate.entry
            table.update_cell(str(index), "index", str(index + 1))
            table.update_cell(str(index), "date", entry.date.isoformat())
            table.update_cell(str(index), "payee", entry.payee or entry.narration)
            table.update_cell(str(index), "amount", display_amount(candidate))
            table.update_cell(str(index), "dups", _dups_text(candidate, palette))
            table.update_cell(str(index), "status", status)

    @on(DataTable.RowHighlighted)
    def _on_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Live navigation: highlighting any row (pending or decided — ↑/↓
        or a click) immediately makes it the current candidate, so the top
        view follows. Moving cancels any pending reopen-confirm round."""
        self._pending_reopen = None
        self.on_jump(event.cursor_row)

    @on(DataTable.RowSelected)
    def _on_row_selected(self, event: DataTable.RowSelected) -> None:
        """Enter on the table: accept the highlighted pending candidate
        (= the current one, via live nav); Enter-twice reopens decided."""
        index = event.cursor_row
        if index not in self.decisions:
            self.on_accept(index)
            return
        if self._pending_reopen == index:
            self._pending_reopen = None
            self.on_reopen(index)  # confirmed: back to pending
            return
        status = self.decisions[index]
        self._pending_reopen = index
        self.notify(f"Enter again to reopen this {status} candidate.")


#: which theme variable colors each part of the rendered candidate; keys
#: are the palette names the pure render helpers consume, values are keys
#: into ``App.get_css_variables()`` — so every theme (ctrl-p → theme)
#: adapts automatically. Only plain color variables qualify (the rich
#: spans can't carry composite styles like ``auto 60%``); muted colors are
#: the alpha-blended variants. Red is reserved for warnings/errors.
TOKEN_VARIABLES: dict[str, str] = {
    "date": "text-accent",
    "key": "text-accent",
    "account": "text-secondary",
    "number": "text-warning",
    "currency": "text-warning",
    "muted": "foreground-muted",
    "success": "text-success",
    "error": "error",
    "error_muted": "error-muted",
}

#: resolved rich style strings for one render (``_tx_palette`` builds this
#: from the app's current theme; tests pass fixed values)
Palette = dict[str, str]


def _tx_palette(app: App) -> Palette:
    """Resolve :data:`TOKEN_VARIABLES` against the app's current theme.

    Values are normalized to plain ``#rrggbb`` hex (Rich spans can't take
    composite styles like ``auto 60%`` or 8-digit alpha hex); a variable
    that isn't a plain color falls back to unstyled rather than crashing.
    """
    variables = app.get_css_variables()
    palette: Palette = {}
    for name, variable in TOKEN_VARIABLES.items():
        raw = variables[variable]
        try:
            red, green, blue = Color.parse(raw).rgb
            palette[name] = f"#{red:02x}{green:02x}{blue:02x}"
        except ColorParseError:
            palette[name] = ""
    return palette


def _candidate_text(candidate: Candidate, palette: Palette) -> Text:
    """Syntax-highlighted candidate view (pure), treesitter-style.

    Colors come from ``palette`` (theme variables, see TOKEN_VARIABLES):
    dates and metadata keys, accounts, amounts and currencies; strings
    plain; annotation lines (``# from``, ``PREDICTED:``) muted, the latter
    italic. The rendered text is exactly ``format_candidate`` — only
    styles differ.
    """
    text = Text()
    for line in format_candidate(candidate).splitlines():
        if line.startswith("# from"):
            text.append(line, style=palette["muted"])
        elif line.startswith("PREDICTED:"):
            text.append(line, style=f"italic {palette['muted']}")
        else:
            position = 0
            for match in _TOKEN_RE.finditer(line):
                if match.start() > position:
                    text.append(line[position : match.start()])
                token = match.lastgroup or ""
                style = palette.get(token, "")
                if style:
                    text.append(match.group(), style=style)
                else:
                    text.append(match.group())
                position = match.end()
            text.append(line[position:])
        text.append("\n")
    return text


#: token patterns for the beancount syntax highlighting, tried in order:
#: dates before numbers (a date is digits), strings before everything
_TOKEN_RE = re.compile(
    r"""
      (?P<date>\d{4}-\d{2}-\d{2})
    | (?P<string>"(?:[^"\\]|\\.)*")
    | (?P<account>[A-Za-z][A-Za-z0-9'\-]*(?::[A-Za-z0-9'\-]+)+)
    | (?P<key>[\w-]+(?=:))
    | (?P<number>-?\d[\d,]*(?:\.\d+)?)
    | (?P<currency>\b[A-Z][A-Z0-9'^]{1,9}\b)
    """,
    re.VERBOSE,
)


class ReviewApp(App[ReviewOutcome]):
    """One candidate at a time (top) over a permanent overview panel
    (bottom); y/Enter accept, a edit accounts, n edit header, s skip,
    o toggle the panel, O open the directives viewport, d open the
    duplicate side-by-side view, t retrain, q quit."""

    CSS = """
    #progress { color: $text-muted; background: $panel; padding: 0 1; margin-bottom: 1; }
    #candidate-view { padding: 0 1; height: 1fr; overflow-y: auto; }
    #duplicates { padding: 0 1; }    OverviewPanel { height: auto; }
    #overview-label { color: $text-muted; background: $panel; padding: 0 1; margin-top: 1; }
    #candidates-table { height: auto; }
    AccountSelectScreen { background: $panel; padding: 0 1; max-height: 14; height: auto; }
    AccountSelectScreen Input, HeaderEditScreen Input {
        border: none; border-left: solid $panel; height: 1;
    }
    AccountSelectScreen Input:focus, HeaderEditScreen Input:focus { border-left: solid $primary; }
    #account-dropdown { height: auto; max-height: 10; }
    HeaderEditScreen {
        background: $panel; padding: 0 1; height: auto;
        max-height: 100%; overflow-y: auto;
    }
    #directives-dialog { width: 90%; height: 90%; border: solid $panel; padding: 0 1; }
    #directives-title { color: $text-muted; background: $panel; padding: 0 1; }
    #directives-view { height: 1fr; }
    #dups-dialog { width: 90%; height: 90%; border: solid $panel; padding: 0 1; }
    #dups-title { color: $text-muted; background: $panel; padding: 0 1; }
    #dups-view { height: 1fr; }
    .field-label { color: $text-muted; padding: 0 1; }
    """

    # Priority bindings so review keys work no matter what is focused (even
    # the overview table); while the account selector or header form is open
    # check_action blocks them so the keys go to the overlay instead.
    BINDINGS: ClassVar[BindingsList] = [
        Binding("y", "accept", "accept as-is", priority=True),
        # separate action from y: while the overview table is focused, Enter
        # belongs to the table (jump/reopen) — check_action defers it; Enter
        # accepts only when nothing (or an overlay-free view) is focused
        Binding("enter", "accept_enter", show=False, priority=True),
        Binding("a", "edit_accounts", "edit account(s)", priority=True),
        Binding("n", "edit_header", "edit payee/narration", priority=True),
        Binding("o", "overview", "overview", priority=True),
        Binding("O", "directives", "directives (Balance/Note/…)", priority=True),
        Binding("d", "duplicates", "duplicate view", priority=True),
        Binding("t", "retrain", "retrain predictor", priority=True),
        Binding("s", "skip", "skip", priority=True),
        Binding("q", "quit_loop", "quit", priority=True),
        # scroll the transaction pane when it overflows (mouse wheel works
        # too); check_action defers these while an overlay is open
        Binding("pageup", "tx_page_up", show=False, priority=True),
        Binding("pagedown", "tx_page_down", show=False, priority=True),
        Binding("ctrl+c", "quit_loop", show=False, priority=True),
    ]

    def __init__(
        self,
        candidates: tuple[Candidate, ...],
        accounts: list[str],
        predictor: AccountPredictor | None = None,
        directives: Sequence[data.Directive] = (),
    ) -> None:
        self.candidates = tuple(candidates)
        self.accounts = list(accounts)
        self.predictor = predictor
        #: importer-emitted non-transaction directives (Balance, Note, ...);
        #: shown in the top bar and reviewable via ``O`` — never decisions
        self.directives = tuple(directives)
        #: current candidate, always a pending one (None = all decided)
        self.cursor: int | None = 0 if candidates else None
        #: decisions so far, by candidate index: "accepted" | "skipped"
        self.decisions: dict[int, str] = {}
        #: decided candidate indices, in decision order
        self._accepted_ids: list[int] = []
        self._skipped_ids: list[int] = []
        self.select_active = False
        self.edit_active = False
        #: height in lines of the current transaction block (for the
        #: overview table's height cap; kept >= 3 so the pane stays usable)
        self._tx_height = 3
        # edit-queue state: FIXME account names left to rename, and the
        # choices already made for the earlier ones
        self._unknown_queue: list[str] = []
        self._chosen: list[str] = []
        #: overview visibility before an overlay opened (``None`` = no
        #: overlay open); restored when the overlay closes — ``o``'s toggle
        #: state survives an open/close round
        self._overview_hidden_by_overlay: bool | None = None
        super().__init__()

    def compose(self) -> ComposeResult:
        yield Static(id="progress")
        with CandidateView(id="candidate-view"):
            yield Static(id="tx-text")
        yield Static(id="duplicates")
        yield OverviewPanel(
            self._on_overview_jump,
            self._on_overview_reopen,
            self._on_overview_accept,
        )
        yield AccountSelectScreen(self.accounts, self._on_selector_done)
        yield HeaderEditScreen(self._on_header_done)
        yield Footer()

    def on_mount(self) -> None:
        for overlay in (AccountSelectScreen, HeaderEditScreen):
            widget = self.query_one(overlay)
            widget.display = False
            widget.disabled = True
        self._show_current()

    # -- rendering ---------------------------------------------------------

    @property
    def _current(self) -> Candidate | None:
        if self.cursor is None:
            return None
        return self.candidates[self.cursor]

    def watch_theme(self, theme: str) -> None:
        """Re-render the themed text views when the theme changes
        (ctrl-p → theme) so the syntax colors follow the new palette."""
        self.call_after_refresh(self._rerender_themed_text)

    def _rerender_themed_text(self) -> None:
        try:
            tx_text = self.query_one("#tx-text", Static)
        except NoMatches:
            return  # watcher fired before the widgets were mounted
        candidate = self._current
        if candidate is None:
            return
        tx_text.update(_candidate_text(candidate, _tx_palette(self)))
        self.query_one("#duplicates", Static).update(
            _duplicates_text(candidate, _tx_palette(self))
        )
        self.query_one("#duplicates", Static).display = bool(candidate.duplicates)
        self.query_one("#progress", Static).update(self._progress_line())
        self._refresh_overview()

    def _show_current(self) -> None:
        candidate = self._current
        if candidate is None:
            return  # unreachable in practice: _advance exits after the last
        assert self.cursor is not None
        self.query_one("#progress", Static).update(self._progress_line())
        text = _candidate_text(candidate, _tx_palette(self.app))
        self.query_one("#tx-text", Static).update(text)
        # reset the scroll to the top whenever the candidate changes
        self.query_one("#candidate-view", CandidateView).scroll_home(animate=False)
        # plain ends with "\n", so the newline count equals the line count
        self._tx_height = text.plain.count("\n")
        self.query_one("#duplicates", Static).update(
            _duplicates_text(candidate, _tx_palette(self.app))
        )
        self.query_one("#duplicates", Static).display = bool(candidate.duplicates)
        self._refresh_overview()

    def _progress_line(self) -> Text:
        """Top bar: position plus pending/accepted/skipped counts (pure).

        ``FIXME`` (pending candidates still holding a true ``Expenses:FIXME``
        posting) shows only when nonzero, in red — it is the "needs you"
        counter. ``predicted`` counts pending candidates with a pre-filled
        account worth a glance; also only when nonzero. The directive types
        (``1 Balance, 1 Note``, ...) count the importer's non-transaction
        entries (see ``O``).
        """
        total = len(self.candidates)
        pending = total - len(self.decisions)
        accepted = len(self._accepted_ids)
        skipped = len(self._skipped_ids)
        if self.cursor is None:
            head = f"all {total} reviewed"
        else:
            head = f"candidate {self.cursor + 1}/{total}"
        text = Text(head)
        text.append(f" · {pending} pending · {accepted} accepted · {skipped} skipped")
        pending_candidates = [
            candidate
            for index, candidate in enumerate(self.candidates)
            if index not in self.decisions
        ]
        fixme = sum(
            1
            for candidate in pending_candidates
            if any(
                posting.account.startswith("Expenses:FIXME")
                for posting in candidate.entry.postings
            )
        )
        predicted = sum(1 for candidate in pending_candidates if candidate.predicted)
        palette = _tx_palette(self)
        if fixme:
            text.append(f" · {fixme} FIXME", style=f"bold {palette['error']}")
        if predicted:
            text.append(f" · {predicted} predicted", style=palette["muted"])
        if self.directives:
            text.append(
                f" · {_directive_counts(self.directives)}", style=palette["muted"]
            )
        return text

    # -- global actions (guarded by check_action) ---------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # while a pushed modal screen is on top (e.g. ctrl-p's command
        # palette), review keys must not fire: the palette needs Enter to
        # select and letters to type into its search
        if len(self.screen_stack) > 1:
            return False
        # keys go to the open overlay (selector/header form) instead
        if self.select_active or self.edit_active:
            return action not in OVERLAY_ACTIONS
        # while the overview table is focused, its Enter (jump/reopen) wins —
        # `y` (also action "accept") must keep working, hence the split
        return not (action == "accept_enter" and isinstance(self.focused, DataTable))

    def action_tx_page_up(self) -> None:
        self.query_one("#candidate-view", CandidateView).scroll_page_up(animate=False)

    def action_tx_page_down(self) -> None:
        self.query_one("#candidate-view", CandidateView).scroll_page_down(animate=False)

    def action_accept(self) -> None:
        if self.cursor is None:
            return
        if self.cursor in self.decisions:
            self.notify(
                f"already {self.decisions[self.cursor]}"
                " (Enter twice on its overview row reopens it)."
            )
            return
        self._accepted_ids.append(self.cursor)
        self.decisions[self.cursor] = "accepted"
        self._advance()

    def action_accept_enter(self) -> None:
        """Enter-key accept (deferred to the overview table while focused)."""
        self.action_accept()

    def action_skip(self) -> None:
        if self.cursor is None:
            return
        if self.cursor in self.decisions:
            self.notify(
                f"already {self.decisions[self.cursor]}"
                " (Enter twice on its overview row reopens it)."
            )
            return
        self._skipped_ids.append(self.cursor)
        self.decisions[self.cursor] = "skipped"
        self._advance()

    def action_retrain(self) -> None:
        """Fold accepted candidates into the predictor (repeats are deduped)."""
        if self.predictor is None:
            return
        learned = sum(
            self.predictor.learn(self.candidates[i].entry) for i in self._accepted_ids
        )
        if learned:
            self.notify(f"learned {learned} new example(s).")
        else:
            self.notify("nothing new to learn (accept something first).")

    def action_quit_loop(self) -> None:
        self._finish()

    def action_edit_accounts(self) -> None:
        candidate = self._current
        if candidate is None:
            return
        if self.cursor in self.decisions:
            self.notify("reopen this candidate before editing (Enter twice on its row).")
            return
        unknown = candidate.unknown_posting_accounts()
        if not unknown:
            self.notify("nothing to edit (no editable postings).")
            return
        self._unknown_queue = list(unknown)
        self._chosen = []
        self._open_selector()

    def action_edit_header(self) -> None:
        candidate = self._current
        if candidate is None:
            return
        if self.cursor in self.decisions:
            self.notify("reopen this candidate before editing (Enter twice on its row).")
            return
        self.edit_active = True
        # the panel yields the screen (and leaves the focus chain) while
        # an overlay owns it
        self._hide_overview_for_overlay()
        self.query_one(OverviewPanel).disabled = True
        screen = self.query_one(HeaderEditScreen)
        screen.display = True
        screen.disabled = False
        # cap the form to the space above the footer (progress bar, its
        # margin, the transaction pane's minimum row and the footer): on
        # very small screens it scrolls internally instead of clipping
        screen.styles.max_height = max(1, self.size.height - 4)
        screen.reset(candidate)

    def action_overview(self) -> None:
        """Toggle the overview panel's visibility (it is permanent by default)."""
        panel = self.query_one(OverviewPanel)
        panel.display = not panel.display
        self._refocus_table()  # focused when shown, blurred when hidden

    def action_directives(self) -> None:
        """Open the read-only viewport over the importer's directives."""
        if not self.directives:
            self.notify("nothing to show (the importers extracted only transactions).")
            return
        self.push_screen(DirectivesModal(self.directives))

    def action_duplicates(self) -> None:
        """Open the side-by-side view over the current candidate's
        potential duplicates."""
        candidate = self._current
        if candidate is None or not candidate.duplicates:
            self.notify("no potential duplicates for this candidate.")
            return
        self.push_screen(DupModal(candidate.duplicates))

    def _advance(self) -> None:
        """Move to the next pending candidate after the current one (cyclic
        — wraps around at the end of the list); exit if none is left."""
        assert self.cursor is not None
        total = len(self.candidates)
        for offset in range(1, total + 1):
            index = (self.cursor + offset) % total
            if index not in self.decisions:
                self.cursor = index
                # the table cursor follows (its RowHighlighted echo is
                # inert: the jump handler ignores the current row)
                self.query_one("#candidates-table", DataTable).move_cursor(
                    row=index, column=0
                )
                self._show_current()
                return
        self.cursor = None
        # refresh the top bar and the overview for the final frame
        self.query_one("#progress", Static).update(self._progress_line())
        self._refresh_overview()
        self._finish()

    def _finish(self) -> None:
        self.exit(
            ReviewOutcome(
                accepted=tuple(self.candidates[i] for i in self._accepted_ids),
                skipped=tuple(self.candidates[i] for i in self._skipped_ids),
            )
        )

    # -- account editing ----------------------------------------------------

    def _hide_overview_for_overlay(self) -> None:
        """Hide the overview panel while an overlay (selector/header form)
        owns the screen.

        The overlay must stay fully visible on small screens too — the
        table would otherwise squeeze it below the footer. The previous
        visibility is remembered (``o`` may have hidden it already) and
        restored by :meth:`_restore_overview_after_overlay`.
        """
        panel = self.query_one(OverviewPanel)
        if self._overview_hidden_by_overlay is None:
            self._overview_hidden_by_overlay = panel.display
        panel.display = False

    def _restore_overview_after_overlay(self) -> None:
        """Give the overview panel its pre-overlay visibility back."""
        if self._overview_hidden_by_overlay is None:
            return  # no overlay was open (defensive)
        self.query_one(OverviewPanel).display = self._overview_hidden_by_overlay
        self._overview_hidden_by_overlay = None

    def _open_selector(self) -> None:
        candidate = self._current
        assert candidate is not None  # callers guard this
        predictions = (
            self.predictor(candidate.entry, candidate.account)
            if self.predictor is not None
            else ()
        )
        total = len(self._unknown_queue) + len(self._chosen)
        label = f"posting {len(self._chosen) + 1}/{total}:"
        self.select_active = True
        # the panel yields the screen (and leaves the focus chain) while
        # an overlay owns it
        self._hide_overview_for_overlay()
        self.query_one(OverviewPanel).disabled = True
        selector = self.query_one(AccountSelectScreen)
        selector.display = True
        selector.disabled = False
        selector.reset(label, tuple(account for account, _ in predictions))

    def _close_selector(self) -> None:
        self.select_active = False
        selector = self.query_one(AccountSelectScreen)
        # disabled: its bindings (escape/ctrl-c…) must not fire while hidden
        selector.disabled = True
        selector.display = False
        self.query_one(OverviewPanel).disabled = False  # back in the focus chain
        self._restore_overview_after_overlay()
        self._refocus_table()

    def _refocus_table(self) -> None:
        """Focus the overview table again after an overlay closes.

        The table owns ↑/↓/Enter; leaving focus nowhere would leave the list
        dead until the user clicks. When the panel is hidden (o), blur."""
        panel = self.query_one(OverviewPanel)
        if panel.display:
            self.query_one("#candidates-table", DataTable).focus()
        else:
            self.set_focus(None)

    def _on_selector_done(self, chosen: str | None) -> None:
        """Record one selection and continue the queue (UI edge)."""
        self._close_selector()
        current_name = self._unknown_queue.pop(0)
        # cancel keeps the posting's current (FIXME) name
        self._chosen.append(chosen if chosen is not None else current_name)
        if self._unknown_queue:
            self._open_selector()
        else:
            self._apply_chosen()

    def _apply_chosen(self) -> None:
        candidate = self._current
        if candidate is None:
            return
        edited = candidate.with_unknown_accounts(self._chosen)
        self.candidates = tuple(
            edited if i == self.cursor else c for i, c in enumerate(self.candidates)
        )
        self._show_current()

    # -- header editing -----------------------------------------------------

    def _close_header(self) -> None:
        self.edit_active = False
        screen = self.query_one(HeaderEditScreen)
        # disabled: its bindings (escape/ctrl-c…) must not fire while hidden
        screen.disabled = True
        screen.display = False
        self.query_one(OverviewPanel).disabled = False  # back in the focus chain
        self._restore_overview_after_overlay()
        self._refocus_table()

    def _on_header_done(self, fields: tuple[str, str, str, str] | None) -> None:
        """Apply (or discard) an edited header and return to review."""
        self._close_header()
        if fields is None:
            return  # cancelled: keep the current header
        payee, narration, tags, links = fields
        candidate = self._current
        if candidate is None:
            return
        edited = candidate.with_header(payee, narration, tags, links)
        self.candidates = tuple(
            edited if i == self.cursor else c for i, c in enumerate(self.candidates)
        )
        self._show_current()

    # -- overview ------------------------------------------------------------

    def _refresh_overview(self) -> None:
        """Rebuild the permanent panel's table from the current state."""
        self.query_one(OverviewPanel).reset(
            self.candidates, self.decisions, self.cursor, tx_height=self._tx_height
        )

    def _on_overview_reopen(self, index: int) -> None:
        """Move a decided candidate back to pending for re-editing."""
        status = self.decisions.pop(index, None)
        if status is None:
            return  # unreachable: the panel only reopens decided rows
        ids = self._accepted_ids if status == "accepted" else self._skipped_ids
        ids.remove(index)
        self.cursor = index
        self._show_current()

    def _on_overview_jump(self, index: int) -> None:
        """Make candidate ``index`` the current one (pending or decided —
        decided rows are shown read-only until reopened)."""
        if index == self.cursor:
            return  # already current (e.g. the table echo of our own reset)
        self.cursor = index
        self._show_current()

    def _on_overview_accept(self, index: int) -> None:
        """Accept candidate ``index`` from the overview table (Enter)."""
        if index not in self.decisions and index != self.cursor:
            self.cursor = index  # accept the highlighted one
            self._show_current()
        self.action_accept()


def run_review(
    candidates: tuple[Candidate, ...],
    accounts: list[str],
    predictor: AccountPredictor | None = None,
    directives: Sequence[data.Directive] = (),
) -> ReviewOutcome:
    """Run the interactive review; returns the user's decisions.

    The only entry point ``cli.py`` needs: it keeps the Textual app (and the
    terminal takeover) inside the ui package. ``predictor`` (engine, optional)
    supplies the accounts floated to the top of the selector's empty-query
    dropdown. ``directives`` (engine, optional) are the importer's
    non-transaction entries — counted in the top bar, viewable with ``O``;
    they are never decisions.
    """
    app: ReviewApp = ReviewApp(candidates, accounts, predictor, directives)
    outcome = app.run()
    if outcome is None:
        # the app was killed before finishing (e.g. SIGINT during startup)
        return ReviewOutcome(accepted=(), skipped=())
    return outcome
