"""Healthcheck verification (`audit.verify()` and `flask audit check`) (#59)."""

from __future__ import annotations

import json
import re
import typing as t
from dataclasses import dataclass

import click
import sqlalchemy as sa
from flask import current_app, has_app_context
from flask.cli import with_appcontext
from sqlalchemy import orm
from sqlalchemy.exc import SQLAlchemyError

from .alembic.entities import AUDIT_FUNCTION_SIGNATURES
from .alembic.trigger import AUDIT_TRIGGER_NAMES
from .utils import postgres_array_literal

if t.TYPE_CHECKING:
    from flask_sqlalchemy import SQLAlchemy

    from .core import PostgreSQLAudit, _DatabaseState


def _extract_arg_types(signature: str) -> str:
    """Convert ``'foo(a int, b text)'`` to PostgreSQL ``oidvectortypes`` format ``'int, text'``."""
    inner = signature.split("(", 1)[1].rsplit(")", 1)[0].strip()
    if not inner:
        return ""
    types = []
    for part in inner.split(","):
        tokens = part.strip().split()
        # Strip leading parameter name (e.g. "row_data record" -> "record").
        types.append(" ".join(tokens[1:]) if len(tokens) > 1 else tokens[0])
    return ", ".join(types)


_REQUIRED_FUNCTIONS: tuple[tuple[str, str, str], ...] = tuple(
    sorted(
        (sig.split("(", 1)[0].strip(), _extract_arg_types(sig), sig)
        for sig in AUDIT_FUNCTION_SIGNATURES
    )
)

_WHEN_CLAUSE_RE = re.compile(
    r"\bWHEN\s*\((?P<when>.*)\)\s+EXECUTE\s+(?:FUNCTION|PROCEDURE)\b",
    re.IGNORECASE | re.DOTALL,
)
_QUOTED_NAME_LITERAL_RE = re.compile(r"'((?:[^']|'')*)'(?:::name)?")


@dataclass(frozen=True)
class VerificationIssue:
    """A single audit configuration or schema mismatch found by ``audit.verify()``."""

    category: str
    code: str
    target: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "category": self.category,
            "code": self.code,
            "target": self.target,
            "message": self.message,
        }


@dataclass(frozen=True)
class VerificationReport:
    """Structured result returned by ``audit.verify()``."""

    schema_name: str
    issues: tuple[VerificationIssue, ...] = ()

    @property
    def ok(self) -> bool:
        return len(self.issues) == 0

    def __bool__(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, t.Any]:
        return {
            "ok": self.ok,
            "schema_name": self.schema_name,
            "issues": [issue.to_dict() for issue in self.issues],
        }

    def raise_for_issues(self) -> None:
        from .core import ImproperlyConfigured

        if not self.ok:
            summary = "\n".join(
                f"- [{issue.code}] {issue.target}: {issue.message}"
                for issue in self.issues
            )
            raise ImproperlyConfigured(
                f"PostgreSQL audit verification failed with {len(self.issues)} "
                f"issue(s):\n{summary}"
            )


def _decode_trigger_args(tgargs: bytes | memoryview | None, tgnargs: int) -> list[str]:
    if not tgnargs or not tgargs:
        return []
    raw = bytes(tgargs)
    parts = raw.split(b"\x00")[:tgnargs]
    return [part.decode("utf-8", errors="replace") for part in parts]


def _expected_exclude_arg(exclude: t.Sequence[str]) -> str:
    literal = postgres_array_literal(exclude)
    return literal[1:-1].replace("''", "'")


def _trigger_exclude_matches(
    connection: sa.Connection, actual_arg: str, expected_exclude: t.Sequence[str]
) -> bool:
    if actual_arg == _expected_exclude_arg(expected_exclude):
        return True
    try:
        with connection.begin_nested():
            actual_exclude = connection.scalar(
                sa.text("SELECT CAST(:argument AS text[])"),
                {"argument": actual_arg},
            )
    except SQLAlchemyError:
        return False
    return actual_exclude == list(expected_exclude)


def _extract_when_clause(triggerdef: str) -> str | None:
    match = _WHEN_CLAUSE_RE.search(triggerdef)
    if match is None:
        return None
    return match.group("when")


def _when_matches_disable_roles(
    triggerdef: str, disable_roles: tuple[str, ...] | None
) -> bool:
    from .core import _stored_name

    when_clause = _extract_when_clause(triggerdef)
    if disable_roles is None:
        if when_clause is None:
            return False
        upper = when_clause.upper()
        return (
            "CURRENT_USER" not in upper
            and "GET_SETTING" in upper
            and "flask_pga.enable_audit" in when_clause
        )
    if not disable_roles:
        return when_clause is None
    if when_clause is None:
        return False
    upper = when_clause.upper()
    if (
        "CURRENT_USER" not in upper
        or "GET_SETTING" not in upper
        or "flask_pga.enable_audit" not in when_clause
    ):
        return False
    # Match greedily to the closing "]" of ARRAY[...] so role names containing
    # "]" are not truncated.
    array_match = re.search(
        r"ARRAY\s*\[(?P<roles>.*)\]", when_clause, re.IGNORECASE | re.DOTALL
    )
    if array_match is None:
        return False
    parsed_roles = {
        m.group(1).replace("''", "'")
        for m in _QUOTED_NAME_LITERAL_RE.finditer(array_match.group("roles"))
    }
    expected_roles = {_stored_name(role) for role in disable_roles}
    return parsed_roles == expected_roles


def _resolve_audit_schema_on_connection(
    audit: PostgreSQLAudit,
    connection: sa.Connection,
    state: _DatabaseState | None,
) -> str:
    if state is not None and state.schema_name is not None:
        return state.schema_name
    if audit.schema_name is not None:
        return audit.schema_name
    if (
        state is not None
        and state.default_schema_resolved
        and state.resolved_default_schema is not None
    ):
        return state.resolved_default_schema
    if audit._default_schema_override is not None:
        return audit._default_schema_override
    current = connection.scalar(sa.text("SELECT current_schema()"))
    return str(current) if current else "public"


def _verify_on_connection(
    audit: PostgreSQLAudit,
    connection: sa.Connection,
    *,
    state: _DatabaseState | None,
    check_orphans: bool,
) -> VerificationReport:
    from .alembic.setup import _is_sti_subclass
    from .core import (
        ImproperlyConfigured,
        _audit_truncate_enabled,
        _validate_audit_args,
    )

    if connection.dialect.name != "postgresql":
        raise ImproperlyConfigured(
            "audit.verify() requires a PostgreSQL connection; "
            f"got dialect {connection.dialect.name!r}."
        )

    issues: list[VerificationIssue] = []
    audit_schema = _resolve_audit_schema_on_connection(audit, connection, state)

    # 1. Check audit tables and required column types.
    table_rows = connection.execute(
        sa.text(
            """
            SELECT c.relname, a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod)
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            LEFT JOIN pg_catalog.pg_attribute AS a
                ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
            WHERE n.nspname = :schema
              AND c.relkind IN ('r', 'p')
              AND c.relname IN ('pga_transaction', 'pga_activity')
            """
        ),
        {"schema": audit_schema},
    ).all()

    tables_columns: dict[str, dict[str, str]] = {}
    for relname, attname, coltype in table_rows:
        cols = tables_columns.setdefault(relname, {})
        if attname is not None:
            cols[attname] = coltype

    transaction_cls = state.transaction_cls if state is not None else audit.Transaction
    activity_cls = state.activity_cls if state is not None else audit.Activity
    tx_expected_types: dict[str, str | None] = {
        col.name: None for col in transaction_cls.__table__.columns
    }
    tx_expected_types.update(
        {
            "native_transaction_id": "xid8",
            "source": None,
            "extra_data": "jsonb",
        }
    )
    act_expected_types: dict[str, str | None] = {
        col.name: None for col in activity_cls.__table__.columns
    }
    act_expected_types.update(
        {
            "native_transaction_id": "xid8",
            "row_key": "jsonb",
        }
    )
    required_columns: dict[str, dict[str, str | None]] = {
        "pga_transaction": tx_expected_types,
        "pga_activity": act_expected_types,
    }
    for tbl_name, expected_cols in required_columns.items():
        target_tbl = f"{audit_schema}.{tbl_name}"
        if tbl_name not in tables_columns:
            issues.append(
                VerificationIssue(
                    category="table",
                    code="missing_table",
                    target=target_tbl,
                    message=f"Required audit table {target_tbl!r} does not exist.",
                )
            )
            continue
        actual_cols = tables_columns[tbl_name]
        for col_name, expected_type in expected_cols.items():
            target_col = f"{target_tbl}.{col_name}"
            if col_name not in actual_cols:
                issues.append(
                    VerificationIssue(
                        category="column",
                        code="missing_column",
                        target=target_col,
                        message=(
                            f"Column {col_name!r} is missing from {target_tbl!r}; "
                            "run pending Alembic migrations."
                        ),
                    )
                )
            elif expected_type is not None and actual_cols[col_name] != expected_type:
                issues.append(
                    VerificationIssue(
                        category="column",
                        code="wrong_column_type",
                        target=target_col,
                        message=(
                            f"Column {target_col!r} has type {actual_cols[col_name]!r}, "
                            f"expected {expected_type!r}."
                        ),
                    )
                )

    # 2. Check required audit functions in audit_schema.
    func_rows = connection.execute(
        sa.text(
            """
            SELECT p.proname, pg_catalog.oidvectortypes(p.proargtypes)
            FROM pg_catalog.pg_proc AS p
            JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
            WHERE n.nspname = :schema
            """
        ),
        {"schema": audit_schema},
    ).all()
    installed_funcs = {(name, args) for name, args in func_rows}
    for fn_name, fn_args, sig in _REQUIRED_FUNCTIONS:
        if (fn_name, fn_args) not in installed_funcs:
            issues.append(
                VerificationIssue(
                    category="function",
                    code="missing_function",
                    target=f"{audit_schema}.{sig}",
                    message=(
                        f"Required audit function {audit_schema}.{sig} is missing."
                    ),
                )
            )

    # 3. Collect expected triggers per registered audited table.
    audit_classes = (
        state.pg_audit_classes if state is not None else audit.pg_audit_classes
    )
    default_table_schema: str | None = None
    if state is not None and state.default_schema_resolved:
        default_table_schema = state.resolved_default_schema
    elif audit._default_schema_override is not None:
        default_table_schema = audit._default_schema_override

    expected_tables: dict[tuple[str, str], tuple[list[str], bool]] = {}
    for cls in sorted(audit_classes, key=lambda c: c.__name__):
        mapper = sa.inspect(cls)
        if mapper.inherits is not None and _is_sti_subclass(mapper):
            continue
        if not isinstance(mapper.local_table, sa.Table):
            continue
        table = mapper.local_table
        if table.schema is not None:
            table_schema = table.schema
        else:
            if default_table_schema is None:
                current = connection.scalar(sa.text("SELECT current_schema()"))
                default_table_schema = str(current) if current else "public"
            table_schema = default_table_schema
        exclude = _validate_audit_args(cls, mapper, check_columns=False)
        truncate_enabled = _audit_truncate_enabled(cls, mapper)
        expected_tables[(table_schema, table.name)] = (exclude, truncate_enabled)

    # Fetch all non-internal audit triggers in the database in one catalog query.
    trigger_rows = connection.execute(
        sa.text(
            """
            SELECT
                tn.nspname AS table_schema,
                c.relname AS table_name,
                t.tgname AS trigger_name,
                t.tgenabled AS enabled,
                t.tgargs AS tgargs,
                t.tgnargs AS tgnargs,
                pg_catalog.pg_get_triggerdef(t.oid) AS triggerdef,
                pn.nspname AS func_schema,
                p.proname AS func_name
            FROM pg_catalog.pg_trigger AS t
            JOIN pg_catalog.pg_class AS c ON c.oid = t.tgrelid
            JOIN pg_catalog.pg_namespace AS tn ON tn.oid = c.relnamespace
            JOIN pg_catalog.pg_proc AS p ON p.oid = t.tgfoid
            JOIN pg_catalog.pg_namespace AS pn ON pn.oid = p.pronamespace
            WHERE NOT t.tgisinternal
              AND tn.nspname NOT IN ('pg_catalog', 'information_schema')
              AND tn.nspname NOT LIKE 'pg_toast%'
              AND tn.nspname NOT LIKE 'pg_temp%'
              AND t.tgname = ANY(:names)
            ORDER BY tn.nspname, c.relname, t.tgname
            """
        ),
        {"names": list(AUDIT_TRIGGER_NAMES)},
    ).all()

    installed_by_table: dict[tuple[str, str], dict[str, t.Any]] = {}
    for row in trigger_rows:
        key = (row.table_schema, row.table_name)
        installed_by_table.setdefault(key, {})[row.trigger_name] = row

    for (tbl_schema, tbl_name), (exclude, truncate_enabled) in sorted(
        expected_tables.items()
    ):
        table_triggers = installed_by_table.get((tbl_schema, tbl_name), {})
        expected_names = [
            "audit_trigger_insert",
            "audit_trigger_update",
            "audit_trigger_delete",
        ]
        if truncate_enabled:
            expected_names.append("audit_trigger_truncate")
        expected_arg = _expected_exclude_arg(exclude)

        for trig_name in expected_names:
            target_trig = f"{tbl_schema}.{tbl_name}.{trig_name}"
            row = table_triggers.get(trig_name)
            if row is None:
                issues.append(
                    VerificationIssue(
                        category="trigger",
                        code="missing_trigger",
                        target=target_trig,
                        message=(
                            f"Audit trigger {trig_name!r} is missing on "
                            f"{tbl_schema}.{tbl_name}; run pending migrations."
                        ),
                    )
                )
                continue
            if row.enabled in ("D", "R"):
                reason = (
                    "disabled (tgenabled = 'D')"
                    if row.enabled == "D"
                    else "enabled for replica sessions only (tgenabled = 'R')"
                )
                issues.append(
                    VerificationIssue(
                        category="trigger",
                        code="disabled_trigger",
                        target=target_trig,
                        message=(
                            f"Audit trigger {trig_name!r} on {tbl_schema}.{tbl_name} "
                            f"is {reason} and will not fire in normal sessions."
                        ),
                    )
                )
            if row.func_schema != audit_schema or row.func_name != "create_activity":
                issues.append(
                    VerificationIssue(
                        category="trigger",
                        code="stale_trigger",
                        target=target_trig,
                        message=(
                            f"Audit trigger {trig_name!r} calls "
                            f"{row.func_schema}.{row.func_name}(), expected "
                            f"{audit_schema}.create_activity()."
                        ),
                    )
                )
                continue
            if trig_name != "audit_trigger_truncate":
                args = _decode_trigger_args(row.tgargs, row.tgnargs)
                actual_arg = args[0] if args else ""
                if not _trigger_exclude_matches(connection, actual_arg, exclude):
                    issues.append(
                        VerificationIssue(
                            category="trigger",
                            code="stale_trigger",
                            target=target_trig,
                            message=(
                                f"Audit trigger {trig_name!r} excludes {actual_arg!r}, "
                                f"expected {expected_arg!r}."
                            ),
                        )
                    )
                    continue
            if not _when_matches_disable_roles(row.triggerdef, audit.disable_roles):
                issues.append(
                    VerificationIssue(
                        category="trigger",
                        code="stale_trigger",
                        target=target_trig,
                        message=(
                            f"Audit trigger {trig_name!r} WHEN clause does not match "
                            f"disable_roles={audit.disable_roles!r}."
                        ),
                    )
                )

        if not truncate_enabled and "audit_trigger_truncate" in table_triggers:
            row = table_triggers["audit_trigger_truncate"]
            if row.func_schema == audit_schema and row.func_name == "create_activity":
                issues.append(
                    VerificationIssue(
                        category="trigger",
                        code="stale_trigger",
                        target=f"{tbl_schema}.{tbl_name}.audit_trigger_truncate",
                        message=(
                            f"audit_trigger_truncate is still installed on "
                            f"{tbl_schema}.{tbl_name} even though truncate=False."
                        ),
                    )
                )

    # 4. Optionally detect orphaned audit triggers belonging to this audit schema.
    if check_orphans:
        for (tbl_schema, tbl_name), trig_map in sorted(installed_by_table.items()):
            if (tbl_schema, tbl_name) in expected_tables:
                continue
            for trig_name, row in sorted(trig_map.items()):
                if (
                    row.func_schema == audit_schema
                    and row.func_name == "create_activity"
                ):
                    issues.append(
                        VerificationIssue(
                            category="orphan_trigger",
                            code="orphan_trigger",
                            target=f"{tbl_schema}.{tbl_name}.{trig_name}",
                            message=(
                                f"Orphaned audit trigger {trig_name!r} found on "
                                f"{tbl_schema}.{tbl_name}, which has no registered "
                                "Audit model."
                            ),
                        )
                    )

    return VerificationReport(schema_name=audit_schema, issues=tuple(issues))


def verify_audit(
    audit: PostgreSQLAudit,
    connection: (
        sa.Connection | sa.Engine | orm.Session | orm.scoped_session[t.Any] | None
    ) = None,
    *,
    check_orphans: bool = True,
    db: SQLAlchemy | None = None,
) -> VerificationReport:
    """Inspect PostgreSQL catalogs and report missing, disabled, stale, or orphaned audit objects."""
    from .core import (
        ImproperlyConfigured,
        _database_states,
        _resolve_session,
        _run_in_app_context,
    )

    if db is not None:
        state = _database_states.get(db)
        if state is None or state.audit is not audit:
            raise ImproperlyConfigured(
                "The given SQLAlchemy instance is not initialized with this PostgreSQLAudit."
            )
    else:
        state = audit._active_state()

    if connection is None:
        target_db = db or (state.db if state is not None else audit._db)
        if target_db is None:
            raise ImproperlyConfigured(
                "PostgreSQLAudit is not initialized with a SQLAlchemy database; "
                "pass a connection or call init_app() first."
            )
        target_app = state.app if state is not None else audit._app
        if has_app_context() and current_app.extensions.get("sqlalchemy") is target_db:
            engine = target_db.engine
        elif target_app is not None:
            engine = _run_in_app_context(target_app, lambda: target_db.engine)
        else:
            engine = target_db.engine
        with engine.connect() as conn:
            return _verify_on_connection(
                audit, conn, state=state, check_orphans=check_orphans
            )

    if isinstance(connection, sa.Connection):
        return _verify_on_connection(
            audit, connection, state=state, check_orphans=check_orphans
        )
    if isinstance(connection, sa.Engine):
        with connection.connect() as conn:
            return _verify_on_connection(
                audit, conn, state=state, check_orphans=check_orphans
            )
    if isinstance(connection, (orm.Session, orm.scoped_session)):
        resolved_session = _resolve_session(connection)
        return _verify_on_connection(
            audit,
            resolved_session.connection(),
            state=state,
            check_orphans=check_orphans,
        )
    raise TypeError(
        "verify() expects a SQLAlchemy Connection, Engine, Session, scoped_session, or None; "
        f"got {type(connection).__name__}"
    )


class _AuditCLIGroup(click.Group):
    """Click group marker for the package's built-in ``flask audit`` commands."""


def create_audit_cli() -> click.Group:
    """Create the ``flask audit`` Click command group."""

    @click.group(
        "audit",
        cls=_AuditCLIGroup,
        help="Inspect and verify PostgreSQL audit setup.",
    )
    def audit_cli() -> None:
        pass

    @audit_cli.command("check", help="Verify audit tables, functions, and triggers.")
    @click.option(
        "--no-orphans",
        is_flag=True,
        default=False,
        help="Skip checking for orphaned audit triggers on un-audited tables.",
    )
    @click.option(
        "--json",
        "as_json",
        is_flag=True,
        default=False,
        help="Output the verification report as JSON.",
    )
    @with_appcontext
    def check_command(no_orphans: bool, as_json: bool) -> None:
        audit: PostgreSQLAudit | None = current_app.extensions.get("postgresql-audit")
        if audit is None:
            raise click.ClickException(
                "PostgreSQLAudit is not initialized on this Flask application."
            )
        report = audit.verify(check_orphans=not no_orphans)
        if as_json:
            click.echo(json.dumps(report.to_dict(), indent=2))
        elif report.ok:
            click.echo(f"Audit verification passed (schema: {report.schema_name}).")
        else:
            click.echo(
                f"Audit verification failed with {len(report.issues)} issue(s) "
                f"(schema: {report.schema_name}):",
                err=True,
            )
            for issue in report.issues:
                click.echo(
                    f"  - [{issue.code}] {issue.target}: {issue.message}", err=True
                )
        if not report.ok:
            raise SystemExit(1)

    return audit_cli
