# beancount-importium — specification

Status: draft v1. This document is the authoritative description of the tool's
intended behavior. Anything not
yet implemented is marked **(future)**.

## 1. Overview

`my-tui` imports transactions from statement files in `inbox/` into a beancount
journal, with a terminal-based review loop built on
[Textual](https://textual.textualize.io/). It is a narrower alternative to
[beancount-import](https://github.com/jbms/beancount-import):

- it **never edits or merges existing journal entries** — output files are
  append-only;
- its primary input is the **`inbox/` folder** (statement PDFs, CSVs, …
  processed by beangulp importers);
- it keeps beancount-import's *review* UX ideas (keybindings, ignore,
  fixme-later, fuzzy account completion) but drops its reconciliation engine
  (no FIXME-prediction loop, no pending-vs-journal merging).

### Non-goals

- No reconciliation/merging of pending entries against journal transactions.
- No classifier training (predictions may come later, pluggable).
- No archiving of inbox files (the user keeps `just archive`).
- No web UI.

## 2. Data flow

```
inbox/ files
  │ per configured source: identify + extract (beangulp importer)
  │ per transaction: append residual Expenses:FIXME posting so it balances
  ▼
candidates: one per extracted transaction
  │ annotated with source file, target account, DUPLICATE warnings,
  │ and (single unknown posting + prediction) a PREDICTED fill
  ▼
review loop (interactive):  accept / skip / ignore / fixme-later / edit
  ▼
append-only writes:
  transactions            → transactions_output (default ledger/tx_import.beancount)
  missing Open directives → accounts_output     (default ledger/accounts.beancount)
  ignored candidates      → ignored_journal     (default ledger/ignored.beancount) (future)
```

At the end of the run the tool prints how many entries were written to each
file. It never modifies anything else.

## 3. Configuration

A **`Config`** object (`my_tui/config.py`) is built once and passed as the
single argument to `run_import(config)`. It is validated eagerly at
construction — `ConfigError` lists **all** problems at once, before any
file is read or written:

- the journal must exist (it is read);
- output files may not exist yet (they are appended to), but their parent
  directories must, and they must not be directories;
- every `open_account_output_map` regex must compile (patterns are stored
  compiled as `re.Pattern`);
- every data source's importer must implement the beangulp interface
  (`identify` + `extract`), its account must be a valid beancount account
  name, and its directory must exist;
- `max_dup_days` must be >= 0.

Sources are configured in the root launcher script (`mytui.py`) importing
importers from `config.py` — mirroring `autoimport.py`'s `DATA_SOURCES`.
Each source is a `DataSourceConfig(importer, account, directory)`. The
`Config` is immutable (attribute writes raise `AttributeError`). No
TOML/YAML config file.

## 4. Extraction

- `GenericImporterSource` walks `directory` recursively, sorted, and runs
  `importer.identify(path)` on each file; matching files are extracted with
  `importer.extract(path, [])`.
- A file that fails to extract adds an error message; the run continues.
- Every extracted `Transaction` gets one `Expenses:FIXME` posting appended per
  currency residual so that every proposed transaction balances (mirrors
  beancount-import's `balance_amounts`). Non-transaction directives (e.g.
  statement `Balance`) pass through unchanged and are currently not proposed
  **(balance candidates: future)**.
- `Expenses:FIXME:*` (suffixed) postings produced by importers are treated as
  unknown accounts too.

## 5. Duplicate check

Pure heuristic, no metadata round-tripping:

- A candidate is flagged `DUPLICATE` when a journal transaction has a posting
  to the same account with the same signed units, within ±`max_dup_days`
  (default 3) days of the candidate's date.
- Duplicate warnings are advisory: the user still decides. Nothing is hidden
  or auto-skipped. `d` opens a read-only side-by-side view: for each
  warning, the candidate beancount-printer-formatted on the left, the
  matching journal transaction on the right (with its `file:line`
  location), so "same transaction?" is one glance. Esc/Q closes.

## 6. Review loop

One candidate at a time, transactions sorted by date. Display:

```
candidate 2/7 · 4 pending · 2 accepted · 1 skipped · 1 FIXME · 2 predicted
# from inbox/2026-12-01.Bourso_Checking_Statement.pdf
DUPLICATE: same amount as journal transaction 2026-11-01 'VIR INST ...'
  ledger/tx_import.beancount:123
<rendered transaction>
```

The top bar shows the position plus live counters: pending, accepted and
skipped always; `FIXME` (pending candidates still holding a true
`Expenses:FIXME` posting, red — the "needs you" counter) and `predicted`
(pending candidates with a pre-filled account) only when nonzero.

The transaction renders with treesitter-style syntax coloring built on
**theme variables** (pure tokenizer in the UI, `format_candidate` text
unchanged; `TOKEN_VARIABLES` maps tokens → `App.get_css_variables` keys):
dates and metadata keys `text-accent`, payee/narration strings plain,
accounts `text-secondary`, amounts and currencies `text-warning`; the
`# from`/`PREDICTED:` annotation lines are `text-muted` (italic for
`PREDICTED:`). Switching theme (ctrl-p → theme) recolors everything live.
`error` red is reserved for warnings: `DUPLICATE:` lines, the `FIXME`
counter, the `N potential` cells; accepted rows use `text-success`,
skipped `text-muted`.

### Architecture (engine / UI split)

- `my_tui.engine` and `my_tui.sources` are pure business code: load, extract,
  reconcile, duplicate check, formatting (`format_candidate`,
  `format_duplicates`), fuzzy matching (`account_match`). They import
  beancount but never any TUI library, and know nothing about the UI.
- `my_tui.ui.textual_app` is a thin adapter: it renders engine data and
  collects decisions, then exits with a plain `ReviewOutcome(accepted,
  skipped)` of engine `Candidate`s. It calls engine functions only — it
  never calls beancount directly and never touches the filesystem.
- `cli.py` owns all side effects: loading, extraction and the append-only
  writes happen after the UI returns. Swapping the UI would not touch the
  engine or the file-writing code.

### Keybindings

Modeled on beancount-import's web UI (see its README and frontend source):

| Key | Action |
|-----|--------|
| `Enter`, `y` | Accept **as-is** — any `Expenses:FIXME` postings are kept, and any predictor-filled account (shown as `PREDICTED:`) is confirmed as displayed |
| `a` | Edit the account(s) of the current candidate (fuzzy selector per posting): `Expenses:FIXME` postings, predictor-filled ones and any account already chosen during the review (a chosen name can be changed again); the updated transaction is re-displayed, then you choose to accept or not |
| `n` | Edit the candidate's header — payee, narration, tags, links — in a form (see *Header editing* below), then accept or not |
| `o` | Toggle the overview panel — a permanent bottom panel with a table of all candidates; see *Overview* below |
| `O` | Open the directives viewport — a modal listing the importer's non-transaction directives (Balance, Note, …) beancount-formatted, in a scrollable read-only view (↑/↓/PgUp/PgDn scroll, Esc/Q closes). These are never decisions: they are appended automatically at the end of the run; the top bar shows their count |
| `d` | Open the duplicate side-by-side view — for each potential duplicate of the current candidate, the candidate (left) next to the matching journal transaction (right), beancount-formatted, with the journal `file:line`; Esc/Q closes |
| `s` | Skip — candidate stays in `inbox/` and will re-appear next run |
| `t` | Retrain the account predictor: fold every accepted candidate into the index (idempotent — re-learning an unchanged entry adds nothing; accepted-as-is candidates that kept `Expenses:FIXME` teach nothing); a notice confirms how many examples were learned |
| `i` | Ignore — append the candidate to `ignored_journal`, which is loaded at startup and never re-proposed **(future)**. Decision recorded: candidates matching an already-ignored entry are *shown with an `IGNORED` warning* rather than hidden |
| `q` | Quit the loop; already-accepted candidates are still written |

Actions are single-keypress: no Enter needed after `y`/`a`/`s`/`q` (Enter
alone accepts). Unbound keys do nothing.

`Enter` accepts in both focus states: when the transaction pane (or
nothing) is focused it accepts the current candidate; when the overview
table is focused it accepts the **highlighted pending row** (the one the
arrows live-switch to) — see *Overview* below.

(Skipped candidates are not revisited automatically within a run; the file
stays in `inbox/` so the next run re-proposes them. Decisions can be
reopened on purpose via the overview — see *Overview* below.)

While an overlay (account selector, header form) is open, all review keys
are routed to the overlay instead: letters type into its inputs and review
actions are disabled. The overview panel is hidden while an overlay is open
(so the overlay stays fully visible on small screens) and gets its previous
visibility back when the overlay closes — an `o` toggle made before opening
survives. Overlays hug their content: single-row inputs with a `$primary`
left bar when focused.
The same applies while Textual's own command palette (`ctrl-p`) is open: Enter
selects there, letters search, and review keys stay inert.

#### Header editing (`n`)

A form with four inputs, prefilled from the candidate: payee, narration,
tags, links. `Tab`/`Shift+Tab` and `↑`/`↓` cycle fields (wrapping around);
`Enter` saves from any field;
`Escape`/`ctrl-c` cancels without changes. Tags/links are comma-separated
names; an empty payee means *no* payee. Saving is rejected (form stays open)
when both payee and narration would be empty, and when a tag or link
contains spaces (they are beancount tokens, so `trip food` is rejected —
write `trip, food`). No date editing — dates come
from statements and drive Open-directive dating and the duplicate window.
After saving, the transaction is re-displayed and you accept or not, as with
`a`.

#### Overview (`o` — permanent bottom panel)

The review screen is a split layout: the current candidate on top, the
overview panel below. The panel is content-sized — its table shows all
rows when few, capped at **4/7 of the screen height** (rows beyond the cap
scroll inside the table, recomputed on resize); the transaction pane takes
the remaining space. When the transaction block (with metadata postings,
duplicates, prediction lines) needs more room, the table **shrinks
further** so the whole block fits — only on very short screens does the
transaction pane scroll instead (PageUp/PageDown, or the mouse wheel; the
pane is not focusable so the table keeps the keyboard). The table has one
row per candidate, in review order: index, date, payee/narration, amount,
decision status (the current candidate is marked with an arrow); it
updates in place on every state change. `o` hides/shows it (state
survives toggling).

The panel's table has its own focus and consumes `↑`/`↓`/`Enter` when
focused — review keys (`y`/`a`/`n`/`s`/`t`/`q`) keep working regardless of
focus. Status cells are colored (accepted dim green, skipped dim, the
current candidate's row bold with the arrow); the table spans the full
panel width (no side padding). Its rows are keyed and updated in place (no
rebuilds, so the layout never glitches); closing the account selector or
header form returns focus to the table, and focused inputs in the overlays
show a `$primary` left bar. The table has a **dups** column showing
``N potential`` (bold red) for candidates with potential duplicates
(the count from the dup check; empty when clean). Highlighting **any** row
(pending or decided — `↑`/`↓` or a click) immediately makes it current, so
the top view shows that candidate; decided rows are displayed read-only
(`y`/`s`/`a`/`n` on them do nothing, with a notice pointing to the reopen
round). After accepting or skipping the current candidate, the loop
continues with the **next pending candidate after it, cyclically**
(wrapping around at the end of the list) — jumped-over candidates come
back when the cycle reaches them. `Enter` on a **decided** row starts a
confirm round: a second `Enter` on the same row reopens it — back to
pending, editable again (`a`/`n`), and re-decidable; moving to another row
cancels the confirm round. Accepted and skipped rows can both be reopened.

cancels the confirm round. Accepted and skipped rows can both be reopened.

`Enter` on the focused table accepts the **highlighted pending row** (same
as `y` on it — highlighting already made it current); on a **decided** row
it drives the reopen confirm round instead. `y` always accepts the current
candidate regardless of what the table highlights.

### Account selector

Opens once per editable posting: unknown (`Expenses:FIXME`), predictor-filled,
or already chosen during this review — a name picked earlier can be changed
again by pressing `a` once more (cancelling such a re-edit keeps the chosen
name). Behavior:

- A compact dropdown shows at most **10** fuzzy suggestions below the prompt,
  visible immediately. With an empty input the order is: predicted accounts
  first (nearest-neighbor over the journal — the same TF-IDF cosine /
  top-10-vote algorithm as beancount-import, see `engine/predict.py`), then
  the remaining accounts alphabetically; the rest of the screen is
  untouched. Fewer are shown when the journal has fewer open accounts. Once
  a query is typed, plain fuzzy ranking applies (predictions do not bypass
  the filter).
- Typing narrows the list live; `↑`/`↓` move the dropdown highlight
  (`j`/`k` are not navigation keys — they keep typing into the filter).
- `Tab`/`→` take the highlighted suggestion into the input (editable). So
  does `Enter`, even with an empty query while a suggestion is highlighted —
  but only while the typed query has no `:` — a full account name goes
  straight to the confirm round (this is what makes entering new accounts
  possible).
  **(future)** Longest-common-prefix ghost text (grey), like the web app.
- The completion set is **all journal accounts plus the accounts already
  present in the candidate's own postings**.
- **Persistent prompt, two-phase confirm**: selecting from the dropdown never
  returns to the transaction screen by itself; the prompt stays with the
  selected account name (editable). The first `Enter` re-shows the prompt
  with the name prefilled; the second `Enter` confirms. On the confirming
  `Enter` the program checks whether the account exists in the journal: if
  yes it is chosen; if no it becomes a new account — accepted without any
  extra prompt, and its `Open` directive is staged into `accounts_output`.
  A confirmed name without `:` is rejected and stays in the input.
- `ctrl-c` or `Escape` keeps `Expenses:FIXME` for that posting (with no
  dropdown highlight, so does `Enter` on an empty input).

### Account matching algorithm

Current implementation (pure function):

1. base: `difflib.SequenceMatcher` similarity between query and account,
   case-insensitive;
2. `+0.5` if the query is a substring of the whole account;
3. `+0.25` if the query is a substring of any `:`-component;
4. zero-score accounts are dropped; results sorted by score, then name.

**(future)** Component-subsequence matching as in beancount-import: each `:`
in the query matches `.*:` in the account, so `ex:co` matches accounts whose
components contain subsequence matches — e.g. `Expenses:Drinks:Coffee` —
rather than requiring the query to appear verbatim.

### Account prediction

The same nearest-neighbor algorithm as beancount-import
(`engine/predict.py`, see §9 note about the omitted encoder): TF-IDF cosine
over description features (payee, narration, whitelisted metadata, digits
collapsed except 2–6-digit runs), top-10 journal neighbors vote with
`similarity⁴ × 0.5^(age_days/365)`; the source account and FIXME targets are
excluded. It surfaces in two ways:

1. **Pre-fill** (like the web app): a candidate with exactly **one**
   `Expenses:FIXME` posting gets that posting replaced by the top prediction
   before the review loop, when the prediction exists and the account is
   open in the journal (no confidence gate — the fill is only ever an
   already-open account). The candidate records what was filled and its
   normalized vote share, and `format_candidate` shows an explicit
   `PREDICTED: <account> (<N>%)` line — the fill is never silent.
   Candidates with zero or several FIXME postings are never pre-filled.
2. **Dropdown order**: with an empty query, the selector lists the top-3
   predicted accounts first, then the rest alphabetically; typing reverts to
   plain fuzzy ranking.

Editing treats predicted postings exactly like FIXME ones: `a` opens the
selector for them (prefilled dropdown ordering); cancelling keeps the
current (predicted) name, as with any account set earlier. Accounts chosen
during the review stay editable the same way: `a` reopens the selector for
them, and cancelling keeps the chosen name. `y` therefore
confirms what is displayed. `t` learning applies to accepted candidates
whose fill (or chosen account) replaced the FIXME — those teach the
predictor mid-run; FIXME-keeping accepts teach nothing.

### Open-directive staging

Accounts used by accepted transactions but not open in the journal get an
`Open` directive dated at the earliest accepted transaction using them.
Destination file, in order (same mechanism as the web app's
`open_account_output_map`):

1. `open_account_output_map`: list of `(account_regex, filename)` rules,
   first `re.match` on the full account name wins — configurable in the
   launcher script (`run_import`) or via
   `--open-account-output-map PATTERN FILE` (repeatable);
2. else `accounts_directory` convenience: `<dir>/<top-level>.beancount`
   (e.g. `Assets:...` → `ledger/accounts/assets.beancount`);
3. else `accounts_output`.

### Non-transaction directive staging

Importers may emit directives other than transactions (statement `Balance`
assertions, `Note`s, `Open`s, ...). These are never reviewable: they do not
enter the review loop, receive no duplicate warnings and no prediction.
The top bar shows per-type counts (`· 1 Balance, 1 Note`), and `O` opens a
read-only modal listing them beancount-formatted (scrollable viewport,
Esc/Q closes).
Instead `reconcile` collects them into `Reconciliation.directives`, and the
CLI appends them automatically at the end of the run — after the accepted
transactions — reporting how many were appended, per directive type:

    appended 3 directive(s) to ledger/tx_import.beancount: 2 Balance, 1 Note

Rules (pure function `directives_to_stage`):

- `Open` → routed like auto-staged Opens (map → per-type file → fallback);
  skipped when the account is already open in the journal or opened this run
  (a duplicate Open would invalidate the ledger);
- everything else (`Balance`, `Note`, `Document`, ...) →
  `transactions_output`;
- any directive already present in the journal (same type, date, account and
  payload; `meta` ignored) is skipped, so re-running the import appends
  nothing new — auto-staging is idempotent.

Caveat: appended `Balance` assertions are validated by beancount the next
time the ledger is loaded (an assertion applies at the start of its date, so
same-date transactions do not count towards it). A wrong assertion makes the
ledger invalid at the next startup, and the tool refuses to run until it is
fixed by hand — the same append-only philosophy as everything else.

## 7. Writing

- All writes go through `append_entries_to_file`: render with beancount's
  printer, append, ensure trailing newline. No in-place edits, ever.
- Files are written at the end of the run, grouped by destination file.
- Existing `Expenses:FIXME` postings are kept verbatim when accepted as-is.
- Importer directives are appended last, after the accepted transactions,
  with a per-type count (see §6).

## 8. Errors

- **Startup validation**: the very first thing the tool does is check it is
  running in an interactive terminal (stdin and stdout are TTYs) — my-tui
  has no non-TTY mode and bails with a helpful message (exit code 1)
  otherwise. Next it loads and validates the journal. If the journal is
  invalid, my-tui prints the loader errors and quits with exit code 1. It
  never appends to an invalid ledger.
- Source extraction errors are printed but do not stop the run.
- Candidates with no known account (importer misconfiguration) are skipped
  with an error message.

## 9. Deferred / future

1. `i` (ignore journal) keybinding + ignored-journal loading. Decision
   recorded: candidates matching an already-ignored entry are shown with a
   warning, not hidden.
2. Statement `Balance` directives as their own candidate kind (dup check on
   date+account+currency instead of amount). Note: a failing `balance`
   assertion must be verified against the journal *before* appending —
   appending a failed assertion would break the whole journal on load.
3. Component-subsequence fuzzy matching.
4. Preprocessor rules (auto-record/modify/ignore by regex) — likely dropped:
   they overlap with ignore/prediction/editing and bypass the review loop.
5. Prediction refinement: the web app's optional TripletEncoder (Siamese
   char-ngram embeddings) is deliberately not ported (needs numpy/scipy);
   consider only if TF-IDF-only predictions prove weak.
