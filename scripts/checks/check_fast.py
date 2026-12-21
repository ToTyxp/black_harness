"""Run static gates and read-only generator checks in one interpreter."""

from scripts import gen_architecture_index, gen_cli_reference, gen_observer_projection
from scripts.checks import (
    check_architecture_docs, check_box_boundaries, check_docs_and_notes, check_guard_ssot, check_handoff_contracts,
    check_hardcoding_ssot, check_mcp_schemas, check_model_policy, check_no_test_backdoors,
    check_primitives_ssot, check_repo_layout, check_review_ssot,
)


def main():
    return (
        check_repo_layout.main([])
        or check_docs_and_notes.main(["--mode", "fast"])
        or gen_cli_reference.main(["--check"])
        or gen_observer_projection.main(["--check"])
        or gen_architecture_index.main(["--check"])
        or check_architecture_docs.main([])
        or check_box_boundaries.main([])
        or check_primitives_ssot.main([])
        or check_hardcoding_ssot.main([])
        or check_handoff_contracts.main([])
        or check_no_test_backdoors.main([])
        or check_guard_ssot.main([])
        or check_mcp_schemas.main()
        or check_model_policy.main()
        or check_review_ssot.main([])
    )


if __name__ == "__main__":
    raise SystemExit(main())
