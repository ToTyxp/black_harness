PYTHON ?= python3
BASE_SHA ?= $(shell git merge-base HEAD refs/heads/main 2>/dev/null || printf HEAD)

.PHONY: check-fast check

check-fast:
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_repo_layout.py
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode fast
	PYTHONPATH=. $(PYTHON) -B scripts/gen_cli_reference.py --check
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_box_boundaries.py
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_no_test_backdoors.py
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_guard_ssot.py

check: check-fast
	PYTHONPATH=. $(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode history --base-sha "$(BASE_SHA)"
	PYTHONPATH=. $(PYTHON) -B -m unittest discover -s tests/contracts -t . -p "test_*.py"
	PYTHONPATH=. $(PYTHON) -B -m unittest discover -s tests/assembly -t . -p "test_*.py"
