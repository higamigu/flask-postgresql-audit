# Flask-PostgreSQL-Audit

![BuildStatus](https://github.com/higamigu/flask-postgresql-audit/actions/workflows/test.yml/badge.svg?branch=main)
[![VersionStatus](https://img.shields.io/pypi/v/flask-postgresql-audit.svg)](https://pypi.org/project/flask-postgresql-audit/)

Auditing extension for Flask-SQLAlchemy with PostgreSQL.
Forked from [PostgreSQL-Audit](https://github.com/kvesteri/postgresql-audit), tries to combine the best of breed from existing solutions such as
[SQLAlchemy-Continuum](https://github.com/kvesteri/SQLAlchemy-Continuum),
[Papertrail](https://github.com/airblade/paper_trail) and especially
[Audit Trigger by 2ndQuadrant](https://github.com/2ndQuadrant/audit-trigger).

-   Stores audit records into single table called `pga_activity`
-   Uses trigger based approach to keep INSERTs, UPDATEs
    and DELETEs as fast as possible
-   Tracks and stores actor identities into table called `pga_transaction`
-   Uses Alembic and Alembic-Utils to generate necessary database objects for migration

## Installation

Requires Python 3.11+, SQLAlchemy 2.0.45+, and PostgreSQL 14+.

```
pip install flask-postgresql-audit
```
or using `uv`
```
uv add flask-postgresql-audit
```
or install directly from this repo
```
uv add git+https://github.com/higamigu/flask-postgresql-audit --tag v1.2.0
```

The package installs [psycopg 3](https://www.psycopg.org/psycopg3/) as its default
PostgreSQL driver. If your application uses the legacy `psycopg2` driver,
install it with the optional extra:

```
pip install "flask-postgresql-audit[psycopg2]"
```

## Database Drivers

Both psycopg 3 and psycopg2 are supported. Select the driver in your
SQLAlchemy database URL:

``` python
# psycopg 3 (default)
SQLALCHEMY_DATABASE_URI = "postgresql+psycopg://user:password@localhost/database"

# psycopg2
SQLALCHEMY_DATABASE_URI = "postgresql+psycopg2://user:password@localhost/database"
```

The extension requires Python 3.11 or newer and is tested on Python 3.11 through
3.15.

## Usage

``` python
from flask_sqlalchemy import SQLAlchemy
from flask_postgresql_audit import PostgreSQLAudit, Audit

from my_app import app  # your flask app

db = SQLAlchemy()
audit = PostgreSQLAudit()


class Article(db.Model, Audit):
    __tablename__ = "article"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String)


db.init_app(app)
audit.init_app(app, db)

article = Article(name="Some article")
db.session.add(article)
db.session.commit()
```
Before generating migrations, wire `reorder_migration_ops` and
`chain_revision_directives` into `alembic/env.py` so schema creation, tables,
audit functions and triggers are emitted in dependency order:

``` python
from flask_postgresql_audit.alembic import (
    chain_revision_directives,
    reorder_migration_ops,
)

# Inside run_migrations_online():
context.configure(
    connection=connection,
    target_metadata=target_metadata,
    include_schemas=True,  # needed when using a custom schema_name
    process_revision_directives=chain_revision_directives(
        reorder_migration_ops,
        process_revision_directives,
    ),
)
```

Then generate migration file
```
flask db migrate -m "pg audit initial migration"
flask db upgrade
```

Now we can check the newly created activity.

``` python
from sqlalchemy import desc, select

activity = db.session.scalar(select(audit.Activity))
activity.id  # 1
activity.table_name  # 'article'
activity.verb  # 'insert'
activity.row_key  # ['1']
activity.old_data  # {}
activity.changed_data  # {'id': 1, 'name': 'Some article'}
```

``` python
article.name = "Some other article"
db.session.commit()

activity = db.session.scalar(select(audit.Activity).order_by(desc("id")))
activity.id  # 2
activity.table_name  # 'article'
activity.verb  # 'update'
activity.row_key  # ['1']
activity.old_data  # {'id': 1, 'name': 'Some article'}
activity.changed_data  # {'name': 'Some other article'}
```

``` python
db.session.delete(article)
db.session.commit()

activity = db.session.scalar(select(audit.Activity).order_by(desc("id")))
activity.id  # 3
activity.table_name  # 'article'
activity.verb  # 'delete'
activity.row_key  # ['1']
activity.old_data  # {'id': 1, 'name': 'Some other article'}
activity.changed_data  # {}
```

## Querying Activity History

Instead of querying `audit.Activity` manually, you can use `fetch_activity()` to retrieve the audit trail for a model class, a single model instance, or a sequence/list of model instances:

``` python
# Query activity for a specific model class (e.g. Article)
stmt = audit.fetch_activity(Article)
activities = db.session.execute(stmt).all()

# Query activity for a specific article instance
stmt = audit.fetch_activity(article)
activities = db.session.execute(stmt).all()

# Query activity for multiple instances
stmt = audit.fetch_activity([article1, article2])
activities = db.session.execute(stmt).all()
```

The returned statement is a SQLAlchemy `select` object that joins `Activity` and `Transaction` tables, ordered by activity ID descending. It selects `id`, `verb`, `table_name`, the activity and transaction timestamps, transaction address and actor, `old_data`, and `changed_data`, with `schema_name`, `row_key`, and `transaction_id` appended as additional columns at the end. Row keys are computed from primary key values, so newly flushed, detached, expired, and deleted instances can be queried without reloading. Composite primary-key values are ordered by database column name in both stored `row_key` values and `fetch_activity(instance)` lookups, independent of physical or model column order. For joined-table inheritance, querying a subclass model or instance includes activity for its own table and every inherited table in its mapper chain. Passing a string, bytes, a non-`Audit` model or instance, or a sequence containing non-`Audit` values raises `TypeError`. You can further customize or execute this statement.

## Different Schema
You can isolate `pg_audit` objects entirely to a different schema by doing

``` python
from flask_postgresql_audit import PostgreSQLAudit

audit = PostgreSQLAudit(schema_name="audit")

...
```
Quote schema names that need it (for example mixed-case or hyphenated names) as
normal PostgreSQL identifiers; embedded double quotes in `schema_name` are not
supported.

When `schema_name` is omitted, `init_app()` resolves the default schema from
`current_schema()` using the default engine's `search_path` (falling back to
`public`). Pass `default_schema="public"` (or set `schema_name="public"`) to
keep audit functions and tables in `public`; old `public.*` audit functions are
not removed automatically when the default schema changes. Models without an
explicit `__table_args__["schema"]` use the same resolved default schema for
triggers and `fetch_activity()`.

And then you need to tell alembic to track other than `public` schema by adding following line in `alembic/env.py`
``` python
...

def run_migrations_online():
    connectable = get_engine()

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=get_metadata(),
            include_schemas=True, # add this arg
            ...
        )

        with context.begin_transaction():
            context.run_migrations()

...
```

## Custom Actor ID getter
You can customize actor id getter function by doing the following. Here is an example using `current_user` from `flask_jwt_extended` library.

``` python
from flask_jwt_extended import jwt_required, current_user


@jwt_required(optional=True)
def actor_id_getter():
    try:
        return current_user.email or None
    except Exception:
        return None


...

audit = PostgreSQLAudit(actor_id_getter=actor_id_getter)

...
```

Auditing creates `pga_transaction` rows for ORM `Session` writes and raw DML
executed through `session.execute()`, preserving actor and client address
attribution. Writes through `session.connection().execute()`, Core connections,
other database clients, or statement shapes the listener does not classify as
DML create a placeholder `pga_transaction` row with `actor_id` and
`client_addr` set to `NULL`, so their activities still have a non-null
`transaction_id`. If an ORM `Session` write later in the same transaction
upgrades a placeholder row, that row receives the Session's actor and client
address, and earlier Core activities in the transaction are attributed to it as
well. Database-level `ON DELETE CASCADE` and `SET NULL` changes on audited child
tables follow the same rules. A `pga_transaction` row is created for each
`Session` transaction that performs a DML statement or flush, even if no audited
table changes. Session listeners skip non-PostgreSQL binds and binds other than
the one containing `pga_transaction`; writes on another PostgreSQL database get
placeholder rows from that database's audit trigger. If `pga_transaction` is
missing on the PostgreSQL bind, Session writes log one warning and skip the
transaction row instead of failing on the missing table. Regenerate and apply
migrations so `create_activity()` uses the placeholder behavior for Core and
database-client writes.

## Options

### Excluding columns from auditing

Set `__audit_args__ = {"exclude": [...]}` on an audited model to omit
columns from `old_data` and `changed_data`:

``` python
class Article(db.Model, Audit):
    __tablename__ = "article"
    __audit_args__ = {"exclude": ["secret"]}

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String)
    secret = db.Column(db.String)
```

Excluded column names must match the database column names, not the ORM
attribute names. An update that changes only excluded columns creates no
`update` activity. Changing the list changes the generated triggers, so run
`flask db migrate` and `flask db upgrade` after changing it.

`__audit_args__` is validated when audit triggers are registered and after
mapper configuration, as well as before autogenerate and audited object
modification checks. Validation fails closed: unsupported keys, string or
non-iterable `exclude` values, non-string entries, and unknown database column
names raise `ImproperlyConfigured` instead of silently auditing excluded
columns. For joined-table inheritance, exclude a parent-table column on the
parent class because each table's trigger uses the class that owns that table.

### `changed_data` format

For `update` activities, `changed_data` contains the full new value of every
changed top-level column. Nested JSONB objects are not recursively diffed, so
removed nested keys are included in the new column value. Use `jsonb_diff()` if
you need a recursive nested diff at query time. Rows are correlated between the
old and new transition tables by primary-key value; unmatched old and new keys
from a primary-key change are recorded as `delete`/`insert` activities. Tables
without a primary key record each updated row as a `delete` and an `insert`, even
when nothing changed or only excluded columns changed.

### Recording removed JSONB keys

The `jsonb_subtract()` and `jsonb_diff()` query helpers default to a LEFT OUTER
JOIN, which only keeps keys present in the new value. Pass
`jsonb_subtract_verbose=True` to use a FULL OUTER JOIN in those helpers so
removed keys are returned with `null` values:

``` python
audit = PostgreSQLAudit(jsonb_subtract_verbose=True)
```

This option affects only the query helper functions; stored update
`changed_data` always uses the shallow top-level format described in the
`changed_data` format section. Compare `changed_data` with `old_data` or call
`jsonb_diff()` to find removed nested keys. Because the option changes database
function definitions, run `flask db migrate` and `flask db upgrade` after
changing it. Passing `False` keeps the default mode; if you previously passed
`False` and relied on verbose mode, pass `True` and regenerate migrations.
Unknown `PostgreSQLAudit` keyword arguments raise `TypeError`.

### Disabling auditing

Use `with audit.disable(session):` to disable auditing for one session. Other
sessions remain audited. `audit.pg_audit_enabled` is a context-wide property and
reports `False` while any `disable()` block is active in the current context;
use `audit.is_enabled_for(session)` to check whether a specific session is
currently audited.

## Enable Alembic Logger
You can enable alembic logger for `pg_audit` by adding the following to your `alembic.ini`
``` ini
# Logging configuration
[loggers]
keys = root,sqlalchemy,alembic,alembic_utils,pg_audit # add 'pg_audit' here

...

[logger_pg_audit]  # and add the logger for pg_audit here
level = INFO
handlers =
qualname = pg_audit
```

## Troubleshooting

### Activity not being recorded?

1. **Check triggers are installed**: Run `flask db upgrade` after installing the extension
2. **Verify audit is initialized**: Ensure you called `audit.init_app(app, db)` before using models
3. **Commit after changes**: Audit records are only created on `db.session.commit()`

### Actor tracking not working?

The default actor ID getter tries to import `flask_login.current_user`. If you're not using Flask-Login:

1. Provide your own `actor_id_getter` function:
   ```python
   def my_actor_id():
       return current_user.id if current_user.is_authenticated else None
   ```

2. Pass it to the extension: `audit = PostgreSQLAudit(actor_id_getter=my_actor_id)`

### Using a custom schema?

1. Set schema when creating audit: `audit = PostgreSQLAudit(schema_name="my_schema")`
2. Configure Alembic to track multiple schemas (see "Different Schema" section)
3. Add `"include_schemas=True"` to `alembic/env.py` in `run_migrations_online()`

### Fetching activity for custom models?

The `fetch_activity()` method works with:
- A model class: `audit.fetch_activity(MyModel)`
- A single instance: `audit.fetch_activity(my_instance)`
- Multiple instances: `audit.fetch_activity([instance1, instance2])`

### Migration dependency or trigger ordering issues?

Make sure `reorder_migration_ops` and `chain_revision_directives` are wired
into `alembic/env.py` as shown in [Usage](#usage).

`reorder_migration_ops` only reorders `flask_postgresql_audit` entities and
`PGTrigger`s. Other `alembic_utils` entities keep their generated order, so a
user entity that calls an audit function (such as `${schema_prefix}jsonb_diff`)
in the same migration must be registered or ordered after the audit entities.

`reorder_migration_ops` also adds the required `USING` clauses when
`native_transaction_id` is migrated between `bigint` and `xid8`. When the
database still has the exclusion constraint on
`pga_transaction.native_transaction_id` used by releases before 1.2.0,
autogenerate drops it before creating the replacement non-unique index and
restores it again on downgrade (recreating the `btree_gist` extension if
needed), so the generated migration can be applied as-is.

### Upgrading to 1.2.0 or later?

1.2.0 introduced the `pg_current_xact_id()` and `xid8` requirement
(PostgreSQL 13 or newer). Starting with 1.2.2, the minimum supported version
is **PostgreSQL 14 or newer**. Starting with 1.3.0, `init_app()` checks
`server_version_num` and raises `ImproperlyConfigured` when the server is
older than PostgreSQL 14.

Generate and apply the migration **before** deploying the new package version.
1.2.0 writes `xid8` values into `native_transaction_id`, so audited writes fail
until the column has been migrated from `bigint`. Use `reorder_migration_ops`
(see above) so the generated migration includes the `USING` clauses and the
constraint swap. Starting with 1.3.0, the first audited write also raises
`ImproperlyConfigured` with upgrade guidance when
`pga_transaction.native_transaction_id` is not `xid8`. The first-write check is
skipped while Alembic is running; the `init_app()` version check is not gated by
Alembic and is skipped only when the database cannot be reached (a warning is
logged). `init_app()` opens a database connection even when `default_schema=` is
given, so startup can wait for libpq's connect timeout if the database host is
unreachable.

Starting with 1.3.0, `jsonb_subtract_verbose` is evaluated by truthiness and
only affects the `jsonb_subtract()` and `jsonb_diff()` query helpers; stored
update `changed_data` is always shallow. Passing `False` leaves the default
mode. If you previously passed `False` and relied on verbose mode, pass `True`
and regenerate and apply migrations so the deployed `jsonb_subtract()` and
`jsonb_diff()` functions keep the FULL OUTER JOIN.

Starting with 1.3.0, `__audit_args__` is validated when triggers are registered
and before modification checks, autogenerate, and audited ORM writes. Replace
ORM attribute names with database column names and fix typos in `exclude`,
because unsupported keys, invalid `exclude` values, and unknown columns now
raise `ImproperlyConfigured` instead of silently auditing those columns. For
joined-table inheritance, configure an inherited-table column on the class that
owns that table. Regenerate and apply migrations after correcting `exclude` so
the database triggers are updated.

Starting with 1.3.0, composite primary-key `row_key` values are sorted by
database column name instead of physical or model column order. Regenerate and
apply migrations to update `get_pk_values()`. Activity rows written before the
migration keep their old `row_key` order and will not match
`fetch_activity(instance)` lookups for composite keys.

Before applying the migration, record the highest `pga_activity.id` that exists.
Do this during a write freeze or maintenance window, because rows written after
the recorded ID but before the migration commits still use the old order and are
excluded from the update below. Historical keys can be reordered from the
primary-key catalog because their old order is `pg_attribute.attnum` order; this
works even when a key column is excluded from `old_data`/`changed_data`. Update
only rows up to that recorded ID so rows written in column-name order after the
migration are left alone. The statement is **not idempotent**: each run reorders
the keys again, so run it exactly once per table inside a transaction
(`BEGIN ... COMMIT`). If it fails, make sure the transaction rolled back before
running it again.

```sql
BEGIN;

WITH pk AS (
    SELECT array_agg(a.attname ORDER BY a.attnum) AS old_order,
           array_agg(a.attname ORDER BY a.attname) AS new_order
    FROM pg_catalog.pg_index AS i
    JOIN pg_catalog.pg_attribute AS a
      ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
    WHERE i.indrelid = 'public.composite_key_article'::regclass
      AND i.indisprimary
),
reordered AS (
    SELECT activity.id,
           (
               SELECT jsonb_agg(
                   activity.row_key -> (array_position(pk.old_order, name) - 1)
                   ORDER BY name
               )
               FROM unnest(pk.new_order) AS name
           ) AS row_key
    FROM pk, public.pga_activity AS activity
    WHERE activity.id <= 12345  -- highest pga_activity.id before migrating
      AND activity.schema_name = 'public'
      AND activity.table_name = 'composite_key_article'
      AND jsonb_array_length(activity.row_key) = cardinality(pk.new_order)
)
UPDATE public.pga_activity AS activity
SET row_key = reordered.row_key
FROM reordered
WHERE activity.id = reordered.id
  AND activity.row_key IS DISTINCT FROM reordered.row_key;

COMMIT;
```

Replace `public.pga_activity`, the schema/table names, and `12345` for each
affected table; prefix `pga_activity` with the audit schema if configured.
Single-column keys are unchanged by this reordering. Alternatively, query
historical rows without the key lookup.

Starting with 1.3.0, `create_activity()` uses
`SET search_path = pg_catalog, pg_temp`, `get_pk_values()` schema-qualifies
`pg_catalog.pg_index` and `pg_catalog.pg_attribute`, and generated migrations
revoke `EXECUTE` on `create_activity()` from `PUBLIC` so only the function owner
can attach it as a trigger (existing triggers on audited tables keep working for
normal DML roles). Upgrading the Python package alone does not update
already-deployed database functions or privileges: regenerate and apply
migrations after upgrading. To remediate immediately without waiting for a
migration, run as the function owner:

```sql
ALTER FUNCTION <audit_schema>.create_activity() SET search_path = pg_catalog, pg_temp;
REVOKE EXECUTE ON FUNCTION <audit_schema>.create_activity() FROM PUBLIC;
```

The `ALTER FUNCTION` statement updates only `create_activity()`'s search path;
the `REVOKE` limits trigger attachment, while migrations are still needed to
update `get_pk_values()` and other 1.3.0 function changes. Downgrading the
migration keeps `EXECUTE` revoked from `PUBLIC`.

Starting with 1.3.0, placeholder `pga_transaction` rows for Core/database-client
writes and database-level cascades are created by an updated `create_activity()`
trigger. Regenerate and apply migrations to deploy the new function; until then
those writes keep a `NULL` `transaction_id`. Session transaction writes update
placeholder rows and use `WHERE NOT EXISTS` to avoid duplicate current-transaction
rows, so the application database role needs `UPDATE`, `INSERT` and `SELECT` on
`pga_transaction` and the columns used by the transaction lookup.

Starting with 1.3.0, the unique constraint on
`pga_transaction.native_transaction_id` is replaced by a non-unique index, and
transaction lookup matches the current transaction start time (`NOW() AT TIME
ZONE 'UTC'`) rather than a one-day session-timezone-dependent window. Regenerate
and apply migrations to swap the constraint for the index; reused transaction
IDs after a `pg_dump`/`pg_restore` into a fresh cluster now get new transaction
rows alongside historical rows instead of colliding or losing attribution.
`pg_upgrade` keeps the transaction counter and is not affected.

Deploy 1.3.0 to every application instance before applying the migration that
drops `pga_transaction_unique_native_tx_id`: 1.2.x code uses
`ON CONFLICT ON CONSTRAINT` and fails once that constraint is gone. Downgrade
the migration before rolling back to 1.2.x. The downgrade recreates the unique
constraint and fails if duplicate `native_transaction_id` rows exist (1.3.0
allows them); find them before downgrading with:

```sql
SELECT native_transaction_id, array_agg(id)
FROM pga_transaction
GROUP BY native_transaction_id
HAVING count(*) > 1;
```

If you configured `schema_name`, prefix the table with your audit schema, for
example `FROM audit.pga_transaction`.

## Extensions

### Document Staging

The `document_staging` extension provides document lifecycle management and version revision tracking for models. It works with both Flask-SQLAlchemy's `db.Model` and SQLAlchemy 2.0 `DeclarativeBase` models. Staging timestamp columns are naive and receive naive UTC values; deleting a revision re-stamps the parent document's `cancelled_*` fields.

```python
from flask_postgresql_audit.extensions.document_staging import (
    DocumentStaging,
    Docstatus,
    attach_listener,
)


class Article(BaseModel, DocumentStaging):
    __tablename__ = "article"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]


# Attach session listener for automatic actor and timestamp tracking
attach_listener()
```

#### Lifecycle & Transitions

- **`Docstatus` states**: `DRAFT` (`"draft"`), `SUBMITTED` (`"submitted"`), `CANCELLED` (`"cancelled"`), `REVISED` (`"revised"`). The `docstatus_enum` PostgreSQL type stores member names (`DRAFT`, `SUBMITTED`, ...), so audit `changed_data` shows `'docstatus': 'DRAFT'`.
- **`doc.bump()`**: Advances document status (`DRAFT` -> `SUBMITTED` -> `CANCELLED`).
- **`doc.revise(new_doc)`**: Creates a new revision `new_doc` from a `CANCELLED` document and sets state to `REVISED`.
- **`doc.delete(session)`**: Deletes a `DRAFT` document. If it was a revision, reverts parent document status back to `CANCELLED`.
- **Automatic Fields**: `created_by`, `created_on`, `submitted_by`, `submitted_on`, `cancelled_by`, `cancelled_on` are automatically set during session flush events.

### Custom PostgreSQL Aggregates (`alembic_utils`)

`PGAggregate` extends `alembic_utils` to manage custom PostgreSQL aggregate functions in Alembic migrations.

```python
from flask_postgresql_audit.extensions.alembic_utils import PGAggregate

# Example: Define custom aggregate function entity
sum_agg = PGAggregate(
    schema="public",
    signature="custom_sum(numeric)",
    definition="(SFUNC = numeric_add, STYPE = numeric, INITCOND = '0')",
)
```

Automatically detects and tracks custom `CREATE AGGREGATE` definitions during `alembic revision --autogenerate`.

## Running the tests

    git clone https://github.com/higamigu/flask-postgresql-audit.git
    cd flask-postgresql-audit
    pip install tox
    python scripts/run_tox_matrix.py

The script provisions PostgreSQL 14 through 18 containers, distributes the tox
environments across 4 parallel workers by default, and prints a pass/skip/fail
summary. Each worker gets its own database and Alembic migration directory, so
parallel runs cannot reset each other's schemas. Worker count is capped at the
number of PostgreSQL containers in the matrix (currently 5). Use `--workers N`
to change concurrency, `--verbose` to stream test output, `--fail-fast` to stop
at the first failure (sequential), `--no-postgres` to use an existing database
(sequential), or `--keep-postgres` to leave the containers running for
debugging. Install missing interpreters with `mise install python@3.13` or
`uv python install 3.13` to include them.

To run a single environment, provide a matching PostgreSQL server yourself:

    tox -e py315-pg18-schemaDefault-psycopg

The default driver is psycopg 3. For psycopg2, select the matching environment:

    tox -e py315-pg18-schemaDefault-psycopg2

## Pre-commit hooks

The repository uses [pre-commit](https://pre-commit.com/) to run Ruff and the
[ty](https://github.com/astral-sh/ty) type checker before each commit:

    pip install pre-commit
    pre-commit install
    pre-commit run --all-files
