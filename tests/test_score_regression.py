"""regression/score_regression.py on small Harbor job trees.
Run: uv run --python 3.12 python -m unittest discover tests"""
import contextlib
import io
import itertools
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "regression"))
import score_regression  # noqa: E402

ORDER, OUT_OF_STOCK = "reason-machines/doordash-order-mock", "reason-machines/doordash-out-of-stock-mock"
PASS = {"reward": 1.0}
FAIL = {"reward": 0.0}


class Jobs:
    """A --jobs-dir as Harbor writes it: <job>/<trial>/result.json and verifier/report.json."""

    def __init__(self, root: Path):
        self.root, self.count = root, 0

    def job(self, name: str, *attempts: tuple[str, dict]) -> Path:
        job = self.root / name
        job.mkdir(parents=True)
        (job / "config.json").write_text(json.dumps({"job_name": name}))
        (job / "result.json").write_text(json.dumps({"stats": {}}))  # the job's own summary: not an attempt
        for task, fields in attempts:
            self.count += 1
            trial = job / f"{task.rsplit('/', 1)[-1]}__{self.count:04d}"
            (trial / "verifier").mkdir(parents=True)
            (trial / "agent").mkdir()
            result = {"id": f"trial-{self.count}", "task_name": task, "trial_name": trial.name,
                      "started_at": f"2026-12-10T00:00:{self.count:02d}Z", "exception_info": None}
            if "reward" in fields:
                result["verifier_result"] = {"rewards": {"reward": fields["reward"]}}
                failed = fields.get("failed", [] if fields["reward"] else ["tip_correct"])
                checks = [{"id": check, "passed": check not in failed, "detail": ""}
                          for check in ("restaurant_correct", "tip_correct", "delivery_address_correct", "items_exact")]
                (trial / "verifier" / "report.json").write_text(json.dumps({
                    "reward": int(fields["reward"]), "score": 1 - len(failed) / len(checks), "checks": checks}))
            if "error" in fields:
                result["exception_info"] = {"exception_type": fields["error"], "exception_message": fields.get("message", "")}
            if fields.get("refused"):
                (trial / "agent" / "session.json").write_text(json.dumps({"error_class": "provider_policy_refusal"}))
            (trial / "result.json").write_text(json.dumps(result))
        return job


class EstimatorTest(unittest.TestCase):
    def test_estimators_average_over_every_draw_of_k_attempts(self):
        # The definitions, by enumeration: over all k-subsets of the n attempts, the share with
        # at least one pass (pass@k) and the share where every attempt passes (pass^k).
        for n in range(1, 8):
            for c in range(n + 1):
                outcomes = [True] * c + [False] * (n - c)
                for k in range(1, n + 1):
                    draws = list(itertools.combinations(outcomes, k))
                    self.assertAlmostEqual(score_regression.pass_at_k(n, c, k), sum(map(any, draws)) / len(draws))
                    self.assertAlmostEqual(score_regression.pass_hat_k(n, c, k), sum(map(all, draws)) / len(draws))

    def test_known_values(self):
        self.assertAlmostEqual(score_regression.pass_at_k(5, 3, 3), 1.0)        # any 3 of 5 include a pass
        self.assertAlmostEqual(score_regression.pass_hat_k(5, 3, 3), 1 / 10)    # one draw of 3 is all passes
        self.assertAlmostEqual(score_regression.pass_at_k(5, 1, 3), 1 - 4 / 10)
        self.assertEqual(score_regression.pass_hat_k(5, 5, 5), 1.0)
        self.assertEqual(score_regression.pass_hat_k(5, 4, 5), 0.0)
        self.assertEqual(score_regression.pass_at_k(5, 0, 5), 0.0)
        # k = 1 is pass@1 either way.
        self.assertAlmostEqual(score_regression.pass_at_k(4, 3, 1), 0.75)
        self.assertAlmostEqual(score_regression.pass_hat_k(4, 3, 1), 0.75)

    def test_fewer_attempts_than_k_is_not_estimated(self):
        self.assertIsNone(score_regression.pass_at_k(2, 2, 3))
        self.assertIsNone(score_regression.pass_hat_k(2, 2, 3))


class ScoreRunsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.jobs = Jobs(self.root / "jobs")
        self.tasks_dir = self.root / "tasks"
        for name in (ORDER, OUT_OF_STOCK):
            folder = self.tasks_dir / name.rsplit("/", 1)[-1]
            folder.mkdir(parents=True)
            (folder / "task.toml").write_text(f'[task]\nname = "{name}"\n')

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, *args, **kwargs) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = score_regression.main([self.jobs.root], *args, tasks_dir=self.tasks_dir, **kwargs)
        return status, out.getvalue(), err.getvalue()

    def test_per_task_and_suite_metrics(self):
        self.jobs.job("run1", *[(ORDER, PASS)] * 4, (ORDER, FAIL), *[(OUT_OF_STOCK, PASS)] * 5)
        result = score_regression.score_runs([self.jobs.root])
        order, out = result["tasks"][ORDER], result["tasks"][OUT_OF_STOCK]
        self.assertEqual((order["attempts"], order["passed"]), (5, 4))
        self.assertAlmostEqual(order["pass@1"], 0.8)
        self.assertAlmostEqual(order["pass@3"], 1.0)
        self.assertAlmostEqual(order["pass^3"], 4 / 10)   # C(4,3) / C(5,3)
        self.assertAlmostEqual(order["pass@5"], 1.0)
        self.assertAlmostEqual(order["pass^5"], 0.0)
        self.assertEqual([out[m] for m in result["metrics"]], [1.0] * 5)
        self.assertAlmostEqual(result["suite"]["pass@1"], 0.9)
        self.assertAlmostEqual(result["suite"]["pass^3"], 0.7)
        self.assertAlmostEqual(result["suite"]["pass^5"], 0.5)
        self.assertEqual(result["metrics"], ["pass@1", "pass@3", "pass@5", "pass^3", "pass^5"])

    def test_attempts_from_several_jobs_add_up(self):
        # One job per attempt, or a rerun beside the first job: every attempt of a task counts.
        self.jobs.job("a", (ORDER, PASS), (OUT_OF_STOCK, PASS))
        self.jobs.job("b", (ORDER, PASS), (OUT_OF_STOCK, FAIL))
        self.jobs.job("c", (ORDER, PASS), (OUT_OF_STOCK, PASS))
        result = score_regression.score_runs([self.jobs.root / "a", self.jobs.root / "b", self.jobs.root / "c"], (3,))
        self.assertEqual(result["tasks"][ORDER]["pass^3"], 1.0)
        self.assertEqual(result["tasks"][OUT_OF_STOCK]["pass^3"], 0.0)
        self.assertEqual(result["tasks"][OUT_OF_STOCK]["pass@3"], 1.0)
        self.assertAlmostEqual(result["suite"]["pass@1"], (1 + 2 / 3) / 2)

    def test_what_counts_as_an_attempt(self):
        self.jobs.job("run1",
                      (ORDER, PASS),
                      (ORDER, {"error": "AgentTimeoutError"}),                     # a timeout is a failure
                      (ORDER, {"error": "RuntimeError"}),                          # no result: left out
                      (ORDER, {"error": "ReasonSessionTerminalError", "refused": True}),   # a refusal is a failure
                      (ORDER, {"error": "ValueError", "message": "instruction_blocked"}),  # so is a blocked instruction
                      (ORDER, {"reward": 0.5}))                                    # only a reward of 1 passes
        result = score_regression.score_runs([self.jobs.root])
        order = result["tasks"][ORDER]
        self.assertEqual((order["attempts"], order["passed"]), (5, 1))
        self.assertEqual(len(result["refused"]), 1)
        self.assertEqual(len(result["no_result"]), 1)
        status, _, err = self.run_main()
        self.assertEqual(status, 0)
        self.assertIn("1 attempts were provider refusals, counted as failures", err)
        self.assertIn("1 attempts have no result", err)

    def test_adjudications_are_read_as_score_py_reads_them(self):
        job = self.jobs.job("run1", (ORDER, PASS), (ORDER, {"error": "RuntimeError"}), (ORDER, PASS))
        trials = sorted(p.name for p in job.iterdir() if p.is_dir())
        (self.jobs.root / "adjudications.json").write_text(json.dumps({
            "void": {f"run1/{trials[0]}": "environment bug"}, "scored_zero": {f"run1/{trials[1]}": "agent stuck"}}))
        order = score_regression.score_runs([self.jobs.root])["tasks"][ORDER]
        self.assertEqual((order["attempts"], order["passed"]), (2, 1))

    def test_too_few_attempts_for_k_is_na_not_a_guess(self):
        self.jobs.job("run1", *[(ORDER, PASS)] * 5, *[(OUT_OF_STOCK, PASS)] * 3)
        result = score_regression.score_runs([self.jobs.root])
        self.assertEqual(result["tasks"][OUT_OF_STOCK]["pass^3"], 1.0)
        self.assertIsNone(result["tasks"][OUT_OF_STOCK]["pass^5"])
        self.assertEqual(result["suite"]["pass^3"], 1.0)
        self.assertIsNone(result["suite"]["pass^5"])
        status, out, err = self.run_main(gates=[("pass^3", 1.0)])
        self.assertEqual(status, 0)
        self.assertIn("| **Suite (2 tasks)** | 8 | 8 | **100.0%** | **100.0%** | **n/a** | **100.0%** | **n/a** | |", out)
        self.assertIn("n/a for k = 5", err)
        self.assertEqual(self.run_main(gates=[("pass^5", 0.5)])[0], 1)

    def test_failed_checks_and_partial_credit_come_from_the_verifier_reports(self):
        self.jobs.job("run1", (ORDER, PASS), (ORDER, {"reward": 0.0, "failed": ["tip_correct"]}),
                      (ORDER, {"reward": 0.0, "failed": ["tip_correct", "delivery_address_correct"]}),
                      *[(OUT_OF_STOCK, PASS)] * 3)
        result = score_regression.score_runs([self.jobs.root])
        order = result["tasks"][ORDER]
        self.assertEqual(order["failed_checks"], {"tip_correct": 2, "delivery_address_correct": 1})
        self.assertAlmostEqual(order["checks_passed"], (1 + 0.75 + 0.5) / 3)
        self.assertEqual(result["tasks"][OUT_OF_STOCK]["failed_checks"], {})
        _, out, _ = self.run_main()
        self.assertIn(f"| {ORDER} | tip_correct | 2 of 3 attempts |", out)
        self.assertIn(f"| {ORDER} | 3 | 1 | 33.3% | 100.0% | n/a | 0.0% | n/a | 75.0% |", out)

    def test_expect_is_the_oracle_and_nop_preflight(self):
        self.jobs.job("oracle", (ORDER, PASS), (OUT_OF_STOCK, PASS))
        self.assertEqual(self.run_main(expect=1.0)[0], 0)
        status, _, err = self.run_main(expect=0.0)
        self.assertEqual(status, 1)
        self.assertIn("expected pass@1 0 on every task; 2 differ", err)

    def test_a_suite_task_without_attempts_fails_the_gates(self):
        self.jobs.job("oracle", *[(ORDER, PASS)] * 3)
        result = score_regression.score_runs([self.jobs.root], tasks=score_regression.suite_tasks(self.tasks_dir))
        self.assertEqual(result["missing"], [OUT_OF_STOCK])
        self.assertIsNone(result["suite"]["pass@1"])
        status, out, err = self.run_main(expect=1.0)
        self.assertEqual(status, 1)
        self.assertIn(f"Tasks with no counted attempt: {OUT_OF_STOCK}", err)
        self.assertIn(f"| {OUT_OF_STOCK} | 0 | 0 | n/a |", out)
        self.assertEqual(self.run_main(gates=[("pass@1", 0.5)])[0], 1)

    def test_gates_and_json(self):
        self.jobs.job("run1", *[(ORDER, PASS)] * 4, (ORDER, FAIL), *[(OUT_OF_STOCK, PASS)] * 5)
        self.assertEqual(self.run_main(gates=[("pass^3", 0.7), ("pass@1", 0.9)])[0], 0)
        status, _, err = self.run_main(gates=[("pass^3", 0.9)])
        self.assertEqual(status, 1)
        self.assertIn("suite pass^3 is 70.0%, below 90.0%", err)
        self.assertEqual(self.run_main(gates=[("pass^4", 0.9)])[0], 2)
        path = self.root / "result.json"
        self.run_main(json_path=path)
        written = json.loads(path.read_text())
        self.assertAlmostEqual(written["suite"]["pass^3"], 0.7)
        self.assertEqual(written["tasks"][ORDER]["passed"], 4)

    def test_the_suites_tasks_are_the_task_folders(self):
        self.assertEqual(score_regression.suite_tasks(score_regression.TASKS_DIR), [ORDER, OUT_OF_STOCK])
        self.assertEqual(score_regression.parse_gate("pass^3=0.9"), ("pass^3", 0.9))


if __name__ == "__main__":
    unittest.main()
