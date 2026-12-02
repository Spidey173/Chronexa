"""Cross-platform developer task runner for Chronexa (macOS, Linux, Windows)."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent


def _with_pythonpath() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    parts = [str(ROOT / "eval_harness"), str(ROOT)]
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _run(cmd: list[str], extra_env: dict[str, str] | None = None) -> int:
    env = _with_pythonpath()
    if extra_env:
        env.update(extra_env)
    return subprocess.call(cmd, cwd=str(ROOT), env=env)


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python scripts/dev.py <migrate|run|test|lint|format|eval|clean>")
        return 1

    action = sys.argv[1].lower()
    py = sys.executable

    if action == "migrate":
        return _run([py, "-m", "alembic", "upgrade", "head"])
    if action == "run":
        return _run([py, "-m", "uvicorn", "src.api.app:app", "--reload"])
    if action == "test":
        return _run([py, "-m", "pytest", "tests/", "-v"])
    if action == "lint":
        for cmd in (
            [py, "-m", "ruff", "check", "src", "tests", "eval", "eval_harness", "api"],
            [py, "-m", "ruff", "format", "--check", "src", "tests", "eval", "eval_harness", "api"],
            [
                py,
                "-m",
                "mypy",
                "src/core",
                "src/api",
                "src/db",
                "src/actions/state_machine.py",
                "src/actions/adapters.py",
                "src/actions/schema.py",
            ],
        ):
            rc = _run(cmd)
            if rc != 0:
                return rc
        return 0
    if action == "format":
        return _run([py, "-m", "ruff", "format", "src", "tests", "eval", "eval_harness", "api"])
    if action == "eval":
        return _run(
            [
                py,
                "eval/run_eval.py",
                "--split",
                "both",
                "--offline",
                "--config",
                "hybrid_rrf_rerank",
            ],
            extra_env={"CHRONEXA_OFFLINE": "1"},
        )
    if action == "clean":
        for pattern in (".coverage", "results_*.json"):
            for p in ROOT.glob(pattern):
                p.unlink(missing_ok=True)
        for dirname in (".pytest_cache", ".mypy_cache", ".ruff_cache", "outputs"):
            target = ROOT / dirname
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
        print("Cleaned generated caches and evaluation outputs.")
        return 0

    print(f"Unknown command: {action}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
