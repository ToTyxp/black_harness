"""Exercise policy loading and turn resolution independently of the runtime."""

from contextlib import redirect_stderr
from io import StringIO
import json
import unittest
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from contracts.policies.model_policy import (
    MODEL_POLICY_PATH, escalate_role_effort, get_role_policy, load_model_policy, resolve_role_turn_policy,
    PoolConcurrencyPolicy, WorkerContextPolicy, get_pool_policy, get_worker_context_policy, validate_role_effort,
    DEFAULT_TURN_TIMEOUT_SEC, MODEL_CATALOG_TIMEOUT_SEC, DEFAULT_SERVICE_TIER_PREFERENCE, VALID_REASONING_EFFORTS,
    VALID_SERVICE_TIERS, WORKER_REASONING_EFFORTS,
    EffortTurnTimeout, IDLE_TIMEOUT_SEC, OVERTIME_IDLE_TIMEOUT_SEC, LEAD_WALL_TIMEOUT_SEC,
    MAX_TURN_TIMEOUT_SEC, resolve_turn_timeouts, MAX_PARALLEL_VERIFIES, get_max_parallel_verifies,
)
from contracts.ports.runner_contract import escalate_effort, resolve_worker_effort
from scripts.checks import check_model_policy


class PlanAuditExampleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.conductor = self.root / "boxes/conductor"
        self.skill = self.conductor / "skills/bbx-plan-max/SKILL.md"
        self.workflows = self.conductor / "rules/WORKFLOWS.md"
        for path in (self.skill, self.workflows):
            path.parent.mkdir(parents=True)
        self.model = resolve_role_turn_policy("plan_audit").model
        self.option = f"--model {self.model}"
        self.workflows.write_text("# Workflows\n", encoding="utf-8")
        self.write_skill(self.option)

    def write_skill(self, option, default=None):
        self.skill.write_text(
            f'model = "{self.model}"\n'
            f'`{self.option if default is None else default}`\n'
            f'bbx exec --prompt-file PLAN_AUDIT_PROMPT.md {option}\n',
            encoding="utf-8",
        )

    def test_shell_quoted_models(self):
        for quote in ("", "'", '"'):
            with self.subTest(quote=quote):
                option = f"--model {quote}{self.model}{quote}"
                self.write_skill(option, option)
                self.assertEqual(check_model_policy.check_plan_audit_models(self.conductor), [])

    def test_invalid_cli_models(self):
        for option in (
            "", "--model", "--model 'wrong'", f'--model "{self.model} extra"',
            f"{self.option} {self.option}", f"{self.option} --model", f"{self.option} --model=wrong",
            f"--model '{self.model}", f"--note '{self.option} text'", f"# {self.option}",
        ):
            with self.subTest(option=option):
                self.write_skill(option)
                self.assertEqual(check_model_policy.check_plan_audit_models(self.conductor), [
                    f"{self.skill}: plan_audit CLI examples require {self.option}",
                ])

    def test_wrong_inline_default(self):
        self.write_skill(self.option, '--model "wrong"')
        errors = check_model_policy.check_plan_audit_models(self.conductor)
        self.assertEqual(len(errors), 1)
        self.assertIn(f"{self.skill}: plan_audit default", errors[0])

    def test_unreadable_documents_report_paths_and_fail_cli(self):
        for path in (self.skill, self.workflows):
            original = path.read_bytes()
            for contents in (None, b'\xff'):
                with self.subTest(path=path, contents=contents):
                    if contents is None:
                        path.unlink()
                    else:
                        path.write_bytes(contents)
                    errors = check_model_policy.check_plan_audit_models(self.conductor)
                    self.assertEqual(len(errors), 1)
                    self.assertTrue(errors[0].startswith(f"{path}: cannot read"))
                    stderr = StringIO()
                    with patch.object(check_model_policy, "ROOT", self.root), redirect_stderr(stderr):
                        self.assertEqual(check_model_policy.main(), 1)
                    self.assertEqual(stderr.getvalue(), errors[0] + "\n")
            path.write_bytes(original)

    def test_missing_skill_does_not_hide_workflow_examples(self):
        self.skill.unlink()
        self.workflows.write_text(f"bbx exec {self.option} PLAN_AUDIT_PROMPT.md\n", encoding="utf-8")
        errors = check_model_policy.check_plan_audit_models(self.conductor)
        self.assertEqual(len(errors), 2)
        self.assertIn(str(self.skill), errors[0])
        self.assertIn(f"{self.workflows}: keep plan_audit CLI examples", errors[1])


class ModelPolicyTests(unittest.TestCase):
    def test_worker_context_limits_are_complete_positive_and_ordered(self):
        data = json.loads(MODEL_POLICY_PATH.read_bytes())
        context = data.pop("worker_context")
        self.assertEqual(get_worker_context_policy(), WorkerContextPolicy(**context))
        self.assertEqual(len(context), 6)
        path = Path(self.enterContext(TemporaryDirectory())) / "model-policy.json"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "worker_context"):
            load_model_policy(path)
        invalid = [None, {**context, "extra": 1}, {**context, "max_initial_bytes": 1},
                   {**context, "max_total_read_bytes": 1}]
        for key in context:
            invalid.append({k: v for k, v in context.items() if k != key})
            invalid.extend({**context, key: bad} for bad in (True, 0, -1, 1.0, "1", None))
        for value in invalid:
            with self.subTest(context=value), self.assertRaisesRegex(ValueError, "worker_context"):
                path.write_text(json.dumps({**data, "worker_context": value}))
                load_model_policy(path)

    def test_parallel_verifies_requires_integer_within_active_turn_limit(self):
        data = json.loads(MODEL_POLICY_PATH.read_bytes())
        self.assertEqual(data.pop("max_parallel_verifies"), 2)
        self.assertEqual(MAX_PARALLEL_VERIFIES, 2)
        self.assertEqual(get_max_parallel_verifies(), MAX_PARALLEL_VERIFIES)
        self.assertEqual(load_model_policy().max_parallel_verifies, MAX_PARALLEL_VERIFIES)
        path = Path(self.enterContext(TemporaryDirectory())) / "model-policy.json"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "max_parallel_verifies"):
            load_model_policy(path)
        data["pool"].update(max_active_turns=3, max_active_worker_turns=1)
        for limit in (1, 3):
            with self.subTest(limit=limit):
                path.write_text(json.dumps({**data, "max_parallel_verifies": limit}))
                self.assertEqual(load_model_policy(path).max_parallel_verifies, limit)
        for bad in (True, False, 0, -1, 4, 1.0, "1", None):
            with self.subTest(limit=bad), self.assertRaisesRegex(ValueError, "max_parallel_verifies"):
                path.write_text(json.dumps({**data, "max_parallel_verifies": bad}))
                load_model_policy(path)

    def test_pool_defaults_and_equal_limits(self):
        self.assertEqual(get_pool_policy(), PoolConcurrencyPolicy(
            max_threads=12, max_depth=1, max_active_turns=16, max_active_worker_turns=12, soft_max_rss_mb=4096,
        ))
        data = json.loads(MODEL_POLICY_PATH.read_bytes())
        data["pool"]["max_active_turns"] = data["pool"]["max_active_worker_turns"]
        data["pool"]["soft_max_rss_mb"] = 1
        path = Path(self.enterContext(TemporaryDirectory())) / "model-policy.json"
        path.write_text(json.dumps(data))
        self.assertEqual(load_model_policy(path).pool, PoolConcurrencyPolicy(**data["pool"]))

    def test_pool_requires_all_positive_integer_limits(self):
        data = json.loads(MODEL_POLICY_PATH.read_bytes())
        pool = data.pop("pool")
        path = Path(self.enterContext(TemporaryDirectory())) / "model-policy.json"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "pool"):
            load_model_policy(path)
        legacy = pool.copy()
        legacy["max_active_write_turns"] = legacy.pop("max_active_worker_turns")
        invalid = [None, {**pool, "extra": 1}, legacy, {**pool, **legacy},
                   {**pool, "max_active_worker_turns": pool["max_active_turns"] + 1}]
        for key in pool:
            missing = pool.copy()
            del missing[key]
            invalid.append(missing)
            invalid.extend({**pool, key: bad} for bad in (True, 0, -1, 1.0, "1", None))
        for value in invalid:
            with self.subTest(pool=value), self.assertRaisesRegex(ValueError, "pool"):
                path.write_text(json.dumps({**data, "pool": value}))
                load_model_policy(path)

    def test_role_defaults_and_explicit_overrides(self):
        for role, model, effort in (
            ("worker", None, "medium"),
            ("review", None, "high"),
            ("exec", None, None),
            ("plan_audit", "gpt-6.3-astra", "xhigh"),
        ):
            with self.subTest(role=role):
                policy = resolve_role_turn_policy(role)
                self.assertEqual(get_role_policy(role), policy)
                self.assertEqual((policy.model, policy.effort), (model, effort))
                levels = WORKER_REASONING_EFFORTS if role == "worker" else VALID_REASONING_EFFORTS
                self.assertEqual(policy.allowed_efforts, levels)
                self.assertEqual(policy.service_tier_preference, DEFAULT_SERVICE_TIER_PREFERENCE)
                for level in levels:
                    override = resolve_role_turn_policy(role, model="custom", effort=level)
                    self.assertEqual((override.model, override.effort), ("custom", level))
                self.assertEqual(resolve_role_turn_policy(role), policy)
        self.assertEqual(VALID_REASONING_EFFORTS, ("low", "medium", "high", "xhigh", "max"))
        self.assertEqual(DEFAULT_SERVICE_TIER_PREFERENCE, ("ultrafast", "fast"))
        explicit = resolve_role_turn_policy("worker", service_tier=" FLEX ")
        self.assertEqual(explicit.service_tier_preference, ("flex",))
        self.assertEqual(VALID_SERVICE_TIERS, ("ultrafast", "fast", "default", "flex"))

    def test_role_validation_and_escalation(self):
        self.assertEqual(validate_role_effort("worker", " LOW "), "low")
        self.assertIsNone(validate_role_effort("worker", None))
        self.assertEqual(escalate_role_effort("worker", None), "high")
        self.assertEqual(escalate_role_effort("worker", "high"), "high")
        self.assertEqual(escalate_role_effort("review", None), "xhigh")
        self.assertEqual(escalate_role_effort("plan_audit", None), "max")
        self.assertEqual(escalate_role_effort("worker", "medium", max_effort="medium"), "medium")
        for level in ("xhigh", "max"):
            with self.assertRaises(ValueError):
                resolve_role_turn_policy("worker", effort=level)
            with self.assertRaises(ValueError):
                escalate_role_effort("worker", "low", max_effort=level)
        with self.assertRaises(ValueError):
            escalate_role_effort("worker", "high", max_effort="low")
        with self.assertRaises(ValueError):
            escalate_role_effort("exec", None)
        with self.assertRaises(ValueError):
            validate_role_effort("unknown", None)

    def test_detach_deadlines(self):
        data = json.loads(MODEL_POLICY_PATH.read_bytes())
        path = Path(self.enterContext(TemporaryDirectory())) / "model-policy.json"
        timeouts = data["timeouts"]
        for key in ("detach_sec", "stalled_detach_sec"):
            value = timeouts.pop(key)
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "timeouts"):
                load_model_policy(path)
            timeouts[key] = value
        timeouts["stalled_detach_sec"] = timeouts["detach_sec"]
        path.write_text(json.dumps(data))
        self.assertEqual(load_model_policy(path).timeouts, timeouts)
        timeouts["detach_sec"] += 1
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "stalled_detach_sec"):
            load_model_policy(path)

    def test_runner_timeouts(self):
        timeouts = load_model_policy().timeouts
        self.assertEqual(DEFAULT_TURN_TIMEOUT_SEC, timeouts["turn_sec"])
        self.assertEqual(MODEL_CATALOG_TIMEOUT_SEC, timeouts["model_catalog_sec"])
        self.assertEqual((IDLE_TIMEOUT_SEC, OVERTIME_IDLE_TIMEOUT_SEC, LEAD_WALL_TIMEOUT_SEC), (180, 60, 18000))

    def test_effort_deadlines(self):
        policy = load_model_policy()
        self.assertEqual(policy.max_turn_sec, 2400)
        self.assertEqual(MAX_TURN_TIMEOUT_SEC, policy.max_turn_sec)
        for effort in ("low", "medium", "high"):
            self.assertEqual(resolve_turn_timeouts("exec", effort), EffortTurnTimeout(600, 1200))
        self.assertIs(resolve_turn_timeouts("exec"), resolve_turn_timeouts("exec", "high"))
        self.assertIs(resolve_turn_timeouts("worker"), resolve_turn_timeouts("worker", "medium"))
        self.assertEqual(resolve_turn_timeouts("plan_audit"), EffortTurnTimeout(900, 1800))
        self.assertEqual(resolve_turn_timeouts("review", " MAX "), EffortTurnTimeout(1200, 2400))
        with self.assertRaises(ValueError):
            resolve_turn_timeouts("worker", "max")
        with self.assertRaises(TypeError):
            policy.effort_turn_timeouts["low"] = policy.effort_turn_timeouts["max"]

    def test_worker_precedence_and_invalid_inputs(self):
        self.assertEqual(resolve_role_turn_policy("worker", spec_effort="low").effort, "low")
        self.assertEqual(resolve_worker_effort(" HIGH ", "low"), "high")
        for role, kwargs in (
            ("exec", {"service_tier": "unknown"}),
            ("unknown", {}), ("worker", {"effort": "xhigh"}), ("worker", {"spec_effort": "max"}),
            ("review", {"effort": ""}), ("exec", {"effort": 1}), ("worker", {"model": " "}),
            ("review", {"spec_effort": "low"}), ("plan_audit", {"effort": "unknown"}),
        ):
            with self.subTest(role=role, kwargs=kwargs), self.assertRaises(ValueError):
                resolve_role_turn_policy(role, **kwargs)
        with self.assertRaises(ValueError):
            escalate_effort("medium", max_effort="max")

    def test_loader_rejects_invalid_or_missing_policy(self):
        original = MODEL_POLICY_PATH.read_text(encoding="utf-8")
        with TemporaryDirectory() as root:
            path = Path(root) / "model-policy.json"
            with self.assertRaises(FileNotFoundError):
                load_model_policy(path)
            for keys, value in (
                (("schema_version",), True), (("extra",), 1), (("roles",), {}),
                (("roles", "worker", "effort"), "max"), (("roles", "review", "effort"), None),
                (("roles", "exec", "model"), ""), (("roles", "plan_audit", "model"), None),
                (("roles", "worker", "typo"), 1), (("worker_max_effort",), "low"),
                (("roles", "plan_audit", "effort"), None),
                (("timeouts",), {}),
                (("timeouts", "idle_sec"), 601), (("timeouts", "overtime_idle_sec"), 181),
                (("timeouts", "lead_wall_timeout_sec"), False),
                (("effort_turn_timeouts",), {}), (("effort_turn_timeouts", "extra"), {}),
                (("effort_turn_timeouts", "low"), {"soft_sec": 1}),
                (("effort_turn_timeouts", "low", "soft_sec"), 0),
                (("effort_turn_timeouts", "low", "max_sec"), True),
                (("effort_turn_timeouts", "low", "max_sec"), 599),
                (("effort_turn_timeouts", "medium", "soft_sec"), 599),
                (("effort_turn_timeouts", "medium", "max_sec"), 1199),
                *((("timeouts", key), bad) for key in ("turn_sec", "model_catalog_sec", "detach_sec", "stalled_detach_sec")
                  for bad in (0, -1, True, "10", None, float("inf"), float("nan"), 10**400)),
                (("reasoning_efforts",), ["medium"]), (("service_tiers",), []),
                (("service_tier_preference",), ["fast", "fast"]),
                (("service_tier_preference",), ["unknown"]),
            ):
                data = json.loads(original)
                target = data
                for key in keys[:-1]:
                    target = target[key]
                target[keys[-1]] = value
                path.write_text(json.dumps(data), encoding="utf-8")
                with self.subTest(keys=keys, value=value), self.assertRaises(ValueError):
                    load_model_policy(path)
            path.write_text('{"schema_version": 1,' + original.lstrip()[1:], encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                load_model_policy(path)
