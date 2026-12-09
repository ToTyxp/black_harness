PYTHON ?= python3
# Affected routing derives its own base unless the caller supplies one.
ifneq ($(origin BASE_SHA),undefined)
AFFECTED_BASE = --base-sha "$(BASE_SHA)"
endif
BASE_SHA ?= $(shell git merge-base HEAD refs/heads/main 2>/dev/null || printf HEAD)

.PHONY: check-fast check-affected check-core check

check-fast:
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_repo_layout.py
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode fast
	PYTHONPATH=. $(PYTHON) -B scripts/gen_cli_reference.py --check
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_box_boundaries.py
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_no_test_backdoors.py
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_guard_ssot.py
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_mcp_schemas.py

check: check-fast
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode history --base-sha "$(BASE_SHA)"
	PYTHONPATH=. $(PYTHON) -B scripts/run_tests_parallel.py tests/contracts tests/assembly

check-affected: check-fast
	PYTHONPATH=. $(PYTHON) -B scripts/route_affected_tests.py $(AFFECTED_BASE)

check-core: check-fast
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode history --base-sha "$(BASE_SHA)"
	excluded=$$(PYTHONPATH=. $(PYTHON) -B -c 'from scripts.route_affected_tests import CORE_EXCLUDE_MODULES; print(",".join(CORE_EXCLUDE_MODULES))') && \
		PYTHONPATH=. $(PYTHON) -B scripts/run_tests_parallel.py tests/contracts tests/assembly --exclude-modules "$$excluded"
