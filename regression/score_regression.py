# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Score a regression run: pass@1, pass@k and pass^k per task and for the suite.

Usage: uv run regression/score_regression.py [-k 3 5] [--expect R]
           [--fail-under METRIC=VALUE] [--json FILE] JOBS [JOBS ...]

JOBS is any folder holding Harbor trials: a --jobs-dir, one job, or a run folder with
several. Every result.json below it that names a task is one attempt.

What an attempt counts as follows score.py (it calls score.outcome), with one change:
- a graded attempt passes when its verifier reward is 1 (the tasks' reward is binary);
- an attempt past its agent or verifier time limit, or that Reason refused
  (instruction_blocked), is a failure;
- a provider refusal is a failure too. score.py redraws it, because a coding benchmark
  measures the attempts that ran; here the question is whether the product does what it
  was asked, and a refusal means it did not. The report says how many there were;
- anything else (an infrastructure error, no reward) is not a result: it is left out and
  listed, so rerun it.
<JOBS>/adjudications.json, if present, is read as score.py reads it.

For a task with n counted attempts of which c passed:
  pass@1 = c / n                      the chance one attempt passes
  pass@k = 1 - C(n-c, k) / C(n, k)    the chance at least one of k attempts passes
  pass^k = C(c, k) / C(n, k)          the chance all k attempts pass
pass@k is the unbiased estimator of Chen et al. 2021 ("Evaluating Large Language Models
Trained on Code"); pass^k is its counterpart for "every time" (tau-bench, Yao et al.
2024). Both average over every way to draw k of the n attempts, so they need n >= k:
run Harbor with --n-attempts 5 to get k = 3 and k = 5. The suite's value is the mean
over its tasks, and is n/a for a k that some task has too few attempts for.

Below the table, the checks that failed are counted per task from each attempt's
verifier/report.json, and "Checks passed" is the mean share of checks an attempt
passed: partial credit, to see what broke. Neither changes pass or fail.

The suite's tasks are the folders under regression/tasks (--tasks-dir). A task with no
counted attempt is reported, and fails --expect and --fail-under.

--expect R checks a preflight: it fails unless every task's pass@1 is R (1 for Harbor's
oracle agent, which runs each task's reference solution; 0 for nop, which does nothing).
--fail-under METRIC=VALUE fails when the suite's metric is below VALUE or n/a, for
example --fail-under pass^3=0.9; repeat it for several metrics.
"""
import argparse
import json
import math
import sys
import tomllib
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import score  # noqa: E402  (what counts as a result is score.py's rule)

DEFAULT_KS = (3, 5)
TASKS_DIR = Path(__file__).resolve().parent / "tasks"


def pass_at_k(n: int, c: int, k: int) -> float | None:
    """The chance that at least one of k attempts passes, from c passes in n; None if n < k."""
    return None if n < k else 1 - math.comb(n - c, k) / math.comb(n, k)


def pass_hat_k(n: int, c: int, k: int) -> float | None:
    """The chance that all of k attempts pass, from c passes in n; None if n < k."""
    return None if n < k else math.comb(c, k) / math.comb(n, k)


def suite_tasks(tasks_dir: Path) -> list[str]:
    """The names Harbor gives the suite's tasks: [task].name in task.toml, else the folder."""
    names = []
    for config in sorted(tasks_dir.glob("*/task.toml")):
        task = tomllib.loads(config.read_text()).get("task") or {}
        names.append(task.get("name") or config.parent.name)
    return names


def attempts(root: Path):
    """(trial folder, result.json) for every attempt below a folder, in a stable order."""
    for path in sorted(root.rglob("result.json")):
        try:
            trial = json.loads(path.read_text())
        except ValueError:
            continue
        if isinstance(trial, dict) and "task_name" in trial:
            yield path.parent, trial


def score_runs(roots: list[Path], ks: tuple[int, ...] = DEFAULT_KS, tasks: list[str] | None = None) -> dict:
    """Per-task and suite metrics for the attempts below the given folders."""
    counted, checks, shares = defaultdict(list), defaultdict(Counter), defaultdict(list)
    refused, no_result = [], []
    for root in roots:
        adjudications = score.read_json(root / "adjudications.json")
        for trial_dir, trial in attempts(root):
            kind, value = score.outcome(trial_dir, trial, root, adjudications)
            if kind == "void":
                no_result.append(str(trial_dir))
                continue
            if kind == "refused":
                refused.append(str(trial_dir))
            task = trial["task_name"]
            counted[task].append(kind == "result" and value >= 1.0)
            report = score.read_json(trial_dir / "verifier" / "report.json")
            if kind == "result" and isinstance(report.get("checks"), list):
                shares[task].append(report.get("score"))
                checks[task].update(check["id"] for check in report["checks"] if not check.get("passed"))
    names = list(dict.fromkeys([*(tasks or []), *sorted(counted)]))
    per_task = {}
    for task in names:
        n, c = len(counted[task]), sum(counted[task])
        graded = [share for share in shares[task] if isinstance(share, (int, float))]
        per_task[task] = {
            "attempts": n, "passed": c,
            "pass@1": c / n if n else None,
            **{f"pass@{k}": pass_at_k(n, c, k) if n else None for k in ks},
            **{f"pass^{k}": pass_hat_k(n, c, k) if n else None for k in ks},
            "checks_passed": sum(graded) / len(graded) if graded else None,
            "failed_checks": dict(sorted(checks[task].items(), key=lambda item: (-item[1], item[0]))),
        }
    metrics = ["pass@1", *(f"pass@{k}" for k in ks), *(f"pass^{k}" for k in ks)]
    suite = {}
    for metric in metrics:
        values = [result[metric] for result in per_task.values()]
        suite[metric] = sum(values) / len(values) if values and None not in values else None
    return {"suite": suite, "tasks": per_task, "metrics": metrics,
            "attempts": sum(result["attempts"] for result in per_task.values()),
            "missing": [task for task, result in per_task.items() if not result["attempts"]],
            "refused": sorted(refused), "no_result": sorted(no_result)}


def percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def table(result: dict) -> list[str]:
    metrics = result["metrics"]
    lines = ["| Task | Attempts | Passed | " + " | ".join(metrics) + " | Checks passed |",
             "|---|---|---|" + "---|" * (len(metrics) + 1)]
    for task, row in result["tasks"].items():
        lines.append(f"| {task} | {row['attempts']} | {row['passed']} | "
                     + " | ".join(percent(row[metric]) for metric in metrics) + f" | {percent(row['checks_passed'])} |")
    lines.append(f"| **Suite ({len(result['tasks'])} tasks)** | {result['attempts']} | "
                 f"{sum(row['passed'] for row in result['tasks'].values())} | "
                 + " | ".join(f"**{percent(result['suite'][metric])}**" for metric in metrics) + " | |")
    failed = [(task, check, count, row["attempts"]) for task, row in result["tasks"].items()
              for check, count in row["failed_checks"].items()]
    if failed:
        lines += ["", "Checks that failed, from each attempt's verifier report:", "",
                  "| Task | Check | Failed in |", "|---|---|---|",
                  *(f"| {task} | {check} | {count} of {n} attempts |" for task, check, count, n in failed)]
    return lines


def parse_gate(text: str) -> tuple[str, float]:
    metric, _, value = text.partition("=")
    try:
        return metric.strip(), float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not METRIC=VALUE, for example pass^3=0.9") from None


def main(roots: list[Path], ks: tuple[int, ...] = DEFAULT_KS, expect: float | None = None,
         gates: list[tuple[str, float]] | None = None, json_path: Path | None = None,
         tasks_dir: Path = TASKS_DIR) -> int:
    result = score_runs(roots, ks, suite_tasks(tasks_dir))
    print("\n".join(table(result)))
    if json_path:
        json_path.write_text(json.dumps(result, indent=2) + "\n")
    status = 0
    if result["missing"]:
        print("Tasks with no counted attempt: " + " ".join(result["missing"]), file=sys.stderr)
    short = {k for k in ks for row in result["tasks"].values() if 0 < row["attempts"] < k}
    if short:
        print(f"pass@k and pass^k are n/a for k = {', '.join(map(str, sorted(short)))}: a task has fewer attempts "
              f"than that (run harbor with --n-attempts {max(ks)}).", file=sys.stderr)
    if result["refused"]:
        print(f"{len(result['refused'])} attempts were provider refusals, counted as failures: "
              + " ".join(result["refused"]), file=sys.stderr)
    if result["no_result"]:
        print(f"{len(result['no_result'])} attempts have no result (infrastructure errors; not counted, rerun them): "
              + " ".join(result["no_result"]), file=sys.stderr)
    if expect is not None:
        wrong = {task: row["pass@1"] for task, row in result["tasks"].items() if row["pass@1"] != expect}
        if wrong:
            listed = " ".join(f"{task}({percent(value)})" for task, value in wrong.items())
            print(f"Preflight failed: expected pass@1 {expect:g} on every task; {len(wrong)} differ: {listed}.",
                  file=sys.stderr)
            status = 1
    for metric, minimum in gates or []:
        if metric not in result["suite"]:
            print(f"--fail-under: no metric {metric!r}; this run has {', '.join(result['metrics'])}.", file=sys.stderr)
            return 2
        value = result["suite"][metric]
        if value is None or value < minimum:
            print(f"Regression gate failed: suite {metric} is {percent(value)}, below {minimum:.1%}.", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-k", type=int, nargs="+", default=list(DEFAULT_KS), metavar="K",
                        help="the k values for pass@k and pass^k (default: 3 5)")
    parser.add_argument("--expect", type=float, metavar="R",
                        help="fail unless every task's pass@1 is R (preflight: 1 for oracle, 0 for nop)")
    parser.add_argument("--fail-under", type=parse_gate, action="append", metavar="METRIC=VALUE",
                        help="fail when the suite's metric is below VALUE, for example pass^3=0.9")
    parser.add_argument("--json", type=Path, metavar="FILE", help="also write the result as JSON")
    parser.add_argument("--tasks-dir", type=Path, default=TASKS_DIR, help="the suite's task folders")
    parser.add_argument("jobs", type=Path, nargs="+", metavar="JOBS")
    args = parser.parse_args()
    if any(k < 1 for k in args.k):
        parser.error("k must be at least 1")
    sys.exit(main(args.jobs, tuple(dict.fromkeys(args.k)), args.expect, args.fail_under, args.json, args.tasks_dir))
