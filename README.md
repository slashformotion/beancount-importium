# beancount-importium

A terminal-first reimplementation of [beancount-import]'s reconciliation
core: import transactions from statement files via [beangulp] importers,
review them one at a time in a full-screen TUI, and append the ones you
accept to your ledger. **Append-only** — it never edits or merges
existing journal entries. Everything runs locally on your computer.

![](.github/app_screenshot.png)

[beancount-import]: https://github.com/jbms/beancount-import
[beangulp]: https://github.com/beancount/beangulp

Please see the [FAQ](#faq) at the bottom.

## How it works

```mermaid
flowchart TB
    inbox["📥 inbox/<br>statement files (CSV, PDF, …)"]
    journal["📓 journal.beancount<br>your existing ledger"]

    inbox -->|"beangulp importers"| extract["extracted transactions"]
    journal --> load["load & validate<br>(refuses to run on an invalid ledger)"]

    load -->|transaction history| dup["duplicate check<br>(± max_dup_days window)"]
    extract --> dup
    load -->|transaction history| predict["neural account predictor<br>(pre-fills unknown postings)"]

    dup --> review["🖥️ review in the TUI<br>one candidate at a time"]
    predict --> review

    review -->|"y / Enter — accept"| accepted["accepted entries"]
    review -->|"a — fix unknown account(s)"| review
    review -->|"n — edit header"| review
    review -->|"s — skip"| skipped["skipped"]
    review -->|"t — retrain predictor"| predict

    accepted --> append["append to output files"]
    append --> txout["transactions_output<br>(e.g. tx_import.beancount)"]
    append -->|"auto-staged Open directives"| openout["open_account_output_map files<br>(accounts / assets / expenses / …)"]

    extract -->|"Balance / Note / Open directives"| directives["⚡ non-transaction directives"]
    directives -->|"appended after review,<br>counted in the exit message"| txout
    directives -->|"Open directives"| openout
```

1. **Load & validate** — the journal is loaded and checked before
   anything runs; a broken ledger aborts the import.
2. **Extract** — each `DataSourceConfig` runs its beangulp importer over
   every file under its directory.
3. **Duplicate check** — candidates near transactions already in the
   journal are flagged (visible in the overview panel's dups column),
   never silently dropped.
4. **Predict** — a neural-network account predictor (a port of
   beancount-import's classifier), trained on your journal history,
   pre-fills unknown postings. `t` retrains it with your decisions.
5. **Review** — one candidate at a time, single keypresses; an overview
   table lets you jump around with `↑/↓`.
6. **Append** — accepted entries and any missing `Open` directives are
   appended to separate output files. The journal itself is never
   modified.

Directives your importer emits besides transactions (statement `Balance`
assertions, `Note`s, `Open`s, …) are not reviewable: the top bar shows
per-type counts (`· 1 Balance, 1 Note`), `O` opens a read-only viewport
listing them beancount-formatted, and they are appended automatically
after the accepted transactions — the exit message tells you how many
were added and where:

```
appended 3 directive(s) to ledger/tx_import.beancount: 2 Balance, 1 Note
```

They are deduplicated against the journal (same type, date, account and
payload), so re-running the import appends nothing new. `Open` directives
follow the same routing as the auto-staged ones and are skipped for
accounts that are already open. Caveat: a wrong appended `Balance`
assertion will make the ledger invalid at the next startup — the tool
refuses to run until you fix it by hand.

## Usage

Write a small launcher that builds the validated `Config` and calls
`run_import` (see `testbed/launcher.py` for a complete example):

```python
from importium.cli import run_import
from importium.config import Config, DataSourceConfig
from my_importers import MyCsvImporter

config = Config(
    journal="journal.beancount",
    transactions_output="ledger/tx_import.beancount",
    accounts_output="ledger/accounts.beancount",
    open_account_output_map=[
        (r"Assets:.*", "ledger/assets.beancount"),
        (r"Expenses:.*", "ledger/expenses.beancount"),
        # first match wins; entries not matching any pattern fall back
        # to accounts_output
    ],
    data_sources=[
        DataSourceConfig(
            importer=MyCsvImporter("Assets:My:Bank"),
            account="Assets:My:Bank",
            directory="inbox",
        ),
    ],
)
raise SystemExit(run_import(config))
```

The `Config` is validated eagerly and raises `ConfigError` listing all
problems at once. Running without an interactive terminal exits with an
explanatory message — this tool is a TUI, not a batch import.

## Review keys

| Key | Action |
| --- | --- |
| `y` / `Enter` | accept the candidate as-is |
| `a` | pick the unknown account(s) (fuzzy search, two-phase confirm) |
| `n` | edit the header (payee / narration) |
| `o` | toggle the overview table |
| `O` | open the directives viewport (importer `Balance`/`Note`/… directives, beancount-formatted, scrollable; Esc/Q closes) |
| `s` | skip |
| `t` | retrain the account predictor |
| `q` | quit |
| `↑`/`↓` | switch candidates live from the overview table; `Enter` on a pending row accepts it |

Unbound keys do nothing — the review loop is single-keypress by design.

## Try it out

A self-contained test-bed with a generated example ledger
(1146 transactions, 60 accounts):

```sh
just testbed          # run the review loop against the example ledger
just testbed-reset    # wipe the appended state back to empty
```

The demo statements also carry directive rows (a `Balance` assertion, a
`Note`, and an `Open`) in a 4th-column format, so you can see the
directive staging in action — including how a second run
deduplicates them.

## Development

```sh
just check            # pytest + ruff + ty
nix flake check       # validate the dev shell
```

The dev environment is the [nix flake] (`nix develop`): python3 + uv +
ruff/ty/just, with the same toolchain running in CI. CI additionally runs
the tests on every supported Python (3.13–3.15, provisioned by
actions/setup-python + uv) — the nix dev shell pins a single one.

[nix flake]: https://nixos.org/manual/nix/stable/command-ref/new-cli/nix3-flake

## Status

Pre-release (`0.0.1`) — the review loop, duplicate check, account
predictor and append-only output are working; see [SPEC.md](SPEC.md)
for the authoritative behavior spec and the deferred features list.

## FAQ

**Is this AI-generated?**

Yes — roughly 75% of it. If you do not want to run LLM-written code,
do not use this.

**Why is there no PyPI release?**

PyPI changed its publishing security model around "trusted publishing"
(IMHO a good idea), which means I first have to set up the whole trusted
publisher machinery — and I can't be bothered yet. It's also probably a
decent filter: if you can't import a git dependency, well, too bad.
Install it straight from the repo:

```sh
uv add git+https://github.com/slashformotion/beancount-importium
# or
pip install git+https://github.com/slashformotion/beancount-importium
```
