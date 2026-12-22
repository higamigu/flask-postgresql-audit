#!/usr/bin/env python3
"""Check that the previous release and this checkout can share a database.

A release's migration must keep working with the previous release's code, so
that applications can deploy and migrate in either order. This installs both
versions in separate environments, then writes audited rows with each of them
before the migration, after it, and after downgrading it.

It needs `uv` and a running PostgreSQL server (POSTGRES_* variables), where it
creates and drops its own databases.

Usage:
    python scripts/check_release_compat.py
    python scripts/check_release_compat.py --previous 1.2.3
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPAT = ROOT / "scripts" / "release_compat"
DISTRIBUTION = "flask-postgresql-audit"

PREVIOUS_BEFORE = "previous code before the migration"
CURRENT_BEFORE = "current code before the migration"
PREVIOUS_AFTER = "previous code after the migration"
CURRENT_AFTER = "current code after the migration"
PREVIOUS_DOWNGRADED = "previous code after the downgrade"

# Deliberate incompatibilities, by previous version. Each one must also be a
# BREAKING CHANGE in CHANGES.md that states the required deploy order. A listed
# scenario that works again is reported too, so the list cannot go stale.
KNOWN_INCOMPATIBLE: dict[str, dict[str, str]] = {
    "1.2.3": {
        CURRENT_BEFORE: "1.3.0 orders composite row_key values by column name",
        PREVIOUS_AFTER: "1.3.0 drops pga_transaction_unique_native_tx_id",
    },
}


class StepFailed(Exception):
    pass


def install(directory: Path, name: str, requirement: str, *extra: str) -> Path:
    environment = directory / name
    python = environment / "bin" / "python"
    subprocess.run(
        ["uv", "venv", "--quiet", "--python", sys.executable, environment], check=True
    )
    subprocess.run(
        ["uv", "pip", "install", "--quiet", "--python", python, *extra, requirement],
        check=True,
    )
    return python


def installed_version(python: Path) -> str:
    code = f"from importlib.metadata import version; print(version({DISTRIBUTION!r}))"
    return subprocess.run(
        [python, "-c", code], capture_output=True, text=True, check=True
    ).stdout.strip()


def database_url(name: str) -> str:
    env = os.environ.get
    user = env("POSTGRES_USER", "postgres")
    password = env("POSTGRES_PASSWORD", "postgres")
    port = env("POSTGRES_PORT", "5432")
    return f"postgresql+psycopg://{user}:{password}@localhost:{port}/{name}"


def execute(python: Path, statement: str) -> None:
    code = (
        "import sys, sqlalchemy as sa\n"
        "engine = sa.create_engine(sys.argv[1], isolation_level='AUTOCOMMIT')\n"
        "with engine.connect() as connection:\n"
        "    connection.execute(sa.text(sys.argv[2]))\n"
    )
    maintenance = os.environ.get("POSTGRES_DB", "postgres")
    subprocess.run(
        [python, "-c", code, database_url(maintenance), statement], check=True
    )


def run_step(python: Path, env: dict[str, str], *args: str) -> list[str]:
    result = subprocess.run(
        [python, COMPAT / "worker.py", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        error = next(
            (line for line in reversed(lines) if "Error" in line or "Exc" in line),
            lines[-1] if lines else "no output",
        )
        raise StepFailed(error)
    return json.loads(result.stdout.strip().splitlines()[-1])


def check_schema(
    schema: str, previous: Path, current: Path, workdir: Path
) -> tuple[dict[str, list[str]], list[str]]:
    """Return the problems of each scenario, and the migration's operations."""
    database = f"pga_compat_{os.getpid()}_{schema or 'default'}"
    migrations = workdir / f"migrations_{schema or 'default'}"
    (migrations / "versions").mkdir(parents=True)
    shutil.copy(COMPAT / "env.py", migrations)
    shutil.copy(ROOT / "tests" / "migrations" / "script.py.mako", migrations)
    env = {
        **os.environ,
        "COMPAT_DATABASE_URL": database_url(database),
        "COMPAT_SCHEMA": schema,
        "PYTHONPATH": str(COMPAT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    results: dict[str, list[str]] = {}

    def write(scenario: str, python: Path) -> None:
        try:
            results[scenario] = run_step(python, env, "write", str(len(results) + 1))
        except StepFailed as exc:
            results[scenario] = [str(exc)]

    execute(current, f'CREATE DATABASE "{database}"')
    try:
        run_step(previous, env, "migrate", str(migrations))
        write(PREVIOUS_BEFORE, previous)
        write(CURRENT_BEFORE, current)
        operations = run_step(current, env, "migrate", str(migrations))
        write(PREVIOUS_AFTER, previous)
        write(CURRENT_AFTER, current)
        run_step(current, env, "downgrade", str(migrations))
        write(PREVIOUS_DOWNGRADED, previous)
    finally:
        execute(current, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
    return results, operations


def report(
    schema: str,
    results: dict[str, list[str]],
    operations: list[str],
    known: dict[str, str],
) -> bool:
    print(f"\n{schema or 'default'} schema")
    print(f"  migration operations: {', '.join(operations) or 'none'}")
    ok = True
    for scenario, problems in results.items():
        if problems and scenario in known:
            print(f"  KNOWN  {scenario}: {known[scenario]}")
            for problem in problems:
                print(f"         {problem}")
        elif problems:
            ok = False
            print(f"  FAIL   {scenario}")
            for problem in problems:
                print(f"         {problem}")
        elif scenario in known:
            ok = False
            print(f"  FAIL   {scenario}: works, but is listed in KNOWN_INCOMPATIBLE")
        else:
            print(f"  ok     {scenario}")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--previous",
        help="previous version to compare with (default: the latest on PyPI)",
    )
    args = parser.parse_args()
    requirement = DISTRIBUTION + (f"=={args.previous}" if args.previous else "")

    with tempfile.TemporaryDirectory(prefix="pga-compat-") as name:
        workdir = Path(name)
        with ThreadPoolExecutor() as executor:
            refresh = ("--refresh-package", DISTRIBUTION)
            environments = [
                executor.submit(install, workdir, "previous", requirement, *refresh),
                executor.submit(install, workdir, "current", str(ROOT)),
            ]
            previous, current = (future.result() for future in environments)
            version = installed_version(previous)
            print(f"Comparing {DISTRIBUTION} {version} with this checkout.")

            checks = {
                schema: executor.submit(
                    check_schema, schema, previous, current, workdir
                )
                for schema in ("", "audit")
            }
            known = KNOWN_INCOMPATIBLE.get(version, {})
            outcomes = []
            for schema, check in checks.items():
                try:
                    outcomes.append(report(schema, *check.result(), known))
                except StepFailed as exc:
                    print(f"\n{schema or 'default'} schema\n  FAIL   migration: {exc}")
                    outcomes.append(False)
    return 0 if all(outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
