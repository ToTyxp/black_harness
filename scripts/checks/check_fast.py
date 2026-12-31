"""Run static gates and read-only generator checks in one interpreter."""

from pathlib import Path

from scripts import gen_architecture_index, gen_cli_reference
from scripts.checks import (
    check_architecture_docs, check_box_boundaries, check_docs_and_notes, check_guard_ssot, check_handoff_contracts,
    check_hardcoding_ssot, check_lifecycle_coverage, check_mcp_schemas, check_model_policy, check_no_test_backdoors,
    check_output_ssot, check_primitives_ssot, check_repo_layout, check_review_ssot, check_test_suites,
)
from scripts.checks._common import module_index


CHECKS = (
    check_repo_layout, check_docs_and_notes, check_architecture_docs, check_box_boundaries,
    check_primitives_ssot, check_hardcoding_ssot, check_handoff_contracts, check_no_test_backdoors,
    check_guard_ssot, check_lifecycle_coverage, check_mcp_schemas, check_model_policy, check_review_ssot,
    check_output_ssot, check_test_suites,
)
GENERATORS = (gen_cli_reference, gen_architecture_index)


def main():
    registered = {check.__name__.split(".")[-1] for check in CHECKS}
    discovered = {name for name in module_index(Path(__file__).parent)
                  if name.startswith("check_") and name != "check_fast"}
    if registered != discovered or len(registered) != len(CHECKS):
        print(f"CHECKS mismatch: missing={sorted(discovered - registered)}, "
              f"extra={sorted(registered - discovered)}, duplicates={len(CHECKS) - len(registered)}")
        return 1

    for check in CHECKS:
        if check in (check_mcp_schemas, check_model_policy):
            status = check.main()
        else:
            status = check.main(["--mode", "fast"] if check is check_docs_and_notes else [])
        if status:
            return status
        if check is check_docs_and_notes:
            for generator in GENERATORS:
                if status := generator.main(["--check"]):
                    return status
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
