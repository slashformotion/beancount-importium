default:
    @just --list

# run the app against the example ledger in testbed/existing_ledger/
testbed:
    uv run python -m testbed.launcher

# wipe appended state back to the committed empty files
testbed-reset:
    mkdir -p testbed/existing_ledger/state
    for name in tx_import accounts assets expenses income liabilities equity; do \
        printf ';; appended by the beancount-importium test-bed\n' > testbed/existing_ledger/state/$name.beancount; \
    done

check:
    uv run pytest tests/ -q
    uv run ruff check importium/ tests/ testbed/
    uv run ty check importium/ tests/ testbed/
