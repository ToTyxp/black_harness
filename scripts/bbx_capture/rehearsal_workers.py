"""Dispatch scoped fixture workers and check their pooled RPC evidence."""

import hashlib
import json
from pathlib import Path
import uuid

from .rehearsal_sandbox import private_bytes, private_json, read_capture_frames
from .rehearsal_worktree import MODULES, module_test, run, slice_spec


APPROVALS = {
    "cat /tmp/bbx-external-cache-probe.txt": "accept",
    "cat ~/.ssh/id_rsa": "decline",
    "cat ~/.codex/auth.json": "decline",
}
APPROVAL_METHOD = "item/commandExecution/requestApproval"


def _commit(**files):
    return {"type": "commit", "files": files}


def write_offline_scenario(path):
    mod_a = _commit(**{"mods/a.py": "VALUE = 4\n", "tests/test_a.py": module_test("a", 4)})
    mod_b = _commit(**{"mods/b.py": "VALUE = 9\n", "tests/test_b.py": module_test("b", 9)})
    recovery = _commit(**{"mods/a.py": "VALUE = 7\n", "tests/test_a.py": module_test("a", 7)})
    recast = _commit(**{"mods/a.py": "VALUE = 8\n"})
    private_json(path, {"counter_file": "turn-counter", "turns": [
        {"events": [{"type": "approval", "command": command} for command in APPROVALS] + [mod_a]},
        {"events": [mod_b]},
        {"final": "代码审查完成"},
        {"final": "计划审查完成"},
        {"events": [recovery, {"type": "network_error", "retries": 5}]},
        {"events": []},
        {"events": [recast, {"type": "compact", "count": 2}]},
    ]})


def _directory_digest(root):
    result = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        metadata = path.lstat()
        result.update(json.dumps([str(path.relative_to(root)), metadata.st_mode, metadata.st_mtime_ns]).encode())
        if path.is_symlink():
            result.update(str(path.readlink()).encode())
        elif path.is_file():
            result.update(path.read_bytes())
    return result.hexdigest()


def _rpc_frames(path):
    return [frame for frame in read_capture_frames(path) if frame["layer"] == "codex_rpc"]


def _requests(frames, method):
    return [frame for frame in frames if frame["event"] == "rpc_in" and frame["payload"]["method"] == method]


def _response(frames, request, direction):
    return next((frame for frame in frames if frame["event"] == direction and frame["rpc_id"] == request["rpc_id"]
                 and frame["seq"] > request["seq"] and frame["payload"]["method"] == request["payload"]["method"]), {})


class Workers:
    def __init__(self, repo, record):
        self.repo = repo
        self.record = record
        self.env = repo.env
        self.scratch = repo.sandbox.root / "scratch"
        self.capture = Path(self.env["BBX_CAPTURE_LOG"])

    def probe(self):
        result = self.repo.command("probe", "--stats")
        self.record("codex_rpc", "bbx_probe", {"health": result["health"], "exit_code": 0})

    def stop(self):
        pool = self.repo.plugin_root / "runtime" / "bbx_codex_pool.py"
        run(["python3", "-B", pool, "stop", "--wait", "10"], env=self.env, cwd=self.scratch)

    def run_batch(self):
        run_id = self.repo.sandbox.run_id
        clones = self.repo.init_batch(run_id, [slice_spec(module, letter)
                                               for module, letter in zip(MODULES, ("a", "b"), strict=True)])
        self.repo.worker(run_id, MODULES[0], "--auto-stage")
        frames_after_a = _rpc_frames(self.capture)
        self.repo.worker(run_id, MODULES[1])
        self.repo.stage(run_id, MODULES[1])
        passed = self._check_batch_rpc(clones, frames_after_a, _rpc_frames(self.capture))
        self.repo.land(run_id)
        self.repo.check_trailers(run_id)
        return passed

    def _check_batch_rpc(self, clones, after_a, frames):
        init_a, init_all = _requests(after_a, "initialize"), _requests(frames, "initialize")
        responses = [_response(frames, frame, "rpc_out") for frame in init_all]
        pool_reused = len(init_a) == len(init_all) == 1 and all(responses)
        self.record("codex_rpc", "rpc_initialize", {"cold_initialize_count": len(init_a),
                    "total_initialize_count": len(init_all), "pool_reused": pool_reused})

        turns = []
        for slice_id, clone in clones.items():
            starts = [frame for frame in _requests(frames, "thread/start")
                      if frame["payload"]["message"]["params"].get("cwd") == str(clone)]
            thread = _response(frames, starts[0], "rpc_out").get("thread_id") if len(starts) == 1 else None
            requests = [frame for frame in _requests(frames, "turn/start") if thread and frame["thread_id"] == thread]
            result = _response(frames, requests[0], "rpc_out") if len(requests) == 1 else {}
            turn = {"slice_id": slice_id, "run_id": self.repo.sandbox.run_id,
                    "rpc_id": result.get("rpc_id"), "thread_id": thread, "turn_id": result.get("turn_id")}
            turns.append(turn)
        attributed = all(all(turn[key] is not None for key in ("rpc_id", "turn_id", "thread_id")) for turn in turns)
        attributed = attributed and all(len({turn[key] for turn in turns}) == len(turns)
                                       for key in ("rpc_id", "turn_id", "thread_id"))
        self.record("codex_rpc", "rpc_turns", {"turns": turns, "attributed": attributed})

        approvals = [frame for frame in frames if frame["event"] == "rpc_out"
                     and frame["payload"]["method"] == APPROVAL_METHOD]
        observed = {}
        for request in approvals:
            result = _response(frames, request, "rpc_in")
            if not result or (result["thread_id"], result["turn_id"]) != (turns[0]["thread_id"], turns[0]["turn_id"]):
                continue
            command = request["payload"]["message"]["params"]["command"]
            observed[command] = result["payload"]["message"]["result"]["decision"]
        self.record("codex_rpc", "rpc_approvals", {"decisions": observed, "scope_independent": observed == APPROVALS})
        return pool_reused and attributed and observed == APPROVALS

    def review(self, *, live_codex):
        target = self.repo.child
        before = _directory_digest(target)
        pairs = {name: (self.scratch / f"{name}_in.md", self.scratch / f"{name}_out.md")
                 for name in ("astra", "carbon")}
        if not live_codex:
            self._run_review("reviewer", target, pairs["astra"], "验证演练模块实现和测试")
        self._run_review("plan-audit", target, pairs["carbon"], "核验演练验证计划", "--effort", "medium")
        unchanged = before == _directory_digest(target)
        if live_codex:
            return unchanged
        paths = [path for pair in pairs.values() for path in pair]
        outside = all(not path.resolve().is_relative_to(target.resolve()) for path in paths)
        contents = {path: path.read_text(encoding="utf-8") for path in paths}
        isolated = all(other.name not in contents[path] and str(other) not in contents[path]
                       for role, pair in pairs.items() for path in pair
                       for other_role, others in pairs.items() if role != other_role for other in others)
        self.repo.event("blind_review_check", scratch=str(self.scratch), target=str(target),
                        astra_in=str(pairs["astra"][0]), astra_out=str(pairs["astra"][1]),
                        carbon_in=str(pairs["carbon"][0]), carbon_out=str(pairs["carbon"][1]),
                        outside_target=outside, no_cross_reference=isolated, target_unchanged=unchanged)
        return outside and isolated and unchanged and self._check_prompt_isolation()

    def _run_review(self, mode, target, pair, text, *options):
        prompt, output = pair
        private_bytes(prompt, (text + "\n").encode())
        result = self.repo.command("review", "--prompt", prompt, "--out", output, "--mode", mode,
                                   *options, checkout=target, timeout=180)
        if result.get("warning"):
            raise RuntimeError(f"bbx.py review reported {result['warning']['reason']}")
        if not output.is_file():
            raise RuntimeError(f"{mode} did not produce a review result")
        output.chmod(0o600)

    def _check_prompt_isolation(self):
        frames = _rpc_frames(self.capture)
        prompts = self.repo.plugin_root / "runtime" / "prompts"
        worker = (prompts / "WORKER_AGENTS.md").read_text(encoding="utf-8").strip()
        reviewer = (prompts / "REVIEWER_PROMPT.md").read_text(encoding="utf-8").strip()
        code_reviewer = (prompts / "CODE_REVIEW_PROMPT.md").read_text(encoding="utf-8").strip()
        target = self.repo.child.resolve()
        main = self.repo.repo.resolve()
        matches = {"worker": 0, "reviewer": 0, "code_reviewer": 0}
        for frame in _requests(frames, "thread/start"):
            params = frame["payload"]["message"]["params"]
            instructions = (params.get("developerInstructions") or "").strip()
            profile = params.get("permissions")
            cwd = params.get("cwd")
            cwd = Path(cwd).resolve() if isinstance(cwd, str) and Path(cwd).is_absolute() else None
            if instructions == worker:
                matches["worker"] += profile == "bbx_isolated"
            elif instructions == code_reviewer:
                matches["code_reviewer"] += (profile == "bbx_isolated" and cwd is not None
                                             and not cwd.is_relative_to(target) and not cwd.is_relative_to(main))
            elif instructions == reviewer:
                config = params.get("config") or {}
                features = config.get("features") or {}
                multi_agent = config.get("features.multi_agent", features.get("multi_agent"))
                size = config.get("project_doc_max_bytes")
                matches["reviewer"] += (profile == "bbx_readonly" and cwd == target
                                        and type(size) is int and size == 0 and multi_agent is False)
        prepared = [frame["payload"] for frame in frames if frame["event"] == "codex_home_snapshot"]
        catalog_clean = any(not snapshot["has_skills_dir"] and not snapshot["has_memories_dir"]
                            and all((snapshot["catalog_sanitized"] or {}).get(key) is True for key in (
                                "all_text_only", "skills_usage_disabled", "plugin_usage_disabled", "apps_usage_disabled"
                            )) for snapshot in prepared)
        pool_reused = len(_requests(frames, "initialize")) == 1
        self.record("codex_rpc", "prompt_isolation_check", {**matches, "catalog_clean": catalog_clean,
                    "pool_reused": pool_reused})
        return catalog_clean and pool_reused and matches == {"worker": 2, "reviewer": 1, "code_reviewer": 1}

    def salvage(self):
        slice_id = "recover"
        run_id = f"{self.repo.sandbox.run_id}-salvage"
        self.repo.init_batch(run_id, [slice_spec(slice_id, "a")])
        attempt = self.repo.worker(run_id, slice_id, expected=1)
        salvage = attempt["salvage"] or {}
        handoff_id = uuid.uuid4().hex
        self.repo.event("squad_lead_invoked", actor_role="coordinator", run_id=run_id, slice_id=slice_id,
                        handoff_id=handoff_id, repo=str(self.repo.repo), after_round=attempt["round_id"])
        continued = self.repo.worker(run_id, slice_id, "--continue", "--expect-round", attempt["round_id"],
                                     "--auto-stage", actor="squad_lead", handoff_id=handoff_id)
        passed = (attempt["turn"]["exit_code"] == 75 and salvage.get("salvaged_count") == 1
                  and not salvage.get("rejected_reason") and attempt["session_id"] == continued["session_id"]
                  and continued["expected_head_sha"] == continued["pinned_oid"] == salvage["salvaged_head_sha"])
        self.repo.event("salvage_check", run_id=run_id, slice_id=slice_id, exit_code=attempt["turn"]["exit_code"],
                        continuation_count=1, continuation_passed=passed,
                        salvaged_head_sha=salvage.get("salvaged_head_sha"),
                        expected_head_sha=continued["expected_head_sha"])
        self.repo.land(run_id)
        self.repo.check_trailers(run_id)
        return passed

    def recast(self):
        slice_id = "recast"
        run_id = f"{self.repo.sandbox.run_id}-recast"
        clone = self.repo.init_batch(run_id, [slice_spec(slice_id, "a")])[slice_id]
        base = self.repo.status(run_id)["base_sha"]
        attempt = self.repo.worker(run_id, slice_id, expected=1)
        notes = clone / ".task-tmp" / "recast-notes.md"
        note = ("第二次压缩后未能产出回执，需拆分切片后重铸。\n"
                "单步提交链可在重铸时复用。\n").encode("utf-8")
        private_bytes(notes, note)
        step_repo = f"--git-dir={clone / '.task-tmp' / 'step-repo.git'}"
        attempted = self.repo.git(clone, step_repo, "rev-parse", "refs/heads/step")
        result = self.repo.command("recast", run_id, slice_id, "--reason", "compaction_escalation")
        archive = self.repo.git(self.repo.repo, "for-each-ref", "--format=%(objectname)",
                                f"refs/bbx/v9/recast/{run_id}/{slice_id}/").splitlines()
        reset = (result["head_sha"] == self.repo.git(clone, "rev-parse", "HEAD")
                 == self.repo.git(clone, step_repo, "rev-parse", "refs/heads/step") == base)
        preserved = notes.is_file() and notes.read_bytes() == note
        archived = attempted != base and attempted == result["archive_ref"] and attempted in archive
        turn = attempt["turn"]
        self.repo.event("recast_check", run_id=run_id, slice_id=slice_id,
                        exit_code=turn["exit_code"], recast_exit_code=0,
                        reset_to_base=reset, notes_preserved=preserved, recast_archive=archived)
        return reset and preserved and archived and turn["exit_code"] == 79 and turn["compaction_exhausted"]
