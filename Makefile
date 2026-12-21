PYTHON ?= python3
# Capture explicit overrides before setting the default for the full and core checks.
AFFECTED_BASE := $(if $(filter-out undefined,$(origin BASE_SHA)),--base-sha "$(BASE_SHA)")
BASE_SHA ?= $(shell git merge-base HEAD refs/heads/main 2>/dev/null)

.DEFAULT_GOAL := check-fast
.PHONY: gen observe check-static check-fast check-affected check-core check

observe:
	./bbx-observer/bin/bbx-observer

gen:
	PYTHONPATH=. $(PYTHON) -B scripts/gen_cli_reference.py --write
	PYTHONPATH=. $(PYTHON) -B scripts/gen_architecture_index.py --write

check-static:
	PYTHONPATH=. $(PYTHON) -B -m scripts.checks.check_fast

check-fast: check-static
	node --test bbx-observer/tests/*.test.mjs

check: check-fast
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode history --base-sha "$(BASE_SHA)"
	PYTHONPATH=. $(PYTHON) -B scripts/run_tests_parallel.py tests/contracts tests/assembly

check-affected: check-static
	PYTHONPATH=. $(PYTHON) -B scripts/route_affected_tests.py $(AFFECTED_BASE)

check-core: check-fast
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode history --base-sha "$(BASE_SHA)"
	excluded=$$(PYTHONPATH=. $(PYTHON) -B -c 'from scripts.route_affected_tests import CORE_EXCLUDE_MODULES; print(",".join(CORE_EXCLUDE_MODULES))') && \
		PYTHONPATH=. $(PYTHON) -B scripts/run_tests_parallel.py tests/contracts tests/assembly --exclude-modules "$$excluded"
