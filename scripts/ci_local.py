"""Run CI verification locally (full 8-worker suite for ASUS, or --fast for lighter machines).

Usage:
    python scripts/ci_local.py            # fast: ruff + alembic upgrade/check + seed + smoke tests
    python scripts/ci_local.py --full     # full CI on ASUS: adds full pytest -n 8
    python scripts/ci_local.py --full --workers 4
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _resolve_tool(module_or_cli: str) -> list[str]:
    """Prefer a sibling executable in the active venv, falling back to `python -m`."""
    bin_dir = Path(sys.executable).resolve().parent
    for candidate_name in (f"{module_or_cli}.exe", module_or_cli):
        candidate = bin_dir / candidate_name
        if candidate.is_file():
            return [str(candidate)]
    found = shutil.which(module_or_cli)
    if found:
        return [found]
    return [sys.executable, "-m", module_or_cli]


def _run(label: str, cmd: list[str], *, env: dict[str, str] | None = None) -> None:
    print(f"\n==> {label}: {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, cwd=ROOT, env=env)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Gov Insights local CI.")
    parser.add_argument("--full", action="store_true", help="Run full pytest suite across parallel workers (ASUS).")
    parser.add_argument("--workers", type=int, default=8, help="Pytest xdist worker count for --full (default: 8).")
    args = parser.parse_args()

    base_env = os.environ.copy()

    # Step 1: Ruff lint
    _run("Step 1: Ruff lint", [*_resolve_tool("ruff"), "check", "app", "tests", "scripts"], env=base_env)

    # Step 2 & 3: Throwaway SQLite DB for Alembic upgrade + check + idempotent seed
    with tempfile.TemporaryDirectory(prefix="govinsights_ci_") as tmpdir:
        db_path = (Path(tmpdir) / "ci.db").resolve()
        db_url = f"sqlite:///{db_path.as_posix()}"
        db_env = base_env.copy()
        db_env["DATABASE_URL"] = db_url
        db_env["AUTO_CREATE_SCHEMA"] = "false"

        alembic_cmd = [sys.executable, "-m", "alembic"]
        _run("Step 2a: Alembic upgrade head", [*alembic_cmd, "upgrade", "head"], env=db_env)
        _run("Step 2b: Alembic check", [*alembic_cmd, "check"], env=db_env)

        seed_cmd = [sys.executable, "-m", "app.seed"]
        _run("Step 3a: Seed throwaway DB (initial)", seed_cmd, env=db_env)
        _run("Step 3b: Seed throwaway DB (idempotency)", seed_cmd, env=db_env)

    # Step 4: Pytest
    if args.full:
        workers = max(1, args.workers)
        _run(
            f"Step 4: Pytest full suite (-n {workers})",
            [sys.executable, "-m", "pytest", "-n", str(workers)],
            env=base_env,
        )
    else:
        _run(
            "Step 4: Pytest fast smoke (v2 + seed)",
            [sys.executable, "-m", "pytest", "tests/test_seed_and_models.py", "tests/test_v2_features.py"],
            env=base_env,
        )

    print("\nAll local CI checks passed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
