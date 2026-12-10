# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Copy the files the DashFood tasks share into each task folder, or check the copies.

Harbor builds a task from its own folder alone (environment/ is the Docker build
context; tests/ and solution/ are uploaded as they are), so every task carries its own
copy of the app, the verifier and the reference solution. regression/dashfood/ is the
one place to edit them; a task's own files (task.toml, instruction.md, seed.json,
expected.json) live only in its folder.

Usage: uv run regression/sync_tasks.py [--check]

--check writes nothing and fails if a copy differs from its source; the unit tests run it.
"""
import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SHARED = ROOT / "dashfood"
# Source in regression/dashfood/ -> destination in each task folder.
COPIES = {
    "Dockerfile": "environment/Dockerfile",
    "app.py": "environment/dashfood/app.py",
    "entrypoint.sh": "environment/dashfood/entrypoint.sh",
    "ensure-running.sh": "environment/dashfood/ensure-running.sh",
    "verify.py": "tests/verify.py",
    "test.sh": "tests/test.sh",
    "place_order.py": "solution/place_order.py",
    "solve.sh": "solution/solve.sh",
}
TASKS = ("doordash-order-mock", "doordash-out-of-stock-mock")


def stale(tasks_dir: Path = ROOT / "tasks") -> list[tuple[Path, Path]]:
    """(source, destination) for every copy that is missing or differs, in content or in being executable."""
    pairs = []
    for task in TASKS:
        for source, destination in COPIES.items():
            src, dst = SHARED / source, tasks_dir / task / destination
            if (not dst.exists() or dst.read_bytes() != src.read_bytes()
                    or (dst.stat().st_mode ^ src.stat().st_mode) & 0o111):
                pairs.append((src, dst))
    return pairs


def main(check: bool) -> int:
    pairs = stale()
    for src, dst in pairs:
        if check:
            print(f"out of date: {dst.relative_to(ROOT)} (source: {src.relative_to(ROOT)})", file=sys.stderr)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, dst)
            print(f"copied {src.relative_to(ROOT)} -> {dst.relative_to(ROOT)}")
    if check and pairs:
        print("Run: uv run regression/sync_tasks.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if a copy is out of date; write nothing")
    sys.exit(main(parser.parse_args().check))
