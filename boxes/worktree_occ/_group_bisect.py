"""Memoized order-preserving bisection and evidence-based failure attribution."""

from dataclasses import asdict, dataclass

from vocab import BbxError

from . import _landing, _verify


@dataclass(frozen=True)
class GroupCandidate:
    slice_id: str
    lease_id: str
    source_oid: str
    ref: str
    verify_cmd: str
    scope: dict
    landed_oid: str
    local_ok: bool


@dataclass(frozen=True)
class BisectOutcome:
    healthy: tuple[GroupCandidate, ...]
    failed: GroupCandidate | None
    failed_result: dict | None
    attribution: dict | None
    group_results: dict[str, dict]
    verified_prior_commands: tuple[str, ...] = ()


def verify_dict(result):
    return {**asdict(result), "matched_repo_paths": list(result.matched_repo_paths)}


def _attr(failure_class, tree_oid, failed_cmd, contributing_slices):
    return {
        "failure_class": failure_class,
        "tree_oid": tree_oid,
        "failed_cmd": failed_cmd,
        "contributing_slices": list(contributing_slices),
    }


def _owners(slices, cmd):
    seen = []
    for sid, slice_cmd in slices:
        if slice_cmd == cmd and sid not in seen:
            seen.append(sid)
    return seen


def _regression(oid, result, obligations, candidate):
    owners = _owners(obligations, result.command)
    return _attr("regression_obligation", oid, result.command, [*owners, candidate.slice_id]), result


def _incomplete(result):
    return result.reason in ("VERIFY_SETUP_FAILED", "VERIFY_EXECUTION_FAILED", "VERIFY_POSTCHECK_FAILED")


def _executed_failure(result):
    if result.ok:
        return False
    if not _incomplete(result):
        return True
    # _verify preserves the command's real exit status when postcheck fails after execution.
    return result.reason == "VERIFY_POSTCHECK_FAILED" and result.exit_code != 0


def _incomplete_evidence(oid, commands, memo):
    return any(_incomplete(memo[oid, cmd]) for cmd in commands)


def _verify_prefix(repo, tree_oid, commands, memo):
    pending = [cmd for cmd in commands if (tree_oid, cmd) not in memo]
    if pending:
        results = _verify.verify_many(repo, tree_oid, pending)
        for cmd in pending:
            memo[tree_oid, cmd] = results[cmd]
    for cmd in commands:
        res = memo[tree_oid, cmd]
        if not res.ok:
            return cmd, res
    return None, None


def _bisect_failure(repo, trees, group, prior_cmds, memo):
    def commands_for(prefix_len):
        return sorted(prior_cmds | {item.verify_cmd for item in group[:prefix_len]})

    lo, hi = 0, len(group)
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        mid_fail, _ = _verify_prefix(repo, trees[mid], commands_for(mid), memo)
        if mid_fail is None:
            lo = mid
        else:
            hi = mid
    failed_cmd, failed_res = _verify_prefix(repo, trees[hi], commands_for(hi), memo)
    return hi, failed_cmd, failed_res


def _failed_obligation(oid, obligations, memo):
    for cmd in sorted({cmd for _, cmd in obligations}):
        result = memo[oid, cmd]
        if not result.ok:
            return result
    return None


def _executed_failures(oid, commands, memo):
    for cmd in commands:
        result = memo[oid, cmd]
        if _executed_failure(result):
            yield cmd, result


def _has_executed_prior_failure(trees, prior_cmds, memo):
    return any(
        (oid, cmd) in memo and _executed_failure(memo[oid, cmd])
        for oid in trees
        for cmd in prior_cmds
    )


def _baseline_failure(repo, tip, prior_cmds, prior_passed, candidate, memo):
    commands = sorted(prior_cmds)
    failed_cmd, failed_res = _verify_prefix(repo, tip, commands, memo)
    if failed_cmd is None:
        return None
    for cmd, result in _executed_failures(tip, commands, memo):
        if (tip, cmd) not in prior_passed:
            raise BbxError("lease", "BASELINE_VERIFY_FAILED", f"{tip} {cmd}\n{result.output_tail}")
    if _incomplete_evidence(tip, commands, memo):
        return None, failed_res
    return _attr("nondeterministic_command", tip, failed_cmd, [candidate.slice_id]), failed_res


def _attribute(repo, base_sha, tip, prior_slices, prior_passed, group, rank, failed_cmd, failed_res, memo):
    candidate = group[rank - 1]
    tree_r = candidate.landed_oid
    prior_cmds = {cmd for _, cmd in prior_slices}

    commands = prior_cmds | {item.verify_cmd for item in group[:rank]}
    incomplete = _incomplete_evidence(tree_r, commands, memo)
    baseline = None
    prefix_trees = tuple(item.landed_oid for item in group)
    # Any executed prior failure observed across verified prefixes can expose a broken tip.
    if rank == 1 and prior_cmds and (not incomplete or _has_executed_prior_failure(prefix_trees, prior_cmds, memo)):
        baseline = _baseline_failure(repo, tip, prior_cmds, prior_passed, candidate, memo)
    if incomplete:
        return None, failed_res
    if baseline is not None:
        return baseline

    if (tree_r, failed_cmd) in prior_passed:
        return _attr("nondeterministic_command", tree_r, failed_cmd, [candidate.slice_id]), failed_res

    obligations = [*prior_slices, *((item.slice_id, item.verify_cmd) for item in group[:rank - 1])]
    regression = _failed_obligation(tree_r, obligations, memo)
    if rank == 1:
        if regression is not None:
            return _regression(tree_r, regression, obligations, candidate)
        return _attr("interaction_failure", tree_r, failed_cmd, [candidate.slice_id]), failed_res

    try:
        probe_oid = _landing._replay(repo, tip, base_sha, candidate.source_oid, candidate.scope)
    except BbxError as exc:
        if exc.code not in ("BATCH_CONFLICT", "EMPTY_DELTA"):
            raise
        return _attr("inconclusive_attribution", tree_r, failed_cmd,
                     [item.slice_id for item in group[:rank]]), failed_res

    u_probe = sorted(prior_cmds | {candidate.verify_cmd})
    probe_cmd, probe_res = _verify_prefix(repo, probe_oid, u_probe, memo)
    if probe_cmd is None:
        return _attr("multi_candidate_interaction", tree_r, failed_cmd,
                     [item.slice_id for item in group[:rank]]), failed_res
    if not _incomplete_evidence(probe_oid, u_probe, memo):
        for cmd in u_probe:
            if (probe_oid, cmd) in prior_passed and not memo[probe_oid, cmd].ok:
                return _attr("nondeterministic_command", probe_oid, cmd, [candidate.slice_id]), memo[probe_oid, cmd]
        if regression is not None and _failed_obligation(probe_oid, prior_slices, memo) is not None:
            return _regression(tree_r, regression, obligations, candidate)
        own = memo[probe_oid, candidate.verify_cmd]
        if not own.ok:
            return _attr("interaction_failure", probe_oid, candidate.verify_cmd, [candidate.slice_id]), own
    contributors = dict.fromkeys([*_owners(prior_slices, probe_cmd),
                                  *(item.slice_id for item in group[:rank])])
    attribution = _attr("inconclusive_attribution", tree_r, failed_cmd, contributors)
    attribution["probe_failure"] = {
        "tree_oid": probe_oid,
        "failed_cmd": probe_cmd,
        "verify": verify_dict(probe_res),
    }
    return attribution, failed_res


def _verified_prior(memo, oid, commands):
    return tuple(cmd for cmd in sorted(commands) if memo[oid, cmd].ok)


def evaluate_group(repo, base_sha, tip, prior_slices, passed, group):
    """Verify terminal tree T_m; on failure bisect in O(log m) with single isolation probe."""
    memo = {}
    prior_cmds = {cmd for _, cmd in prior_slices}
    prior_passed = set(passed)
    prior_passed.update((item.source_oid, item.verify_cmd) for item in group if item.local_ok)

    trees = [tip, *(item.landed_oid for item in group)]
    u_full = sorted(prior_cmds | {item.verify_cmd for item in group})
    fail_cmd, _ = _verify_prefix(repo, trees[-1], u_full, memo)
    if fail_cmd is None:
        return BisectOutcome(
            tuple(group), None, None, None,
            {item.slice_id: verify_dict(memo[trees[-1], item.verify_cmd]) for item in group},
            _verified_prior(memo, trees[-1], prior_cmds),
        )

    rank, failed_cmd, failed_res = _bisect_failure(repo, trees, group, prior_cmds, memo)
    attribution, report_res = _attribute(
        repo, base_sha, tip, prior_slices, prior_passed, group, rank, failed_cmd, failed_res, memo,
    )
    healthy = tuple(group[:rank - 1])
    group_results = (
        {item.slice_id: verify_dict(memo[trees[rank - 1], item.verify_cmd]) for item in healthy}
        if healthy else {}
    )
    verified = _verified_prior(memo, trees[rank - 1], prior_cmds) if healthy else ()
    return BisectOutcome(healthy, group[rank - 1], verify_dict(report_res), attribution, group_results, verified)
