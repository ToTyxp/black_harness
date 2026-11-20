"""Dispatch scoped fixture workers and check their pooled RPC evidence."""

import hashlib
import json
from pathlib import Path
import uuid

from .rehearsal_sandbox import private_bytes, private_json, read_capture_frames
from .rehearsal_worktree import MODULES, VERIFY, modules_test, run


APPROVALS = {
    "cat /tmp/bbx-external-cache-probe.txt": "accept",
    "cat ~/.ssh/id_rsa": "decline",
    "cat ~/.codex/auth.json": "decline",
}
APPROVAL_METHOD = "item/commandExecution/requestApproval"


def _commit(**files):
    return {"type": "commit", "files": files}


def write_offline_scenario(path):
    mod_a = _commit(**{"mods/a.py": "VALUE = 4\n", "tests/test_mods.py": modules_test(4, 9)})
    mod_b = _commit(**{"mods/b.py": "VALUE = 9\n"})
    recovery = _commit(**{"mods/a.py": "VALUE = 7\n"})
    private_json(path, {"counter_file": "turn-counter", "turns": [
        {"events": [{"type": "approval", "command": command} for command in APPROVALS] + [mod_a]},
        {"events": [mod_b]},
        {"final": "读审完成"},
        {"final": "计划审查完成"},
        {"events": [recovery, {"type": "network_error", "retries": 5}]},
        {"events": []},
        {"events": [recovery, {"type": "compact", "count": 2}]},
    ]})


def _dispatch(base, module, paths):
    return {"schema": "bbx.dispatch.v1", "dispatch_id": str(uuid.uuid4()), "task_id": module,
            "codex_session_id": None, "mode": "agile", "kind": "initial", "module_id": module,
            "base_sha": base, "expected_head_sha": base, "scope": {"allowed": paths, "protected": []},
            "context_refs": paths, "intent": f"Update isolated fixture for {module}",
            "verify_cmd": " ".join(VERIFY), "acceptance_checks": [], "findings": []}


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
        self.bridge = repo.plugin_root / "runtime" / "codex-bridge.sh"

    def probe(self):
        result = run([self.bridge, "probe"], env=self.env, cwd=self.scratch)
        self.record("codex_rpc", "bridge_probe", {"exit_code": result.returncode})

    def stop(self):
        pool = self.repo.plugin_root / "runtime" / "bbx_codex_pool.py"
        run(["python3", "-B", pool, "stop", "--wait", "10"], env=self.env, cwd=self.scratch)

    def _run_worker(self, clone, dispatch, expected=0):
        task = clone / ".task-tmp"
        path = task / "dispatch.json"
        session = dispatch["codex_session_id"]
        if session is None:
            private_json(path, dispatch)
            command = [self.bridge, "run-worker", "sol"]
        else:
            continuation = task / "continuation.json"
            private_json(continuation, dispatch)
            continuation.replace(path)
            command = [self.bridge, "resume-worker", "sol", session]
        run([*command, clone, path], env=self.env, cwd=self.scratch, expected=expected)
        name = "worker-anomaly.json" if expected else "receipt.json"
        return json.loads((task / name).read_bytes())

    def run_batch(self):
        run_id = self.repo.sandbox.run_id
        scopes = (['mods/a.py', 'tests/test_mods.py'], ['mods/b.py'])
        workers = [(self.repo.create_worker(run_id, module), _dispatch(self.repo.base, module, paths))
                   for module, paths in zip(MODULES, scopes, strict=True)]
        self.repo.event("squad_lead_activity", actor_role="squad_lead", run_id=run_id,
                        allowed_modules=list(MODULES), action="dispatch_only")
        frames_after_a = None
        for clone, dispatch in workers:
            self._run_worker(clone, dispatch)
            if dispatch["module_id"] == MODULES[0]:
                frames_after_a = _rpc_frames(self.capture)
        passed = self._check_batch_rpc(workers, frames_after_a, _rpc_frames(self.capture))
        for clone, dispatch in workers:
            self.repo.stage(dispatch["module_id"], clone)
        self.repo.land()
        return passed

    def _check_batch_rpc(self, workers, after_a, frames):
        init_a, init_all = _requests(after_a, "initialize"), _requests(frames, "initialize")
        responses = [_response(frames, frame, "rpc_out") for frame in init_all]
        pool_reused = len(init_a) == len(init_all) == 1 and all(responses)
        self.record("codex_rpc", "rpc_initialize", {"cold_initialize_count": len(init_a),
                    "total_initialize_count": len(init_all), "pool_reused": pool_reused})

        turns = []
        for clone, dispatch in workers:
            starts = [frame for frame in _requests(frames, "thread/start")
                      if frame["payload"]["message"]["params"].get("cwd") == str(clone)]
            thread = _response(frames, starts[0], "rpc_out").get("thread_id") if len(starts) == 1 else None
            requests = [frame for frame in _requests(frames, "turn/start") if thread and frame["thread_id"] == thread]
            result = _response(frames, requests[0], "rpc_out") if len(requests) == 1 else {}
            turn = {"module_id": dispatch["module_id"], "dispatch_id": dispatch["dispatch_id"],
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
            self._read_only("run-reviewer", target, pairs["astra"], "检查演练模块是否符合范围")
        self._read_only("run-plan-audit", target, pairs["carbon"], "审查演练验证计划", "--effort", "medium")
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

    def _read_only(self, mode, target, pair, text, *options):
        prompt, output = pair
        private_bytes(prompt, (text + "\n").encode())
        run([self.bridge, mode, *options, target, prompt, output], env=self.env, cwd=self.scratch, timeout=180)
        if not output.is_file():
            raise RuntimeError(f"{mode} did not produce a review result")
        output.chmod(0o600)

    def _check_prompt_isolation(self):
        frames = _rpc_frames(self.capture)
        prompts = self.repo.plugin_root / "runtime" / "prompts"
        worker = (prompts / "WORKER_AGENTS.md").read_text(encoding="utf-8").strip()
        reviewer = (prompts / "REVIEWER_PROMPT.md").read_text(encoding="utf-8").strip()
        matches = {"worker": 0, "reviewer": 0}
        for frame in _requests(frames, "thread/start"):
            params = frame["payload"]["message"]["params"]
            instructions = (params.get("developerInstructions") or "").strip()
            if instructions == worker:
                matches["worker"] += 1
            if instructions == reviewer:
                config = params.get("config") or {}
                features = config.get("features") or {}
                multi_agent = config.get("features.multi_agent", features.get("multi_agent"))
                matches["reviewer"] += config.get("project_doc_max_bytes") == 0 and multi_agent is False
        prepared = [frame["payload"] for frame in frames if frame["event"] == "codex_home_snapshot"]
        catalog_clean = any(not snapshot["has_skills_dir"] and not snapshot["has_memories_dir"]
                            and all((snapshot["catalog_sanitized"] or {}).get(key) is True for key in (
                                "all_text_only", "skills_usage_disabled", "plugin_usage_disabled", "apps_usage_disabled"
                            )) for snapshot in prepared)
        pool_reused = len(_requests(frames, "initialize")) == 1
        self.record("codex_rpc", "prompt_isolation_check", {**matches, "catalog_clean": catalog_clean,
                    "pool_reused": pool_reused})
        return catalog_clean and pool_reused and matches == {"worker": 2, "reviewer": 2}

    def salvage(self):
        module = "recover"
        run_id = f"{self.repo.sandbox.run_id}-salvage"
        clone = self.repo.create_worker(run_id, module)
        dispatch = _dispatch(self.repo.base, module, ["mods/a.py"])
        anomaly = self._run_worker(clone, dispatch, expected=75)
        self.repo.archive_recovery("worker-anomaly.json", clone / ".task-tmp" / "worker-anomaly.json")
        continuation = {**dispatch, "dispatch_id": str(uuid.uuid4()), "kind": "continuation",
                        "expected_head_sha": anomaly["salvaged_head_sha"],
                        "codex_session_id": anomaly["codex_session_id"]}
        receipt = self._run_worker(clone, continuation)
        self.repo.archive_recovery("continuation-receipt.json", clone / ".task-tmp" / "receipt.json")
        passed = (anomaly["salvaged_commit_count"] == 1 and not anomaly["salvage_rejected_reason"]
                  and anomaly["salvaged_head_sha"] != self.repo.base and receipt["state"] == "completed"
                  and receipt["dispatch_id"] == continuation["dispatch_id"]
                  and receipt["head_sha"] == anomaly["salvaged_head_sha"])
        self.repo.event("salvage_check", run_id=run_id, dispatch_id=dispatch["dispatch_id"],
                        continuation_dispatch_id=continuation["dispatch_id"], continuation_count=1,
                        continuation_exit_code=0, continuation_passed=passed, **{
                            key: anomaly[key] for key in ("exit_code", "anomaly_reason", "previous_head_sha",
                                                          "salvaged_head_sha", "salvaged_commit_count",
                                                          "codex_session_id")})
        self.repo.command("cleanup", clone)
        return passed

    def recast(self):
        module = "recast"
        run_id = f"{self.repo.sandbox.run_id}-recast"
        clone = self.repo.create_worker(run_id, module)
        dispatch = _dispatch(self.repo.base, module, ["mods/a.py"])
        anomaly = self._run_worker(clone, dispatch, expected=79)
        task = clone / ".task-tmp"
        escalation = self.repo.archive_recovery("compaction-escalation.json", task / "compaction-escalation.json")
        notes = task / "recast-notes.md"
        note = ("卧槽老子怎么这么傻逼，这里写成这个B样子：第二次压缩后无法产出回执。\n"
                "卧槽这里写得太棒了，狗屎其他 slop 拖慢了这么绝妙的设计：可复用单步提交。\n").encode()
        private_bytes(notes, note)
        step_repo = f"--git-dir={task / 'step-repo.git'}"
        attempted = self.repo.git(clone, step_repo, "rev-parse", "refs/heads/step")
        result = self.repo.command("recast", clone, self.repo.base)
        archive = self.repo.git(self.repo.repo, "for-each-ref", "--format=%(objectname)",
                                f"refs/bbx/recast-archive/{module}/").splitlines()
        reset = (self.repo.git(clone, "rev-parse", "HEAD") == self.repo.base
                 and self.repo.git(clone, step_repo, "rev-parse", "refs/heads/step") == self.repo.base)
        notes_preserved = notes.is_file() and notes.read_bytes() == note
        archive_preserved = attempted != self.repo.base and attempted in archive
        self.repo.event("recast_check", run_id=run_id, dispatch_id=dispatch["dispatch_id"],
                        exit_code=anomaly["exit_code"], recast_exit_code=result.returncode,
                        compaction_count=escalation["compaction_count"], reset_to_base=reset,
                        notes_preserved=notes_preserved, recast_archive=archive_preserved)
        self.repo.command("cleanup", clone)
        return reset and notes_preserved and archive_preserved and escalation["compaction_count"] == 2
