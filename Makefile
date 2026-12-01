PYTHON ?= python3
BASE_SHA ?= $(shell git merge-base HEAD refs/heads/main 2>/dev/null || printf HEAD)

.PHONY: check-fast check install-patrol

check-fast:
	$(PYTHON) -B scripts/checks/check_repo_layout.py
	$(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode fast
	$(PYTHON) -B scripts/gen_cli_reference.py --check
	$(PYTHON) -B scripts/checks/check_no_test_backdoors.py
	$(PYTHON) -B scripts/checks/check_guard_ssot.py

check: check-fast
	$(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode history --base-sha "$(BASE_SHA)"
	$(PYTHON) -B -m unittest discover -s tests -p "test_*.py"
	bash ./scripts/selftest-v9.sh --target-sha "$$(git rev-parse HEAD)"
	$(PYTHON) -B ./scripts/bbx-capture-audit.py rehearse --plugin-root ./plugin

install-patrol:
	$(PYTHON) -B ./scripts/simplification_patrol.py --install-launch-agent
