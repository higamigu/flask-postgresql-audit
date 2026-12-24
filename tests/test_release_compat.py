import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest
import sqlalchemy as sa

from tests.utils import REPO_ROOT

COMPAT = REPO_ROOT / "scripts" / "release_compat"


@pytest.fixture(autouse=True)
def join_transaction_mode():
    yield


def _database_url(name: str) -> str:
    env = os.environ.get
    user = quote(env("POSTGRES_USER", "postgres"), safe="")
    password = quote(env("POSTGRES_PASSWORD", "postgres"), safe="")
    port = env("POSTGRES_PORT", "5432")
    driver = env("POSTGRES_DRIVER", "psycopg")
    return f"postgresql+{driver}://{user}:{password}@localhost:{port}/{name}"


def _run_worker(env: dict[str, str], *args: str) -> list[str]:
    result = subprocess.run(
        [sys.executable, str(COMPAT / "worker.py"), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"worker.py {' '.join(args)} failed:\n{result.stderr}\n{result.stdout}"
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(
    "use_actor_cls", [True, False], ids=["actor_cls", "text_actor"]
)
def test_release_compat_covers_optional_features_and_history(
    tmp_path: Path, use_actor_cls: bool
):
    if not (COMPAT / "worker.py").exists():
        pytest.skip("scripts/ is not included in the sdist")

    schema = os.environ.get("SCHEMA_NAME", "")
    audit_schema = schema or "public"
    mode = "actor_cls" if use_actor_cls else "text_actor"
    database = f"pga_compat_test_{os.getpid()}_{schema or 'default'}_{mode}"
    migrations = tmp_path / "migrations"
    (migrations / "versions").mkdir(parents=True)
    shutil.copy(COMPAT / "env.py", migrations)
    shutil.copy(REPO_ROOT / "tests" / "migrations" / "script.py.mako", migrations)

    maintenance_db = os.environ.get("POSTGRES_DB", "postgres")
    admin_engine = sa.create_engine(
        _database_url(maintenance_db), isolation_level="AUTOCOMMIT"
    )
    with admin_engine.connect() as conn:
        conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
        conn.execute(sa.text(f'CREATE DATABASE "{database}"'))

    env = {
        **os.environ,
        "COMPAT_DATABASE_URL": _database_url(database),
        "COMPAT_SCHEMA": schema,
        "COMPAT_ACTOR_CLS": "1" if use_actor_cls else "0",
        "PYTHONPATH": str(COMPAT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    target_engine = sa.create_engine(_database_url(database))
    try:
        ops = _run_worker(env, "migrate", str(migrations))
        assert ops

        assert _run_worker(env, "write", "1") == []
        assert _run_worker(env, "write", "2") == []

        inspector = sa.inspect(target_engine)

        # 1. actor_cls adds a foreign key from pga_transaction.actor_id; default does not
        tx_fks = inspector.get_foreign_keys("pga_transaction", schema=audit_schema)
        has_actor_fk = any(
            fk["constrained_columns"] == ["actor_id"]
            and fk["referred_table"] == "compat_account"
            for fk in tx_fks
        )
        assert has_actor_fk is use_actor_cls

        # 2. DocumentStaging table + docstatus_enum + staging activities
        with target_engine.connect() as conn:
            has_enum = conn.execute(
                sa.text("SELECT 1 FROM pg_type WHERE typname = 'docstatus_enum'")
            ).scalar()
            assert has_enum == 1, "Expected docstatus_enum type to exist"

            doc_activities = conn.execute(
                sa.text(
                    f'SELECT COUNT(*) FROM "{audit_schema}".pga_activity '
                    "WHERE table_name = 'compat_document'"
                )
            ).scalar()
            assert doc_activities and doc_activities > 0, (
                "Expected audited activities for DocumentStaging table"
            )

            # 3. Excluded column exists on compat_item and never appears in pga_activity
            item_cols = {col["name"] for col in inspector.get_columns("compat_item")}
            assert "secret" in item_cols, "Expected excluded column 'secret'"

            leaked = conn.execute(
                sa.text(
                    f'SELECT COUNT(*) FROM "{audit_schema}".pga_activity '
                    "WHERE table_name = 'compat_item' "
                    "AND (old_data ? 'secret' OR changed_data ? 'secret')"
                )
            ).scalar()
            assert leaked == 0

            # 4. Custom PGAggregate exists in public schema
            has_agg = conn.execute(
                sa.text(
                    "SELECT COUNT(*) FROM pg_proc p "
                    "JOIN pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = 'public' "
                    "AND p.proname = 'compat_sum' "
                    "AND p.prokind = 'a'"
                ),
            ).scalar()
            assert has_agg == 1, "Expected compat_sum aggregate in public"

            # 5. Retained pre-migration rows remain in each audited table
            for table in (
                "compat_item",
                "compat_membership",
                "compat_reading",
                "compat_document",
            ):
                count = conn.execute(
                    sa.text(f'SELECT COUNT(*) FROM "{table}"')
                ).scalar()
                assert count == 1, f"Expected 1 retained row in {table}, got {count}"

            # 6. Detaching a pre-migration activity's transaction is caught
            orig_tx_id = conn.execute(
                sa.text(
                    f'SELECT transaction_id FROM "{audit_schema}".pga_activity '
                    "WHERE table_name = 'compat_item' ORDER BY id LIMIT 1"
                )
            ).scalar()
            orig_act_id = conn.execute(
                sa.text(
                    f'SELECT id FROM "{audit_schema}".pga_activity '
                    "WHERE table_name = 'compat_item' ORDER BY id LIMIT 1"
                )
            ).scalar()
            conn.execute(
                sa.text(
                    f'UPDATE "{audit_schema}".pga_activity '
                    "SET transaction_id = NULL WHERE id = :id"
                ),
                {"id": orig_act_id},
            )
            conn.commit()

        tx_problems = _run_worker(env, "write", "3")
        assert any("lost their transaction or actor" in p for p in tx_problems), (
            f"Expected lost transaction/actor problem, got {tx_problems}"
        )

        # Restore transaction_id, then corrupt pre-migration row_key
        with target_engine.connect() as conn:
            conn.execute(
                sa.text(
                    f'UPDATE "{audit_schema}".pga_activity '
                    "SET transaction_id = :tx_id WHERE id = :id"
                ),
                {"tx_id": orig_tx_id, "id": orig_act_id},
            )
            conn.execute(
                sa.text(
                    f'UPDATE "{audit_schema}".pga_activity '
                    "SET row_key = '[\"-999\"]'::jsonb "
                    "WHERE table_name = 'compat_item' "
                    "AND row_key = (SELECT jsonb_build_array(id::text) FROM compat_item LIMIT 1)"
                )
            )
            conn.commit()

        key_problems = _run_worker(env, "write", "4")
        assert any(
            "fetch_activity(compat_item)" in p and "(pre-migration row)" in p
            for p in key_problems
        ), f"Expected pre-migration row history problem, got {key_problems}"

        # 7. Dropping the actor FK is caught when actor_cls is enabled
        if use_actor_cls:
            fk_name = next(
                fk["name"]
                for fk in tx_fks
                if fk["constrained_columns"] == ["actor_id"]
                and fk["referred_table"] == "compat_account"
            )
            with target_engine.connect() as conn:
                conn.execute(
                    sa.text(
                        f'ALTER TABLE "{audit_schema}".pga_transaction '
                        f'DROP CONSTRAINT "{fk_name}"'
                    )
                )
                conn.commit()

            fk_problems = _run_worker(env, "write", "5")
            assert any(
                "foreign key to compat_account is missing" in p for p in fk_problems
            ), f"Expected missing actor FK problem, got {fk_problems}"
    finally:
        target_engine.dispose()
        with admin_engine.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
        admin_engine.dispose()
