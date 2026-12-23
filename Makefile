PYTHON ?= python3
BASE_SHA ?= $(shell git merge-base HEAD refs/heads/main 2>/dev/null)

.DEFAULT_GOAL := check-fast
.PHONY: gen observe check-fast check

observe:
	./bbx-observer/bin/bbx-observer

gen:
	PYTHONPATH=. $(PYTHON) -B scripts/gen_cli_reference.py --write
	PYTHONPATH=. $(PYTHON) -B scripts/gen_architecture_index.py --write

check-fast:
	PYTHONPATH=. $(PYTHON) -B -m scripts.checks.check_fast
	node --test bbx-observer/tests/*.test.mjs

check: check-fast
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode history --base-sha "$(BASE_SHA)"
	PYTHONPATH=. $(PYTHON) -B scripts/run_tests_parallel.py tests/contracts tests/assembly
