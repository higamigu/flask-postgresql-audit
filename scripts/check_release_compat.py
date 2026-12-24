#!/usr/bin/env python3
"""Check that the previous release and this checkout can share a database.

A release's migration must keep working with the previous release's code, so
that applications can deploy and migrate in either order. This installs both
versions in separate environments, then writes audited rows with each of them
before and after the migration, and with the previous release after a downgrade.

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
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

from check_dist import package_version

ROOT = Path(__file__).resolve().parent.parent
COMPAT = ROOT / "scripts" / "release_compat"
DISTRIBUTION = "flask-postgresql-audit"

PREVIOUS_BEFORE = "previous code before the migration"
CURRENT_BEFORE = "current code before the migration"
PREVIOUS_AFTER = "previous code after the migration"
CURRENT_AFTER = "current code after the migration"
PREVIOUS_DOWNGRADED = "previous code after the downgrade"

# Deliberate incompatibilities, by previous version: the reason, and a text that each
# reported problem must contain, so that other failures are not hidden. Since 1.3.1,
# each one must also be a BREAKING CHANGE in CHANGES.md that states the required deploy
# order. A listed scenario that works again is reported too, so the list cannot go stale.
KNOWN_INCOMPATIBLE: dict[str, dict[str, tuple[str, str]]] = {
    "1.2.3": {
        CURRENT_BEFORE: (
            "1.3.0 orders composite row_key values by column name",
            "fetch_activity(compat_membership) found 0 of 2 rows",
        ),
        PREVIOUS_AFTER: (
            "1.3.0 drops the constraint named by 1.2.x inserts",
            'constraint "pga_transaction_unique_native_tx_id"',
        ),
    },
    "1.3.3": {
        PREVIOUS_AFTER: (
            "1.4.0 records timestamptz keys in UTC, not in the session's TimeZone",
            "fetch_activity(compat_reading) found 0 of 2 rows",
        ),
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
    user = quote(env("POSTGRES_USER", "postgres"), safe="")
    password = quote(env("POSTGRES_PASSWORD", "postgres"), safe="")
    port = env("POSTGRES_PORT", "5432")
    return f"postgresql+psycopg://{user}:{password}@localhost:{port}/{name}"


def execute(python: Path, statement: str) -> None:
    code = (
        "import os, sys, sqlalchemy as sa\n"
        "url = os.environ['COMPAT_DATABASE_URL']\n"
        "engine = sa.create_engine(url, isolation_level='AUTOCOMMIT')\n"
        "with engine.connect() as connection:\n"
        "    connection.execute(sa.text(sys.argv[1]))\n"
    )
    maintenance = os.environ.get("POSTGRES_DB", "postgres")
    # Arguments are printed when the command fails, and the URL has a password.
    env = {**os.environ, "COMPAT_DATABASE_URL": database_url(maintenance)}
    subprocess.run([python, "-c", code, statement], check=True, env=env)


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
    schema: str, previous: Path, current: Path, workdir: Path, *, actor_cls: bool = True
) -> tuple[dict[str, list[str]], list[str]]:
    """Return the problems of each scenario, and the migration's operations."""
    actor_tag = "actor_cls" if actor_cls else "text_actor"
    database = f"pga_compat_{os.getpid()}_{schema or 'default'}_{actor_tag}"
    migrations = workdir / f"migrations_{schema or 'default'}_{actor_tag}"
    (migrations / "versions").mkdir(parents=True)
    shutil.copy(COMPAT / "env.py", migrations)
    shutil.copy(ROOT / "tests" / "migrations" / "script.py.mako", migrations)
    env = {
        **os.environ,
        "COMPAT_DATABASE_URL": database_url(database),
        "COMPAT_SCHEMA": schema,
        "COMPAT_ACTOR_CLS": "1" if actor_cls else "0",
        "PYTHONPATH": str(COMPAT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    results: dict[str, list[str]] = {}
    operations: list[str] = []

    def alembic(step: str, python: Path, action: str) -> list[str]:
        try:
            return run_step(python, env, action, str(migrations))
        except StepFailed as exc:
            results[step] = [str(exc)]
            raise

    def write(scenario: str, python: Path) -> None:
        try:
            results[scenario] = run_step(python, env, "write", str(len(results) + 1))
        except StepFailed as exc:
            results[scenario] = [str(exc)]

    execute(current, f'CREATE DATABASE "{database}"')
    try:
        alembic("creating the previous version's tables", previous, "migrate")
        write(PREVIOUS_BEFORE, previous)
        write(CURRENT_BEFORE, current)
        operations = alembic("applying the migration", current, "migrate")
        write(PREVIOUS_AFTER, previous)
        write(CURRENT_AFTER, current)
        alembic("downgrading the migration", current, "downgrade")
        write(PREVIOUS_DOWNGRADED, previous)
    except StepFailed:
        pass  # recorded in the results; the next steps depend on this one
    finally:
        execute(current, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
    return results, operations


def report(
    label: str,
    results: dict[str, list[str]],
    operations: list[str],
    known: dict[str, tuple[str, str]],
) -> bool:
    print(f"\n{label}")
    print(f"  migration operations: {', '.join(operations) or 'none'}")
    ok = True
    for scenario, problems in results.items():
        reason, expected = known.get(scenario, ("", ""))
        if problems and reason and all(expected in problem for problem in problems):
            print(f"  KNOWN  {scenario}: {reason}")
            for problem in problems:
                print(f"         {problem}")
        elif problems:
            ok = False
            print(f"  FAIL   {scenario}")
            for problem in problems:
                print(f"         {problem}")
        elif reason:
            ok = False
            print(f"  FAIL   {scenario}: works, but is listed in KNOWN_INCOMPATIBLE")
        else:
            print(f"  ok     {scenario}")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--previous",
        help="previous version to compare with (default: the latest on PyPI that is "
        "not newer than this checkout)",
    )
    args = parser.parse_args()
    wanted = f"=={args.previous}" if args.previous else f"<={package_version()}"
    requirement = DISTRIBUTION + wanted
    # Exit normally, so that the databases and environments are removed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))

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

            variants = [
                ("", False),
                ("", True),
                ("audit", False),
                ("audit", True),
            ]
            checks = {
                f"{schema or 'default'} schema ({'actor_cls' if actor_cls else 'text actor_id'})": executor.submit(
                    check_schema,
                    schema,
                    previous,
                    current,
                    workdir,
                    actor_cls=actor_cls,
                )
                for schema, actor_cls in variants
            }
            known = KNOWN_INCOMPATIBLE.get(version, {})
            outcomes = [
                report(label, *check.result(), known) for label, check in checks.items()
            ]
    return 0 if all(outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
