default: check

check: test lint

test:
    python3 -m unittest discover -s tests
    python3 scripts/sync_marketplace_versions.py --check-pins

lint:
    uvx pre-commit@4.7.0 run --all-files
