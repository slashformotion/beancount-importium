"""Headless integration tests for the Textual review UI.

Uses Textual's ``Pilot``/``run_test`` to drive the real app (real layout,
focus, bindings) with injected key presses — no terminal needed. Covers the
SPEC §6 review keybinds and the full account-selector state machine.
"""

from __future__ import annotations

import datetime
import unittest
from dataclasses import replace
from decimal import Decimal

from beancount.core import amount, data, flags
from rich.text import Text
from textual.widgets import DataTable, Footer, Input, OptionList, Static

from importium.engine.candidates import (
    Candidate,
    format_candidate,
    set_unknown_accounts,
)
from importium.engine.dup_check import DuplicateWarning
from importium.engine.predict import make_predictor
from importium.ui.textual_app import (
    MAX_SUGGESTIONS,
    CandidateView,
    DirectivesModal,
    DupModal,
    HeaderEditScreen,
    OverviewPanel,
    ReviewApp,
    _candidate_text,
    _side_by_side,
    _tx_palette,
)

ACCOUNTS = sorted(
    [
        "Assets:Bourso:Checking",
        "Expenses:Coffee",
        "Expenses:Drinks:Coffee",
        "Expenses:Groceries",
        "Expenses:Housing:Rent",
        "Expenses:Transport",
    ]
)

KNOWN = "Assets:Bourso:Checking"
FIXME = "Expenses:FIXME"


def _make_candidate(filename: str, fixme_accounts: list[str]) -> Candidate:
    """One extracted-style transaction: known account + FIXME postings."""
    postings = [
        data.Posting(
            KNOWN, amount.Amount(Decimal("-4.50"), "EUR"), None, None, None, {}
        )
    ]
    for name in fixme_accounts:
        postings.append(
            data.Posting(
                name, amount.Amount(Decimal("4.50"), "EUR"), None, None, None, {}
            )
        )
    entry = data.Transaction(
        meta={},
        date=datetime.date(2026, 11, 1),
        flag=flags.FLAG_OKAY,
        payee="CAFE",
        narration="VIR INST CAFE",
        tags=frozenset(),
        links=frozenset(),
        postings=postings,
    )
    return Candidate(entry=entry, filename=filename, account=KNOWN)


def _candidates(
    count: int, fixme_accounts: list[str] | None = None
) -> tuple[Candidate, ...]:
    names = fixme_accounts if fixme_accounts is not None else [FIXME]
    return tuple(_make_candidate(f"inbox/x{i}.pdf", names) for i in range(count))


def _distinct_candidates(count: int) -> tuple[Candidate, ...]:
    """Candidates with distinguishable narrations (``TX 0``, ``TX 1``, …)."""
    base = _make_candidate("inbox/x0.pdf", [FIXME])
    return tuple(
        replace(base, entry=base.entry._replace(narration=f"TX {i}"))
        for i in range(count)
    )


def _directives() -> tuple[data.Directive, ...]:
    """Two importer-emitted directives (a Balance and a Note)."""
    return (
        data.Balance(
            {},
            datetime.date(2026, 1, 1),
            KNOWN,
            amount.Amount(Decimal("1234.56"), "EUR"),
            None,
            None,
        ),
        data.Note(
            {},
            datetime.date(2026, 1, 1),
            KNOWN,
            "closing balance confirmed",
            frozenset(),
            frozenset(),
        ),
    )


def _journal_tx(payee: str, source: str, target: str) -> data.Transaction:
    """A two-posting journal transaction for the predictor's history."""
    return data.Transaction(
        meta={},
        date=datetime.date(2026, 11, 1),
        flag=flags.FLAG_OKAY,
        payee=payee,
        narration="",
        tags=frozenset(),
        links=frozenset(),
        postings=[
            data.Posting(
                source, amount.Amount(Decimal("-4.50"), "EUR"), None, None, None, {}
            ),
            data.Posting(
                target, amount.Amount(Decimal("4.50"), "EUR"), None, None, None, {}
            ),
        ],
    )


def _rendered(widget: Static) -> str:
    """Plain text content of a Static, for assertions."""
    content = widget.render()
    plain = getattr(content, "plain", None)
    return plain if isinstance(plain, str) else str(content)


class ReviewAppTest(unittest.IsolatedAsyncioTestCase):
    async def test_accept_skip_quit_flow(self) -> None:
        app = ReviewApp(_candidates(3), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("y")  # candidate 1 → accepted
            await pilot.press("s")  # candidate 2 → skipped
            await pilot.press("q")  # candidate 3 → unreviewed
        assert app.return_value is not None
        assert len(app.return_value.accepted) == 1
        assert len(app.return_value.skipped) == 1

    async def test_enter_accepts(self) -> None:
        """Enter accepts when the overview table is not focused."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            app.set_focus(None)  # the table grabs initial focus otherwise
            await pilot.press("enter")  # exits: last candidate reviewed
        assert app.return_value is not None
        assert len(app.return_value.accepted) == 1

    async def test_enter_accepts_on_overview_table(self) -> None:
        """Enter on the focused table accepts the highlighted pending row
        (alternative to y), advancing like y does."""
        app = ReviewApp(_candidates(3), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")  # accepts candidate 1
            assert app.decisions == {0: "accepted"}
            assert app.cursor == 1  # advanced, like y
            await pilot.press("down")  # highlight candidate 3
            assert app.cursor == 2
            await pilot.press("enter")  # accepts candidate 3
            assert app.decisions == {0: "accepted", 2: "accepted"}
            assert app.cursor == 1  # wrapped to the only pending one
            await pilot.press("enter")  # accepts the last one
            assert len(app.decisions) == 3
        assert app.return_value is not None
        assert len(app.return_value.accepted) == 3

    async def test_candidate_and_duplicates_rendered(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)):
            assert "VIR INST CAFE" in _rendered(app.query_one("#tx-text", Static))
            assert "# from inbox/x0.pdf" in _rendered(app.query_one("#tx-text", Static))
            # no duplicates in this fixture
            assert _rendered(app.query_one("#duplicates", Static)) == ""
            assert "candidate 1/1" in _rendered(app.query_one("#progress", Static))

    async def test_duplicate_warning_shows_journal_location(self) -> None:
        """Each DUPLICATE: line is followed by the journal file:line."""
        dup, _clean = _candidates(2)
        journal_tx = dup.entry._replace(
            meta={"filename": "ledger/tx_import.beancount", "lineno": 42}
        )
        dup = replace(
            dup,
            duplicates=(
                DuplicateWarning(
                    candidate=dup.entry, journal_transaction=journal_tx, reason="amount"
                ),
            ),
        )
        app = ReviewApp((dup, _clean), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            rendered = _rendered(app.query_one("#duplicates", Static))
            assert "DUPLICATE: same amount" in rendered
            assert "ledger/tx_import.beancount:42" in rendered
            await pilot.press("q")

    async def test_edit_flow(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")  # opens the selector over the FIXME posting
            dropdown = app.screen.query_one("#account-dropdown", OptionList)
            # ≤MAX_SUGGESTIONS suggestions visible immediately on an empty query
            assert 0 < dropdown.option_count <= MAX_SUGGESTIONS
            await pilot.press("c", "o", "f")  # type to filter (live)
            assert 0 < dropdown.option_count <= MAX_SUGGESTIONS
            assert dropdown.highlighted is not None
            first = dropdown.get_option_at_index(dropdown.highlighted).prompt
            assert "Coffee" in str(first)
            await pilot.press("tab")  # take the suggestion into the input
            assert "Coffee" in app.screen.query_one("#account-input", Input).value
            await pilot.press("enter")  # two-phase confirm: prefill round
            await pilot.press("enter")  # commit
            assert not app.select_active
            view = _rendered(app.query_one("#tx-text", Static))
            assert "FIXME" not in view
            await pilot.press("y")  # then accept
        assert app.return_value is not None
        accepted = app.return_value.accepted[0]
        assert accepted.entry.postings[1].account == "Expenses:Coffee"

    async def test_right_takes_suggestion(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press("c", "o", "f")
            await pilot.press("right")
            assert "Coffee" in app.screen.query_one("#account-input", Input).value

    async def test_arrow_keys_move_highlight(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            dropdown = app.screen.query_one("#account-dropdown", OptionList)
            assert dropdown.highlighted == 0
            await pilot.press("down")
            assert dropdown.highlighted == 1
            await pilot.press("down", "down")
            assert dropdown.highlighted == 3
            await pilot.press("up")
            assert dropdown.highlighted == 2
            # j/k are NOT navigation: they type into the filter
            await pilot.press("j", "k")
            assert app.screen.query_one("#account-input", Input).value == "jk"

    async def test_enter_takes_highlighted_suggestion(self) -> None:
        """Enter on a highlighted suggestion = Tab + confirm round."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press("c", "o", "f")  # top match: a Coffee account
            await pilot.press("down", "down")  # move to another match
            dropdown = app.screen.query_one("#account-dropdown", OptionList)
            assert dropdown.highlighted is not None
            highlighted = str(dropdown.get_option_at_index(dropdown.highlighted).prompt)
            await pilot.press("enter")  # takes the highlighted suggestion
            assert app.screen.query_one("#account-input", Input).value == highlighted
            await pilot.press("enter")  # confirm round commits
            assert not app.select_active
            await pilot.press("y")
        assert app.return_value is not None
        assert app.return_value.accepted[0].entry.postings[1].account == highlighted

    async def test_enter_with_full_name_ignores_suggestion(self) -> None:
        """Typed full account name (with ':') wins over the dropdown."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press(
                "E",
                "x",
                "p",
                "e",
                "n",
                "s",
                "e",
                "s",
                ":",
                "N",
                "e",
                "w",
                "T",
                "h",
                "i",
                "n",
                "g",
            )
            await pilot.press("enter")  # prefill round with the typed name
            typed = app.screen.query_one("#account-input", Input)
            assert typed.value == "Expenses:NewThing"
            await pilot.press("enter")  # commits the typed name
            await pilot.press("y")
        assert app.return_value is not None
        assert app.return_value.accepted[0].entry.postings[1].account == (
            "Expenses:NewThing"
        )

    async def test_invalid_name_rejected(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            # reach the confirm round with a full name, then make it invalid
            await pilot.press("E", "x", "p", "e", "n", "s", "e", "s", ":")
            await pilot.press("C", "o", "f", "f", "e", "e")
            await pilot.press("enter")  # prefill round (full name typed)
            # replace the selection with a colonless name
            await pilot.press("ctrl+shift+a", "n", "o", "p", "e")
            await pilot.press("enter")  # confirm attempt → rejected
            assert app.select_active, "invalid name keeps the selector open"
            assert app.screen.query_one("#account-input", Input).value == "nope"
            await pilot.press("escape")  # cancel keeps FIXME
            assert not app.select_active
            await pilot.press("s")
        assert app.return_value is not None
        assert app.return_value.skipped[0].entry.postings[1].account == FIXME

    async def test_escape_keeps_fixme_without_typing(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press("escape")  # cancel immediately
            assert not app.select_active
            await pilot.press("y")
        assert app.return_value is not None
        assert app.return_value.accepted[0].entry.postings[1].account == FIXME

    async def test_ctrl_c_cancels_selector(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press("ctrl+c")  # cancels, keeps FIXME (not copy)
            assert not app.select_active
            await pilot.press("s")
        assert app.return_value is not None
        assert app.return_value.skipped[0].entry.postings[1].account == FIXME

    async def test_header_form_fully_visible_on_small_screen(self) -> None:
        """On small screens the whole form stays above the footer: no
        clipped fields (the overview panel yields the room)."""
        for rows in (20, 14, 12):
            app = ReviewApp(_candidates(2), ACCOUNTS)
            async with app.run_test(size=(80, rows)) as pilot:
                await pilot.press("n")
                form = app.query_one(HeaderEditScreen)
                footer = app.query_one(Footer)
                assert form.region.y + form.region.height <= footer.region.y, rows
                for name in HeaderEditScreen.FIELDS:
                    field = app.query_one(f"#field-{name}", Input)
                    assert field.region.y + field.region.height <= app.size.height
                assert not app.query_one(OverviewPanel).display  # panel hidden
                await pilot.press("escape")  # cancel
                assert app.query_one(OverviewPanel).display  # restored
                await pilot.press("s")

    async def test_overview_hidden_while_overlay_open(self) -> None:
        """The overview panel is hidden while the selector or the header
        form is open and restored on close; a prior `o` toggle survives."""
        app = ReviewApp(_candidates(2), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            panel = app.query_one(OverviewPanel)
            await pilot.press("a")
            assert not panel.display
            await pilot.press("escape")
            assert panel.display
            await pilot.press("n")
            assert not panel.display
            await pilot.press("escape")
            assert panel.display
            # an `o` toggle made before an overlay survives the round trip
            await pilot.press("o")
            assert not panel.display
            await pilot.press("a")
            assert not panel.display
            await pilot.press("escape")
            assert not panel.display  # still hidden, as before the overlay
            await pilot.press("o")  # show it again
            await pilot.press("s")

    async def test_selector_fits_on_small_screen(self) -> None:
        """The account selector (label + input + dropdown) stays fully
        visible above the footer on a small screen."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 14)) as pilot:
            await pilot.press("a")
            selector = app.query_one("AccountSelectScreen")
            footer = app.query_one(Footer)
            assert selector.region.y + selector.region.height <= footer.region.y
            input_widget = app.query_one("#account-input", Input)
            assert input_widget.region.y + input_widget.region.height <= (
                app.size.height
            )
            await pilot.press("escape")
            await pilot.press("s")

    async def test_keys_type_into_selector_input(self) -> None:
        """While the selector is open, y/s/q/a must type, not act."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press("E", "x", "p")  # includes 'x' (unbound) and 'p'
            await pilot.press("escape")
            await pilot.press("s")
        assert app.return_value is not None
        assert len(app.return_value.skipped) == 1  # 'a' did not re-open selector

    async def test_multiple_unknown_postings_queue(self) -> None:
        app = ReviewApp(_candidates(1, fixme_accounts=[FIXME, FIXME]), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            label = _rendered(app.screen.query_one("#selector-label", Static))
            assert "1/2" in label
            # first FIXME → Expenses:Coffee (Tab + two-phase confirm)
            await pilot.press("c", "o", "f", "tab", "enter", "enter")
            assert app.select_active, "second posting reopens the selector"
            label2 = _rendered(app.screen.query_one("#selector-label", Static))
            assert "2/2" in label2
            await pilot.press("escape")  # second FIXME stays Expenses:FIXME
            assert not app.select_active
            view = _rendered(app.query_one("#tx-text", Static))
            assert "Expenses:Coffee" in view and "FIXME" in view
            await pilot.press("y")
        assert app.return_value is not None
        postings = app.return_value.accepted[0].entry.postings
        assert postings[1].account == "Expenses:Coffee"
        assert postings[2].account == FIXME

    async def test_new_account_accepted_without_confirmation(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press(
                "E",
                "x",
                "p",
                "e",
                "n",
                "s",
                "e",
                "s",
                ":",
                "N",
                "e",
                "w",
                "T",
                "h",
                "i",
                "n",
                "g",
            )
            await pilot.press("enter", "enter")
            assert not app.select_active
            await pilot.press("y")
        assert app.return_value is not None
        assert app.return_value.accepted[0].entry.postings[1].account == (
            "Expenses:NewThing"
        )

    async def test_unbound_key_does_nothing(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("z")  # unbound: no action, still on candidate 1
            assert app.cursor == 0
            await pilot.press("y")
        assert app.return_value is not None
        assert len(app.return_value.accepted) == 1

    async def test_header_edit_flow(self) -> None:
        """`n` opens a prefilled form; Enter saves, view re-renders."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("n")
            assert app.edit_active
            payee = app.screen.query_one("#field-payee", Input)
            narration = app.screen.query_one("#field-narration", Input)
            assert payee.value == "CAFE"
            assert narration.value == "VIR INST CAFE"
            # edit the narration (Tab moves payee → narration)
            await pilot.press("tab")
            await pilot.press("ctrl+shift+a", "B", "A", "K", "E", "R", "Y")
            await pilot.press("enter")  # saves from any field
            assert not app.edit_active
            view = _rendered(app.query_one("#tx-text", Static))
            assert "BAKERY" in view
            await pilot.press("y")
        assert app.return_value is not None
        entry = app.return_value.accepted[0].entry
        assert entry.payee == "CAFE"
        assert entry.narration == "BAKERY"

    async def test_header_edit_tags_links(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("n")
            app.screen.query_one("#field-payee", Input).value = ""
            app.screen.query_one("#field-tags", Input).value = "trip, food "
            app.screen.query_one("#field-links", Input).value = "receipt-1"
            await pilot.press("enter")
            assert not app.edit_active
            await pilot.press("y")
        assert app.return_value is not None
        entry = app.return_value.accepted[0].entry
        assert entry.payee is None  # cleared payee → no payee
        assert entry.tags == frozenset({"trip", "food"})
        assert entry.links == frozenset({"receipt-1"})

    async def test_header_edit_cancel_keeps_header(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("n")
            await pilot.press("escape")
            assert not app.edit_active
            await pilot.press("y")
        assert app.return_value is not None
        entry = app.return_value.accepted[0].entry
        assert entry.payee == "CAFE"
        assert entry.narration == "VIR INST CAFE"

    async def test_header_edit_requires_payee_or_narration(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("n")
            for name in ("payee", "narration"):
                app.screen.query_one(f"#field-{name}", Input).value = ""
            await pilot.press("enter")  # rejected: form stays open
            assert app.edit_active
            await pilot.press("escape")  # cancel out
            assert not app.edit_active
            await pilot.press("y")
        assert app.return_value is not None
        # nothing changed
        assert app.return_value.accepted[0].entry.narration == "VIR INST CAFE"

    async def test_keys_type_into_header_form(self) -> None:
        """While the header form is open, y/s/q must type, not act."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("n")
            await pilot.press("y", "s", "q")  # typed into the payee field
            assert app.screen.query_one("#field-payee", Input).value == "ysq"
            await pilot.press("escape")
            await pilot.press("s")
        assert app.return_value is not None
        assert len(app.return_value.skipped) == 1

    async def test_header_edit_arrows_cycle_fields(self) -> None:
        """↑/↓ move between fields like Tab/Shift+Tab (wrapping)."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("n")
            assert app.screen.focused is not None
            assert app.screen.focused.id == "field-payee"
            await pilot.press("down")
            assert app.screen.focused.id == "field-narration"
            await pilot.press("down", "down")
            assert app.screen.focused.id == "field-links"
            await pilot.press("down")  # wraps around to the first field
            assert app.screen.focused.id == "field-payee"
            await pilot.press("up")
            assert app.screen.focused.id == "field-links"  # wrap backwards
            await pilot.press("escape")
            await pilot.press("s")

    async def test_header_edit_rejects_tags_with_spaces(self) -> None:
        """Tags/links are beancount tokens: spaces are rejected, form stays."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("n")
            app.screen.query_one("#field-tags", Input).value = "trip food"
            await pilot.press("enter")
            assert app.edit_active  # rejected: the form stays open
            await pilot.press("escape")  # cancel: nothing changes
            assert not app.edit_active
            await pilot.press("y")
        assert app.return_value is not None
        assert app.return_value.accepted[0].entry.tags == frozenset()

    async def test_enter_on_empty_query_takes_highlight(self) -> None:
        """Arrows then Enter without typing any filter takes the highlight."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press("down", "down")  # no typing: just move highlight
            dropdown = app.screen.query_one("#account-dropdown", OptionList)
            assert dropdown.highlighted is not None
            highlighted = str(dropdown.get_option_at_index(dropdown.highlighted).prompt)
            await pilot.press("enter")  # takes the highlighted suggestion
            assert app.screen.query_one("#account-input", Input).value == highlighted
            await pilot.press("enter")  # confirm round commits
            assert not app.select_active
            await pilot.press("y")
        assert app.return_value is not None
        assert app.return_value.accepted[0].entry.postings[1].account == highlighted

    async def test_command_palette_keys_not_stolen(self) -> None:
        """ctrl-p opens Textual's palette; review keys must not fire there."""
        app = ReviewApp(_candidates(2), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("ctrl+p")
            assert len(app.screen_stack) > 1  # palette is a pushed screen
            await pilot.press("y", "s")  # type into the palette search
            assert len(app.decisions) == 0  # no candidate was reviewed
            await pilot.press("enter")  # selects in the palette, no accept
            assert len(app.decisions) == 0
            while len(app.screen_stack) > 1:  # close palette (and sub-screens)
                await pilot.press("escape")
            await pilot.press("y", "y")  # review works again
        assert app.return_value is not None
        assert len(app.return_value.accepted) == 2

    async def test_predictor_reorders_empty_query_suggestions(self) -> None:
        """Empty query: predicted account first; typing: plain fuzzy."""
        predictor = make_predictor(
            [_journal_tx("CARTE QUICK BEAULIEU", KNOWN, "Expenses:Transport")]
        )
        app = ReviewApp(_candidates(1), ACCOUNTS, predictor)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            dropdown = app.screen.query_one("#account-dropdown", OptionList)
            first = str(dropdown.get_option_at_index(0).prompt)
            assert first == "Expenses:Transport"  # prediction, not alphabetical
            await pilot.press("c", "o", "f")  # typing: fuzzy takes over
            first_typed = str(dropdown.get_option_at_index(0).prompt)
            assert "Coffee" in first_typed
            await pilot.press("escape")
            await pilot.press("s")

    async def test_t_retrains_predictor_on_accepted(self) -> None:
        """`t` folds accepted (FIXME-named) candidates into the predictor."""
        predictor = make_predictor([])
        app = ReviewApp(_candidates(2), ACCOUNTS, predictor)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("t")  # nothing accepted yet
            assert len(predictor) == 0
            # accept candidate 1 with the FIXME named (a → Coffee → y)
            await pilot.press("a", "c", "o", "f", "tab", "enter", "enter")
            assert not app.select_active
            await pilot.press("y")
            await pilot.press("t")
            assert len(predictor) == 2  # both posting directions learned
            await pilot.press("t")  # nothing new since the last retrain
            assert len(predictor) == 2
            await pilot.press("s")  # skipped candidates teach nothing
        assert app.return_value is not None
        assert len(predictor) == 2

    async def test_predicted_fill_displayed_and_editable(self) -> None:
        """A predicted fill shows a PREDICTED line; `a` edits it, Escape keeps."""
        base = _make_candidate("inbox/x0.pdf", [FIXME])
        filled = replace(
            base,
            entry=set_unknown_accounts(base.entry, ["Expenses:Coffee"]),
            predicted=("Expenses:Coffee",),
        )
        app = ReviewApp((filled,), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            view = _rendered(app.query_one("#tx-text", Static))
            assert "PREDICTED: Expenses:Coffee" in view  # never silent
            assert "FIXME" not in view
            await pilot.press("a")  # predicted postings are editable
            assert app.select_active
            await pilot.press("escape")  # cancel keeps the prediction
            assert not app.select_active
            assert "Expenses:Coffee" in _rendered(app.query_one("#tx-text", Static))
            await pilot.press("y")
        assert app.return_value is not None
        assert app.return_value.accepted[0].entry.postings[1].account == (
            "Expenses:Coffee"
        )

    async def test_predicted_fill_can_be_changed(self) -> None:
        base = _make_candidate("inbox/x0.pdf", [FIXME])
        filled = replace(
            base,
            entry=set_unknown_accounts(base.entry, ["Expenses:Coffee"]),
            predicted=("Expenses:Coffee",),
        )
        app = ReviewApp((filled,), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press("g", "r", "o", "c")  # fuzzy: Groceries
            await pilot.press("tab", "enter", "enter")
            assert not app.select_active
            await pilot.press("y")
        assert app.return_value is not None
        accepted = app.return_value.accepted[0]
        assert accepted.entry.postings[1].account == "Expenses:Groceries"
        assert accepted.predicted == ("Expenses:Coffee",)  # provenance kept

    async def test_chosen_account_can_be_changed_again(self) -> None:
        """An account chosen via `a` is not final: `a` reopens the selector
        for it and a new choice replaces it."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press("c", "o", "f", "tab", "enter", "enter")  # → Coffee
            assert not app.select_active
            assert "Expenses:Coffee" in _rendered(app.query_one("#tx-text", Static))
            await pilot.press("a")  # the chosen account is editable again
            assert app.select_active, "a chosen account must be changeable"
            await pilot.press("g", "r", "o", "c", "tab", "enter", "enter")
            assert not app.select_active
            assert "Expenses:Groceries" in _rendered(app.query_one("#tx-text", Static))
            await pilot.press("y")
        assert app.return_value is not None
        assert app.return_value.accepted[0].entry.postings[1].account == (
            "Expenses:Groceries"
        )

    async def test_reedit_cancel_keeps_chosen_account(self) -> None:
        """Cancelling a re-edit keeps the account chosen earlier."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await pilot.press("c", "o", "f", "tab", "enter", "enter")  # → Coffee
            await pilot.press("a")  # reopen for the chosen account
            assert app.select_active
            await pilot.press("escape")  # cancel keeps the chosen name
            assert not app.select_active
            await pilot.press("y")
        assert app.return_value is not None
        assert app.return_value.accepted[0].entry.postings[1].account == (
            "Expenses:Coffee"
        )

    async def test_a_without_editable_postings_notifies(self) -> None:
        """A candidate with no FIXME/predicted/chosen posting keeps `a`
        inert — plain postings are not editable."""
        plain = Candidate(
            entry=_make_candidate("inbox/x0.pdf", []).entry,
            filename="inbox/x0.pdf",
            account=KNOWN,
        )
        app = ReviewApp((plain,), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            assert not app.select_active
            await pilot.press("y")
        assert app.return_value is not None
        assert app.return_value.accepted[0].entry.postings[0].account == KNOWN

    def _spans_with_style(self, text: Text, style: str) -> list[str]:
        return [
            text.plain[span.start : span.end]
            for span in text.spans
            if span.style == style
        ]

    def _unstyled_text(self, text: Text) -> str:
        """All text not covered by a styled span (pure)."""
        parts: list[str] = []
        position = 0
        for span in sorted(text.spans, key=lambda s: s.start):
            if span.start > position:
                parts.append(text.plain[position : span.start])
            position = max(position, span.end)
        parts.append(text.plain[position:])
        return "".join(parts)

    async def test_syntax_highlighting(self) -> None:
        """Beancount tokens get theme-variable colors; text is unchanged."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)):
            candidate = app._current
            assert candidate is not None
            palette = _tx_palette(app)
            text = _candidate_text(candidate, palette)
            assert text.plain.strip() == format_candidate(candidate).strip()
            assert "2026-11-01" in self._spans_with_style(text, palette["date"])
            unstyled = self._unstyled_text(text)
            assert '"CAFE"' in unstyled  # payee string is unstyled
            assert "VIR INST CAFE" in unstyled
            accounts = self._spans_with_style(text, palette["account"])
            assert "Assets:Bourso:Checking" in accounts
            assert "Expenses:FIXME" in accounts
            numbers = self._spans_with_style(text, palette["number"])
            assert "-4.50" in numbers and "4.50" in numbers
            assert "EUR" in numbers  # currency shares the amount's color

    async def test_predicted_line_rendered_with_score(self) -> None:
        base = _make_candidate("inbox/x0.pdf", [FIXME])
        filled = replace(
            base,
            entry=set_unknown_accounts(base.entry, ["Expenses:Coffee"]),
            predicted=("Expenses:Coffee",),
            prediction_score=0.62,
        )
        app = ReviewApp((filled,), ACCOUNTS)
        async with app.run_test(size=(80, 24)):
            view = _rendered(app.query_one("#tx-text", Static))
            assert "PREDICTED: Expenses:Coffee (62%)" in view
            assert "FIXME" not in view

    async def test_progress_line_counts(self) -> None:
        """The top bar tracks pending/accepted/skipped, FIXME and predicted."""
        app = ReviewApp(_candidates(3), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            progress = _rendered(app.query_one("#progress", Static))
            assert "candidate 1/3" in progress
            assert "3 pending · 0 accepted · 0 skipped" in progress
            assert "3 FIXME" in progress  # fixture candidates all hold FIXME
            await pilot.press("y")
            progress = _rendered(app.query_one("#progress", Static))
            assert "2 pending · 1 accepted · 0 skipped" in progress
            await pilot.press("s")
            progress = _rendered(app.query_one("#progress", Static))
            assert "1 pending · 1 accepted · 1 skipped" in progress
            await pilot.press("y")
            progress = _rendered(app.query_one("#progress", Static))
            assert "all 3 reviewed" in progress
            assert "2 accepted · 1 skipped" in progress

    async def test_dups_column_shows_duplicate_count(self) -> None:
        """Candidates with potential duplicates get ``N potential`` (bold
        red) in the dups column; clean ones get an empty cell."""
        clean, dup = _candidates(2)
        warning = DuplicateWarning(
            candidate=dup.entry, journal_transaction=dup.entry, reason="amount"
        )
        dup = replace(dup, duplicates=(warning,))
        app = ReviewApp((clean, dup), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.screen.query_one("#candidates-table", DataTable)
            assert str(table.get_row("0")[4]) == ""  # dups column, clean
            assert str(table.get_row("1")[4]) == "1 potential"
            await pilot.press("q")

    async def test_overview_table_updates_in_place(self) -> None:
        """Jumping/deciding updates cells without rebuilding the table."""
        app = ReviewApp(_candidates(3), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.screen.query_one("#candidates-table", DataTable)
            columns = len(table.columns)
            await pilot.press("y")
            # candidate 1's status cell shows the decision; no re-layout
            assert len(table.columns) == columns  # columns never rebuilt
            assert any("accepted" in str(cell) for cell in table.get_row("0"))
            table.move_cursor(row=2, column=0)
            await pilot.pause()  # live-switch to candidate 3
            assert len(table.columns) == columns
            assert table.row_count == 3
            assert any("pending" in str(cell) for cell in table.get_row("2"))
            await pilot.press("s")
            assert any("skipped" in str(cell) for cell in table.get_row("2"))

    async def test_selector_close_refocuses_table(self) -> None:
        """After the account selector closes, the table owns the keys again."""
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")  # open the selector
            assert isinstance(app.focused, Input)
            await pilot.press("escape")  # cancel: keeps FIXME
            focused = app.focused
            assert isinstance(focused, DataTable), "table must regain focus"
            await pilot.press("s")

    async def test_accept_advances_cyclically(self) -> None:
        """y/s move to the next pending after the current one, wrapping at
        the end of the list — not back to the first pending."""
        app = ReviewApp(_candidates(3), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.screen.query_one("#candidates-table", DataTable)
            await pilot.press("y")  # decide candidate 1
            assert app.cursor == 1  # next in order
            table.move_cursor(row=2, column=0)
            await pilot.pause()  # live-switch to candidate 3
            await pilot.press("y")  # decide candidate 3
            # wraps around: candidate 2 is the only one left pending
            assert app.cursor == 1
            await pilot.press("s")  # all decided → exits
        assert app.return_value is not None
        assert len(app.return_value.accepted) == 2
        assert len(app.return_value.skipped) == 1

    async def test_overview_height_capped_at_four_sevenths(self) -> None:
        """The table is content-sized but capped at 4/7 of the screen; the
        transaction pane takes the rest."""
        app = ReviewApp(_candidates(30), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()  # let the scheduled height cap settle
            table = app.screen.query_one("#candidates-table", DataTable)
            panel = app.query_one(OverviewPanel)
            cap = 24 * 4 // 7 - 2
            assert table.size.height == cap  # capped, scrolls the rest
            assert panel.size.height <= 24 * 4 // 7 + 1
            # scrolling keeps the cursor visible within the cap
            table.move_cursor(row=20, column=0)
            await pilot.pause()
            assert table.scroll_offset.y > 0

    async def test_overview_content_sized_when_few_candidates(self) -> None:
        """With few rows the table shrinks to its content (no 1fr hogging)."""
        app = ReviewApp(_candidates(2), ACCOUNTS)
        async with app.run_test(size=(80, 24)):
            table = app.screen.query_one("#candidates-table", DataTable)
            view = app.screen.query_one("#candidate-view", CandidateView)
            assert table.size.height < 24 * 4 // 7 - 2
            assert view.size.height > table.size.height  # tx pane takes the rest

    async def test_overview_shrinks_on_short_screens(self) -> None:
        """On short screens the table yields before the transaction pane:
        the cap shrinks so the whole tx block stays visible."""
        app = ReviewApp(_candidates(5), ACCOUNTS)
        async with app.run_test(size=(80, 14)) as pilot:
            await pilot.pause()
            table = app.screen.query_one("#candidates-table", DataTable)
            view = app.screen.query_one("#candidate-view", CandidateView)
            assert table.size.height <= 14 * 4 // 7 - 2  # within the cap
            assert view.size.height >= app._tx_height  # whole tx visible
            await pilot.press("q")

    async def test_tx_pane_scrolls_when_tx_longer_than_screen(self) -> None:
        """A long transaction block scrolls (pagedown/pageup) instead of
        being silently truncated."""
        long_tx = (_make_candidate("inbox/x0.pdf", [f"{FIXME}{i}" for i in range(8)]),)
        app = ReviewApp(long_tx, ACCOUNTS)
        async with app.run_test(size=(80, 14)) as pilot:
            view = app.screen.query_one("#candidate-view", CandidateView)
            await pilot.pause()
            assert view.size.height < app._tx_height  # too small → scrollable
            await pilot.press("pagedown")
            assert view.scroll_offset.y > 0  # scrolled to the bottom part
            await pilot.press("pageup")
            assert view.scroll_offset.y == 0
            await pilot.press("q")

    async def test_arrow_keys_live_switch_pending_rows(self) -> None:
        """↑/↓ on the focused table immediately make the highlighted
        pending row current — no Enter confirm step."""
        app = ReviewApp(_candidates(3), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("down")  # row 1
            assert app.cursor == 1
            assert app.decisions == {}  # navigation validates nothing
            await pilot.press("down")  # row 2
            assert app.cursor == 2
            await pilot.press("up")
            assert app.cursor == 1
            await pilot.press("y")
            assert app.decisions == {1: "accepted"}

    async def test_overview_lists_and_jumps(self) -> None:
        """The permanent panel lists all candidates; highlighting a pending
        row switches to it immediately, jumped-over candidates stay
        pending."""
        app = ReviewApp(_candidates(3), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.screen.query_one("#candidates-table", DataTable)
            await pilot.press("y")  # decide candidate 1
            assert table.row_count == 3  # panel is always populated
            # switch to candidate 3: highlight it (live, no Enter needed)
            table.move_cursor(row=2, column=0)
            await pilot.pause()
            assert app.cursor == 2  # candidate 3 is current
            assert "candidate 3/3" in _rendered(app.query_one("#progress", Static))
            await pilot.press("y")  # decide candidate 3
            # candidate 2 was jumped over: still pending, comes next
            assert app.cursor == 1
            await pilot.press("s")
        assert app.return_value is not None
        assert len(app.return_value.accepted) == 2
        assert len(app.return_value.skipped) == 1

    async def test_overview_enter_twice_reopens_decided(self) -> None:
        """Enter on a decided row: first press confirms nothing; second
        reopens it as pending (editable, re-decidable)."""
        app = ReviewApp(_candidates(2), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.screen.query_one("#candidates-table", DataTable)
            await pilot.press("y")  # candidate 1 accepted
            table.move_cursor(row=0, column=0)  # decided row
            await pilot.press("enter")  # confirm round starts
            assert app.decisions == {0: "accepted"}  # not reopened yet
            table.move_cursor(row=1, column=0)  # moving elsewhere cancels
            table.move_cursor(row=0, column=0)
            await pilot.press("enter", "enter")  # confirmed reopen
            assert app.decisions == {}
            assert app.cursor == 0  # candidate 1 is current again
            await pilot.press("s")  # decide differently this time
            await pilot.press("s")  # candidate 2 was still pending too
        assert app.return_value is not None
        assert len(app.return_value.accepted) == 0
        assert len(app.return_value.skipped) == 2

    async def test_overview_nav_shows_decided_candidate(self) -> None:
        """Highlighting a decided row (↑/↓) makes it current: the top view
        shows that candidate even though it is decided."""
        app = ReviewApp(_distinct_candidates(3), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.screen.query_one("#candidates-table", DataTable)
            await pilot.press("y")  # TX 0 accepted, cursor → 1
            assert app.decisions == {0: "accepted"}
            assert "TX 1" in _rendered(app.query_one("#tx-text", Static))
            table.move_cursor(row=0)  # back onto the decided row
            await pilot.pause()
            assert app.cursor == 0
            assert "TX 0" in _rendered(app.query_one("#tx-text", Static))
            assert app.decisions == {0: "accepted"}  # navigation decides nothing
            await pilot.press("s")  # y/s on a decided row do nothing
            assert app.decisions == {0: "accepted"}
            table.move_cursor(row=2)
            await pilot.pause()
            assert app.cursor == 2  # pending rows still live-switch
            await pilot.press("s")
            assert app.decisions == {0: "accepted", 2: "skipped"}
            await pilot.press("q")

    async def test_decided_candidate_is_read_only_until_reopened(self) -> None:
        """y/s re-decide nothing and a/n refuse to edit a decided
        candidate; reopening (Enter twice) makes it editable again."""
        app = ReviewApp(_distinct_candidates(2), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.screen.query_one("#candidates-table", DataTable)
            await pilot.press("y")  # TX 0 accepted, cursor → 1
            table.move_cursor(row=0)
            await pilot.pause()  # the decided TX 0 is shown in the top view
            await pilot.press("y")
            await pilot.press("s")
            assert app.decisions == {0: "accepted"}
            assert app._accepted_ids == [0]  # no duplicate accept
            await pilot.press("a")  # edit refused while decided
            assert not app.select_active
            await pilot.press("n")
            assert not app.edit_active
            await pilot.press("enter", "enter")  # reopen via the table
            assert app.decisions == {}
            await pilot.press("a")  # editable again once pending
            assert app.select_active
            await pilot.press("escape")
            await pilot.press("s")  # skip the reopened TX 0
            await pilot.press("y")  # decide TX 1 → loop exits
        assert app.return_value is not None
        assert [c.entry.narration for c in app.return_value.skipped] == ["TX 0"]

    async def test_overview_keys_do_not_block_review(self) -> None:
        """Review keys act while the overview table is focused."""
        app = ReviewApp(_candidates(2), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.screen.query_one("#candidates-table", DataTable)
            table.focus()
            await pilot.press("y")  # acts on the current candidate
            assert app.decisions == {0: "accepted"}
            await pilot.press("y")
        assert app.return_value is not None
        assert len(app.return_value.accepted) == 2

    async def test_o_toggles_overview_panel(self) -> None:
        """`o` hides/shows the permanent panel; state survives toggling and
        the table regains focus when shown again."""
        app = ReviewApp(_candidates(2), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            panel = app.query_one(OverviewPanel)
            assert panel.display
            await pilot.press("y")  # decide candidate 1
            await pilot.press("o")
            assert not panel.display
            await pilot.press("o")
            assert panel.display
            assert isinstance(app.focused, DataTable)  # focused again
            assert app.decisions == {0: "accepted"}  # nothing lost
            await pilot.press("s")
        assert app.return_value is not None
        assert len(app.return_value.accepted) == 1


def _dup_candidate() -> Candidate:
    """A candidate flagged with one duplicate of a journal transaction."""
    dup = _candidates(1)[0]
    journal_tx = dup.entry._replace(
        meta={"filename": "ledger/tx_import.beancount", "lineno": 42}
    )
    return replace(
        dup,
        duplicates=(
            DuplicateWarning(
                candidate=dup.entry, journal_transaction=journal_tx, reason="amount"
            ),
        ),
    )


class DuplicateViewTest(unittest.IsolatedAsyncioTestCase):
    """The ``d`` side-by-side duplicate view (candidate ← → journal)."""

    def test_side_by_side_pads_left_column(self) -> None:
        joined = _side_by_side("ab\nabc", "x\ny")
        assert joined.splitlines() == ["ab  │ x", "abc │ y"]

    async def test_d_opens_modal_with_both_sides(self) -> None:
        app = ReviewApp((_dup_candidate(),), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("d")
            await pilot.pause()
            assert len(app.screen_stack) == 2
            modal = app.screen
            assert isinstance(modal, DupModal)
            body = _rendered(modal.query_one("#dups-text", Static))
            # left: the candidate (same tx) — right: the journal entry
            assert "VIR INST CAFE" in body
            assert "same amount" in body
            assert "ledger/tx_import.beancount:42" in body
            assert "left: candidate, right: journal" in _rendered(
                modal.query_one("#dups-title", Static)
            )
            await pilot.press("escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1

    async def test_q_closes_modal_without_quitting_review(self) -> None:
        app = ReviewApp((_dup_candidate(),), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("d")
            await pilot.pause()
            await pilot.press("q")  # closes the modal, does not quit the loop
            await pilot.pause()
            assert len(app.screen_stack) == 1
            await pilot.press("y")  # review keys still work afterwards
            assert app.decisions == {0: "accepted"}

    async def test_d_without_duplicates_notifies(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("d")
            await pilot.pause()
            assert len(app.screen_stack) == 1


class DirectivesViewportTest(unittest.IsolatedAsyncioTestCase):
    """Top-bar directive count + the ``O`` read-only viewport."""

    async def test_top_bar_shows_directive_count(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS, directives=_directives())
        async with app.run_test(size=(80, 24)):
            rendered = _rendered(app.query_one("#progress", Static))
            assert "· 1 Balance, 1 Note" in rendered

    async def test_top_bar_omits_zero_count(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)):
            rendered = _rendered(app.query_one("#progress", Static))
            assert "Balance" not in rendered
            assert "Note" not in rendered

    async def test_o_opens_modal_with_formatted_entries(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS, directives=_directives())
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("O")
            await pilot.pause()
            assert len(app.screen_stack) == 2
            modal = app.screen
            assert isinstance(modal, DirectivesModal)
            body = _rendered(modal.query_one("#directives-text", Static))
            assert "balance" in body
            assert "1234.56" in body
            assert "closing balance confirmed" in body
            assert "1 Balance, 1 Note" in _rendered(
                modal.query_one("#directives-title", Static)
            )
            await pilot.press("escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1

    async def test_q_closes_modal_without_quitting_review(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS, directives=_directives())
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("O")
            await pilot.pause()
            await pilot.press("q")  # closes the modal, does not quit the loop
            await pilot.pause()
            assert len(app.screen_stack) == 1
            await pilot.press("y")  # review keys still work afterwards
            assert app.decisions == {0: "accepted"}

    async def test_o_without_directives_notifies(self) -> None:
        app = ReviewApp(_candidates(1), ACCOUNTS)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("O")
            await pilot.pause()
            assert len(app.screen_stack) == 1


if __name__ == "__main__":
    unittest.main()
