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
uv add git+https://github.com/higamigu/flask-postgresql-audit --tag v1.3.0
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

With psycopg before 3.3.5, the statements after a `DISCARD ALL` in `AUTOCOMMIT` mode can fail
with `prepared statement ... does not exist`. This also happens without this package. If you
use `DISCARD ALL` there, install psycopg 3.3.5 or newer, or turn prepared statements off with
`prepare_threshold=None`.

The extension requires Python 3.11 or newer and is tested on Python 3.11 through
3.15.

## Usage

The examples use [Flask-Migrate](https://flask-migrate.readthedocs.io/) for the
`flask db` commands. It is not installed with this package:

```
pip install flask-migrate
```

### 1. Define audited models

Save this as `app.py`:

``` python
from flask import Flask
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy

from flask_postgresql_audit import Audit, PostgreSQLAudit

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = (
    "postgresql+psycopg://user:password@localhost/database"
)

db = SQLAlchemy()
migrate = Migrate()
audit = PostgreSQLAudit()


class Article(db.Model, Audit):
    __tablename__ = "article"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String)


db.init_app(app)
migrate.init_app(app, db)
audit.init_app(app, db)
```

### 2. Configure Alembic

Before generating migrations, wire `reorder_migration_ops` and
`chain_revision_directives` into Alembic's `env.py` so schema creation, tables,
audit functions and triggers are emitted in dependency order.

With Flask-Migrate, run `flask db init` if you have no `migrations` directory
yet. Then, in `run_migrations_online()` in `migrations/env.py`, replace the
existing `conf_args` lines with:

``` python
from flask_postgresql_audit.alembic import (
    chain_revision_directives,
    reorder_migration_ops,
)

# Inside run_migrations_online(), after process_revision_directives is defined:
conf_args = dict(current_app.extensions["migrate"].configure_args)
conf_args["process_revision_directives"] = chain_revision_directives(
    reorder_migration_ops,
    conf_args.get("process_revision_directives") or process_revision_directives,
)
# conf_args["include_schemas"] = True  # needed when using a custom schema_name
```

Leave the template's `context.configure(..., **conf_args)` call unchanged.

If you use Alembic without Flask-Migrate, pass the arguments directly:

``` python
context.configure(
    connection=connection,
    target_metadata=target_metadata,
    # include_schemas=True,  # needed when using a custom schema_name
    process_revision_directives=chain_revision_directives(reorder_migration_ops),
)
```

### 3. Generate and apply the migration

```
flask db migrate -m "pg audit initial migration"
flask db upgrade
```

Upgrading the Python package does not update the functions, triggers and privileges in
your database. To find out whether a database needs a new migration, for example in CI
or after a deployment, run:

```
flask db check
```

It fails and lists the differences if anything is missing or outdated. It does not
notice triggers that exist but were disabled.

### 4. Write and inspect audited data

Run the following inside a request or an application context, for example in
`flask shell`:

``` python
from app import Article, audit, db

article = Article(name="Some article")
db.session.add(article)
db.session.commit()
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

# Query by model class and primary key (works even after the row is deleted)
stmt = audit.fetch_activity(Article, pk=42)
stmt = audit.fetch_activity(Article, pk={"id": 42})

# Combine optional filters (all return a standard SQLAlchemy Select)
from datetime import datetime, timezone

stmt = audit.fetch_activity(
    Article,
    verbs=["update", "delete"],
    actor_id="user-123",
    transaction_id=1001,
    since=datetime(2026, 1, 1, tzinfo=timezone.utc),
    until=datetime(2026, 12, 31, tzinfo=timezone.utc),
    changed_columns=["name", "status"],
).limit(50)
```

The returned statement is a SQLAlchemy `select` object that joins `Activity` and `Transaction` tables, ordered by activity ID descending. It selects `id`, `verb`, `table_name`, the activity and transaction timestamps, transaction address and actor, `old_data`, and `changed_data`, with `schema_name`, `row_key`, `transaction_id`, and `transaction_extra_data` appended as additional columns at the end.

-   **Primary-key lookups (`pk=...`)**: pass `pk` with a model class to fetch history for a specific row (including deleted records) without first loading an ORM instance. Composite primary keys accept either a tuple/list in SQLAlchemy `mapper.primary_key` order or a `{column: value}` mapping.
-   **Filters**:
    -   `verbs`: a single verb or iterable of verbs (`"insert"`, `"update"`, `"delete"`, `"truncate"`).
    -   `actor_id`: exact match on `pga_transaction.actor_id`.
    -   `transaction_id`: a single transaction ID or iterable of IDs.
    -   `since` / `until`: inclusive `datetime` bounds on `pga_activity.issued_at` (timezone-aware datetimes are converted to UTC automatically).
    -   `changed_columns`: a column name or iterable of column names; matches rows whose `changed_data` contains any of those keys (`JSONB ?|`).
-   **Inheritance**:
    -   For **single-table inheritance (STI)**, querying an STI subclass (class or instance) automatically filters by that subclass's polymorphic discriminator (including its descendants, across `insert`, `update`, `delete`, and table-wide `truncate` on class queries), while querying the base STI class returns all activities for the shared table. The discriminator filter is skipped if the discriminator column is excluded via `__audit_args__["exclude"]` or if `polymorphic_on` is a SQL expression rather than a column; for hybrid joined-table + single-table hierarchies, only the table owning the discriminator column is filtered.
    -   For **joined-table inheritance**, querying a subclass model or instance includes activity for its own table and every inherited table in its mapper chain.
    -   For **concrete-table inheritance**, it includes only the class's own table.

Row keys are computed from primary key values, so newly flushed, detached, expired, and deleted instances can be queried without reloading. Composite primary-key values are ordered by database column name in both stored `row_key` values and `fetch_activity(instance)` lookups, independent of physical or model column order. The model must declare the same primary key as its database table. Passing a string, bytes, a non-`Audit` model or instance, or a sequence containing non-`Audit` values raises `TypeError`. You can further customize or execute this statement.

## Different Schema
You can isolate `pg_audit` objects entirely to a different schema by doing

``` python
from flask_postgresql_audit import PostgreSQLAudit

audit = PostgreSQLAudit(schema_name="audit")

...
```
Pass the plain schema name, without quotes: the package quotes names that need it,
such as `schema_name="Audit-Log"`. Names containing double quotes or backslashes
raise `ValueError`.

When `schema_name` is omitted, audit functions use `MetaData.schema` if the
`SQLAlchemy` instance's `MetaData` defines one; otherwise the default schema is
resolved lazily on first use from `current_schema()` on the audited database's
default engine (not a `search_path` changed inside a session), falling back to
`public` and retrying on the next use if the database was unreachable. `init_app()`
does not open a database connection, and the PostgreSQL 14+ server version check
also runs lazily on first use. Models without an explicit `__table_args__["schema"]`
use the same resolved default schema for triggers and `fetch_activity()`.

On a new installation where `current_schema()` is not `public`, either leave both
options unset, which puts the audit tables and functions in `current_schema()`, or use
a dedicated schema that is not on the `search_path`, such as `schema_name="audit"`:

-   Do not set `schema_name="public"` while `public` is also on the `search_path`. With
    `include_schemas=True`, autogenerate then proposes dropping your own tables in
    `public`, as described below, and `include_name` does not help. Before 1.3.1 it also
    proposes dropping the audit tables, and applying that migration **deletes all audit
    history**: check migrations generated by earlier versions for
    `op.drop_table('pga_activity')` and `op.drop_table('pga_transaction')` before
    applying them. If all your audited tables are in `public` too, you can leave this
    setup: remove `schema="public"` from all models and `db.Table` definitions that set
    it, replace `schema_name="public"` with `default_schema="public"`, and add the
    `include_name` function below. The next migration then only drops and recreates
    the indexes that are named after the schema: one on `pga_activity`, and any
    `ix_public_...` indexes on your own tables. Reads and writes of those tables, and
    therefore audited writes, wait while it runs. Do not switch if audited tables without
    an explicit schema are elsewhere, because their triggers and history would no longer
    match.
-   `default_schema="public"` moves the functions, triggers and lookups, but not the
    audit tables, so it raises `ImproperlyConfigured` if `default_schema` differs from
    `current_schema()` and `pga_activity` does not yet exist in `default_schema`. It is
    meant for installations whose tables already exist in `public`.

Old `public.*` audit functions are not removed automatically when the default schema
changes.

With a custom `schema_name`, Alembic must also be told to track schemas other than the
default one. Set `include_schemas=True` in `env.py`, next to the
`reorder_migration_ops` setup shown in [Configure Alembic](#2-configure-alembic).

**Check generated migrations for unexpected `op.drop_table()` calls** if your tables are
on the `search_path` but not in `current_schema()`, for example in `public` with
`search_path = app, public`. With `include_schemas=True`, Alembic then sees each of
them twice, once with and once without a schema, and proposes dropping the one that no
model matches. That is the real table. The audit tables are protected since 1.3.1, but
your own tables are not, and giving the models an explicit schema does not help. Leave
such models without a schema, and limit the schemas Alembic compares by adding this
after the `conf_args` lines in `env.py`. Replace `"audit"` with your `schema_name`, or
leave it out if you set none, and add the other schemas that your models name
explicitly. Never list a schema that is on the `search_path`, such as `public`: that
brings the drops back.

```python
def include_name(name, type_, parent_names):
    if type_ == "schema":
        return name in {None, "audit"}  # None: tables found through search_path
    return True


conf_args["include_name"] = include_name
```

Without Flask-Migrate, pass `include_name=include_name` to `context.configure()`
instead. If the tables were created in `public` before `current_schema()` changed, also
pass `default_schema="public"` to `PostgreSQLAudit`. Otherwise the next migration tries
to create the triggers in the new schema and fails.

### Multiple Databases and Explicit Alembic Binding

One `PostgreSQLAudit` instance can be initialized on multiple `SQLAlchemy` objects
with `init_app(app, db)`; audit models, entities, triggers, and session attribution
are scoped per database. Inside an application context, `audit.Activity`,
`audit.Transaction`, and `audit.context` resolve to the active app's database; outside
an application context, use `audit.activity_model(db)` and `audit.transaction_model(db)`.

During Alembic autogenerate, unrelated databases whose metadata contains no audit
tables receive no audit operations (and existing audit functions and triggers are not
dropped). When using copied, merged, or custom `target_metadata`, bind the audit
instance explicitly with either `context.configure(..., pga_audit=audit)` (pass
`pga_audit=None` to opt out) or `register_audit_metadata()`. When one `PostgreSQLAudit`
covers multiple databases with the same table names, pass `db=db` to select the exact
database:

```python
from flask_postgresql_audit.alembic import register_audit_metadata

register_audit_metadata(target_metadata, audit)
# Or when one audit is initialized on several SQLAlchemy objects:
register_audit_metadata(target_metadata, audit, db=db)
```

## Custom Actor ID getter
By default, the actor is `flask_login.current_user.id` when Flask-Login is
installed, and `NULL` otherwise. Pass `actor_id_getter` to change it.

The getter is called once for every flush of a `Session`, and before every other statement
of a `Session` that may write, whether or not the table is audited. This includes writes
made outside a request, such as in CLI commands and background jobs. An exception raised by
the getter makes the write fail, so return `None` when there is no user. An empty string
means the same. The getter may read from the database with the same `Session`; pending
objects are not flushed for these queries.

This example uses `flask_jwt_extended`, whose `current_user` requires a
`user_lookup_loader`:

``` python
from flask import has_request_context
from flask_jwt_extended import current_user, verify_jwt_in_request


def actor_id_getter():
    if not has_request_context():
        return None
    try:
        verify_jwt_in_request(optional=True)
        return current_user.email
    except Exception:
        return None


audit = PostgreSQLAudit(actor_id_getter=actor_id_getter)
```

To link transactions to a user model, pass the model's class name as `actor_cls`.
`actor_id` then matches that model's primary key type, adds a foreign key
(`pga_transaction_actor_id_fkey`) by default, and gives `Transaction` an `actor`
relationship:

``` python
audit = PostgreSQLAudit(actor_cls="User")
```

### Deleting actors with `actor_cls` (`actor_fk` and `actor_ondelete`)

With the default `actor_fk=True` and `actor_ondelete=None`, PostgreSQL blocks deleting a
user who has recorded audit transactions (`IntegrityError`), preserving referential
integrity for soft-delete applications. If your application hard-deletes users (for
example, for GDPR erasure), configure the foreign-key policy explicitly:

``` python
# Option 1: omit the FK constraint; keeps the actor's PK value in pga_transaction
# after deletion, and wires Transaction.actor as a viewonly relationship (None once deleted).
audit = PostgreSQLAudit(actor_cls="User", actor_fk=False)

# Option 2: keep the FK with ON DELETE SET NULL (clears actor_id when the user is deleted).
audit = PostgreSQLAudit(actor_cls="User", actor_fk=True, actor_ondelete="SET NULL")
```

Allowed values for `actor_ondelete` are `"RESTRICT"`, `"NO ACTION"`, `"SET NULL"`, and
`"CASCADE"` (case-insensitive; `"CASCADE"` is discouraged because deleting an actor would
delete their `pga_transaction` rows). Passing `actor_ondelete` with `actor_fk=False`
raises `ValueError`. Changing `actor_fk` or `actor_ondelete` changes the constraint on
`pga_transaction`, so generate and apply a migration with `flask db migrate` and
`flask db upgrade`. Because the migration locks the actor table before `pga_transaction`
to avoid deadlocks with audited actor writes, the migration role needs privileges to lock
the actor table (such as table ownership; `SELECT, REFERENCES` alone is not sufficient).
On busy databases, set `lock_timeout` and retry the migration if concurrent transactions
contend on locks.

> **Self-deletion note:** If the `User` model itself is audited and a user deletes their
> own account while logged in as that user, PostgreSQL rejects the commit with a
> `pga_transaction_actor_id_fkey` violation even with `actor_ondelete="SET NULL"` or
> `"CASCADE"` (the `AFTER DELETE` trigger inserts a new `pga_transaction` row referencing
> the deleted user ID). Use `actor_fk=False`, or wrap self-deletion in
> `with audit.transaction_context(actor_id=None):`.

## Custom Client Address getter

`client_addr` defaults to Flask's `request.remote_addr`, or `NULL` outside a
request. Pass `client_address_getter` to change it:

``` python
audit = PostgreSQLAudit(client_address_getter=lambda: "192.0.2.1")
```

## Per-Block Transaction Context and Metadata

Use `audit.transaction_context()` to override `actor_id` / `client_addr` and attach
structured JSONB metadata (`pga_transaction.extra_data`) for a block of code — useful for
CLI commands, background jobs, migrations, and request tracing:

``` python
with audit.transaction_context(
    actor_id="system:nightly-sync",
    client_addr="10.0.0.5",
    reason="re-sync from ERP",
    batch_id=42,
):
    db.session.add(Article(name="Synced"))
    db.session.commit()
```

-   Backed by a per-instance `contextvars.ContextVar`, so concurrent threads and `asyncio`
    tasks do not bleed context into one another.
-   Nested blocks inherit unspecified `actor_id` / `client_addr` values and merge
    `extra_data` keys on top of enclosing blocks, restoring the outer context even when an
    exception is raised.
-   Explicitly passing `actor_id=None` clears the actor for subsequent flushes in the
    block (unlike a getter returning `None` after a logout, which keeps the transaction's
    previous actor).
-   Pass `metadata_getter=callable` to `PostgreSQLAudit(...)` to attach default metadata
    (such as a request ID or tenant ID) on every write. Keys passed to
    `audit.transaction_context(**extra_data)` merge on top of `metadata_getter`.
-   `extra_data` is stored in a nullable JSONB column on `pga_transaction` (deferred on
    `audit.Transaction`, loaded on demand) and exposed by `audit.fetch_activity()` as
    `transaction_extra_data`. Changes to `extra_data` mid-transaction start a new
    `pga_transaction` row, just like actor changes.

## How Transactions Are Attributed

A `Session` sends the actor and the client address to PostgreSQL before its first statement
in a transaction that may write, and again when they change. The audit trigger adds a
`pga_transaction` row with them when it records the first activity. Which row an activity
points to depends on how the write was made:

| Write | `actor_id` and `client_addr` | `source` |
| ----- | ---------------------------- | -------- |
| Everything that a `Session` executes: flushes, `session.execute()`, the `bulk_*` methods, `session.connection().execute()`, and database functions that these call | From the getters | `session` |
| Changes that these writes cause through cascades and triggers | From the getters | `session` |
| Core connections that no `Session` uses, and other database clients | `NULL`, unless they [name an actor](#other-database-clients) | `trigger` |
| Any write on a connection in `AUTOCOMMIT` mode, unless you send `BEGIN` yourself | `NULL` | `trigger` |

`source` tells an anonymous `Session` write from one that did not come from a `Session`. It
is `NULL` for rows that were written before 1.4.0. The column is loaded only when you access
it or select it explicitly.

-   Activities always have a non-null `transaction_id`. A transaction that records no
    activity adds no row.
-   If the actor or the client address changes within a transaction, for example after a
    login, or in a job that acts for several users, the next activity gets a new
    `pga_transaction` row. Several rows can therefore have the same
    `native_transaction_id`. Join on `transaction_id` to find the actor of an activity.
-   ORM changes get the actor of the time when they are flushed. Call `session.flush()`
    before you switch to another actor.
-   A write without an actor, for example after a logout, keeps the previous actor of the
    transaction.
-   If a `Session` joins a transaction in which its connection has already changed audited
    tables, the row of these activities receives the Session's actor when the `Session`
    changes an audited table as well.
-   If you pass a connection to a `Session` and use its transaction after the `Session` has
    ended, later writes in that transaction keep the actor that the `Session` has sent, if
    any.
-   Statements that you execute with a cursor of the driver, such as `COPY` with psycopg, do
    not pass through SQLAlchemy. Call `audit.insert_transaction(session)` before them to
    send the actor. It raises an error in a read-only transaction and on a hot standby,
    because it writes a row. Everything else that only reads works there.
-   A `SELECT` sends the actor if it calls a function that is not known to only read, because
    the function may write. A write in a view or operator goes unnoticed, and has an actor
    only if the transaction has sent one before. The same applies to your own function if you
    call it without a schema and it has the name of a common function that only reads, such
    as `rank()`, or if there is a comment between its name and the parenthesis.
-   End transactions with `session.commit()` and `session.rollback()`, not as text. If you
    do execute `COMMIT`, `ROLLBACK`, `ROLLBACK TO SAVEPOINT` or `RESET`, do not put it in
    one string with a write, because it discards the actor before the write. Do not execute
    it with a cursor of the driver either: SQLAlchemy does not see it there, so later writes
    may have no actor. psycopg2 does not notice a textual `COMMIT` or `ROLLBACK` at all:
    until the session's next `commit()` or `rollback()`, every statement is committed at
    once, and its activity has no actor.
-   In `AUTOCOMMIT` mode every statement is its own transaction, so the settings would be
    gone before the write. The listeners skip it and log a warning once per engine.
-   This works for every PostgreSQL connection of a session, also with several binds or
    shards. Other databases are left alone.
-   If a process has several `SQLAlchemy` objects, each with its own `PostgreSQLAudit`, the
    actor of a `db.session` comes from the `PostgreSQLAudit` of its `db`. The first
    `PostgreSQLAudit` whose tables exist in the database is used if those of this one do not,
    and for a `Session` that you create yourself, which does not belong to a `db`.
-   If several sessions share a connection, a write with `session.connection().execute()`
    gets the actor of the session that has last begun a transaction, flushed, written with
    `session.execute()`, or been passed to `audit.insert_transaction()` there.
-   If `pga_transaction` is missing on the PostgreSQL bind, Session writes log one
    warning and do not send the actor.
-   Audit statements ignore a `schema_translate_map`. Tenant
    schemas are otherwise not supported: triggers are generated only for each model's
    own schema, so tables in the translated schemas are not audited unless you create
    their triggers yourself, and `audit.fetch_activity()` looks only at the model's own
    schema. Your own queries on `audit.Activity` and `audit.Transaction` are translated
    like any other, so set `schema_name` or run them without the map.

All this requires the 1.4.0 version of `create_activity()`; see
[From 1.3.x to 1.4.0](#from-13x-to-140).

### Other database clients

Any client can name an actor for the rest of its transaction, for example a job that
connects with `psql`:

``` sql
BEGIN;
SELECT set_config('flask_pga.actor_id', 'nightly-job', true);
UPDATE article SET name = 'New name' WHERE id = 1;
COMMIT;
```

`flask_pga.client_addr` and `flask_pga.extra_data` (a JSON object string, since 1.5.0)
work in the same way. The value must be valid for the type of the column, and an empty
string means no value. This is not a security boundary: everyone who can execute SQL can
name any actor.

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

The trigger converts the whole row before it removes the excluded columns, so excluding a
column does not avoid the [size limit](#how-values-are-recorded) of a value.

`__audit_args__` is validated when audit triggers are registered and after
mapper configuration, as well as before autogenerate and audited object
modification checks. Validation fails closed: unsupported keys, string or
non-iterable `exclude` values, non-string entries, and unknown database column
names raise `ImproperlyConfigured` instead of silently auditing excluded
columns.

With inheritance, a table's triggers use the `__audit_args__` of the class that owns
the table:

-   Joined-table inheritance: exclude a parent-table column on the parent class.
-   Single-table inheritance: exclude columns on the topmost class of the table. That
    class must use `Audit` itself. If only a subclass does, `ImproperlyConfigured` is
    raised since 1.4.0. Before, nothing was recorded for it.
-   Concrete-table inheritance: every class owns its table. It inherits the parent's
    `__audit_args__` unless it sets its own. An `AbstractConcreteBase` has no table, so
    only its subclasses are audited.

A subclass that excludes a column which the owning class still audits raises
`ImproperlyConfigured` since 1.3.1. Before, the `exclude` had no effect and the column
was recorded. Move it to the class named in the error, then generate and apply a
migration to update the triggers. Values recorded earlier stay in `pga_activity`.

### `changed_data` format

For `update` activities, `changed_data` contains the full new value of every
changed top-level column. Nested JSONB objects are not recursively diffed, so a
changed JSONB column is stored whole and keys removed from it are simply absent.
Use [`jsonb_diff()`](#comparing-jsonb-values) if you need a recursive nested
diff at query time. Rows are correlated between the old and new transition
tables by primary-key value; unmatched old and new keys from a primary-key
change are recorded as `delete`/`insert` activities. Tables without a primary
key record each updated row as a `delete` and an `insert`, even when nothing
changed or only excluded columns changed.

### How values are recorded

Values are recorded as PostgreSQL converts them to `jsonb`. Since 1.4.0:

-   The settings `TimeZone`, `DateStyle`, `IntervalStyle`, `bytea_output` and
    `extra_float_digits` of the session have no effect. A `timestamptz` value is always
    recorded in UTC.
-   A `json` column can contain values that `jsonb` rejects: the escape `\u0000`, unpaired
    surrogates such as `\ud800`, and very large numbers such as `1e999999`. The value of
    such a column is recorded as a string with its JSON text. Before, the write failed.
-   Virtual generated columns, which PostgreSQL 18 added, are left out, because triggers do
    not see their values. Before, they were recorded as `null`. Calculate them from the
    recorded columns instead. `STORED` generated columns are recorded.

A write to an audited table fails with `string too long to represent as jsonb string` if a
value is too large for `jsonb`, which limits a string to 268,435,455 bytes. `bytea` values
are recorded as hexadecimal text, so their limit is about 134 MB. This also applies to
excluded columns. Store larger values in a table that is not audited or outside the
database, or [disable auditing](#disabling-auditing) for the write.

### Cost of auditing bulk writes

Every changed row adds a row to `pga_activity`, so auditing makes bulk writes several
times slower. This is how long statements with 100,000 rows took on a table with 10
columns, with PostgreSQL 18 on a developer machine:

| | `INSERT` | `UPDATE` | `DELETE` |
|---|---|---|---|
| Not audited | 0.2 s | 0.3 s | 0.05 s |
| Audited with 1.4.0 | 2.5 s | 4.4 s | 2.3 s |
| Audited with 1.3.3 | 6.9 s | 18.8 s | 6.7 s |

Rows of tables with a `json` column, or with a type that is not built into PostgreSQL such
as an enum, a domain or `citext`, take about 1.4 times as long. To load data that does not
need to be audited, see [Disabling auditing](#disabling-auditing).

### Comparing JSONB values

`audit.func` calls the installed database functions in the configured audit
schema. For example, this computes a recursive diff for each update:

``` python
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB

Activity = audit.Activity
new_data = Activity.old_data.concat(Activity.changed_data)

stmt = select(
    Activity.id,
    audit.func.jsonb_diff(new_data, Activity.old_data, type_=JSONB),
).where(Activity.verb == "update")
```

By default, `jsonb_subtract()` and `jsonb_diff()` use a LEFT OUTER JOIN and return
only keys present in the new value, so **removed keys are not reported**. Pass
`jsonb_subtract_verbose=True` to use a FULL OUTER JOIN, which returns removed keys
with `null` values:

``` python
audit = PostgreSQLAudit(jsonb_subtract_verbose=True)
```

This option affects only these query helpers; stored update `changed_data` always
uses the shallow format described in
[`changed_data` format](#changed_data-format). Because the option changes database
function definitions, run `flask db migrate` and `flask db upgrade` after
changing it.

Unknown `PostgreSQLAudit` keyword arguments raise `TypeError`.

### Disabling auditing

Use `with audit.disable(session):` to disable auditing for one session. Other
sessions remain audited, unless they share a connection with it, as in
`Session(connection)`: PostgreSQL only knows the connection. `is_enabled_for()` still
returns `True` for such a session. This covers every PostgreSQL connection the session uses,
also with several binds. Statements that you execute directly on a connection are
covered only while the session has a transaction open on it, so not between a commit or
rollback and the session's next statement. If the transaction of a shared connection ends
inside the block, statements that you execute with a cursor of the driver are recorded until
SQLAlchemy executes the next write there. The same applies after a `COMMIT`, `ROLLBACK`,
`ROLLBACK TO SAVEPOINT` or `RESET` that you execute as text inside the block. In the cases
where such a statement [loses the actor](#how-transactions-are-attributed), all writes in
the block can be recorded, also if you executed it before the block and have not called
`commit()` or `rollback()` of the session since.

`audit.pg_audit_enabled` is a context-wide property and reports `False` while any
`disable()` block is active in the current context; use
`audit.is_enabled_for(session)` to check whether a specific session is currently
audited.

You can also set `audit.pg_audit_enabled = False` to disable auditing in the current
context, and back to `True` to enable it again. A transaction that is already open
follows from the session's next write. Statements that you execute with a cursor of the
driver do not count. Prefer `disable(session)`, which takes effect at once on the
connections that the session has open.

On a connection in `AUTOCOMMIT` mode, both switch auditing off with a setting that
belongs to the connection instead of the transaction. It is reset when the block, or the
session's transaction, ends, and at the latest when the connection returns to its pool.
If the reset fails there, a warning is logged and the connection is discarded, so the
next user of the pool never gets a connection that is not audited.

If auditing is switched off this way during a transaction that you began by sending
`BEGIN` yourself, `commit()` and `rollback()` of the session end that transaction, also
with psycopg2, which otherwise ignores it. If you sent `BEGIN` inside the block and send
`ROLLBACK` yourself after it, that also undoes the reset. The session's next write, commit
or rollback repeats it.

An external pooler that shares one server connection between clients after each
transaction, such as PgBouncer with `pool_mode = transaction`, breaks this: the setting
can reach another client. Do not disable auditing in `AUTOCOMMIT` mode there.

### Auditing `TRUNCATE`

Since 1.5.0, every audited table also receives an `AFTER TRUNCATE ... FOR EACH STATEMENT`
trigger (`audit_trigger_truncate`). Because PostgreSQL does not provide transition tables
for `TRUNCATE`, each truncated table records one `pga_activity` row with
`verb = 'truncate'`, `row_key = '[]'`, `old_data = '{}'`, and `changed_data = '{}'`.

Opt out per model via `__audit_args__`:

``` python
class StagingItem(db.Model, Audit):
    __tablename__ = "staging_item"
    __audit_args__ = {"truncate": False}

    id = db.Column(db.Integer, primary_key=True)
```

With inheritance, configure `"truncate"` on the class that owns the table (just like
`"exclude"`). Changing `"truncate"` adds or drops `audit_trigger_truncate`, so run
`flask db migrate` and `flask db upgrade`.

### `SERIALIZABLE` isolation and `transaction_fk`

Since 1.5.0, `create_activity()` and `insert_transaction()` cache the current
transaction's `pga_transaction` row reference in a transaction-local setting verified via
a direct `Tid Scan`, and `pga_activity.transaction_id` omits the database-level foreign
key constraint by default (`transaction_fk=False`). This eliminates `SIReadLock`
contention on `pga_transaction` so concurrent `SERIALIZABLE` transactions modifying
unrelated audited rows do not suffer spurious serialization failures.

-   The ORM relationships (`audit.Activity.transaction` and
    `audit.Transaction.activities`), `select(audit.Activity).join(audit.Activity.transaction)`,
    and `audit.fetch_activity()` continue to work as before.
-   Both ORM entity joins (`select(audit.Activity).join(audit.Transaction)`,
    `join_from(audit.Activity, audit.Transaction)`) and Core table joins
    (`audit.Activity.__table__.outerjoin(audit.Transaction.__table__, ...)`) without an
    explicit `ON` clause will fail when `transaction_fk=False`; pass an explicit `ON`
    condition (`audit.Activity.transaction_id == audit.Transaction.id`) or join via
    `audit.Activity.transaction`.
-   Retention jobs should delete from `pga_activity` before deleting from
    `pga_transaction`.
-   Pass `PostgreSQLAudit(transaction_fk=True)` if you prefer to keep the database-level
    `pga_activity_transaction_id_fkey` constraint (at the cost of PostgreSQL FK
    `SIReadLock` contention under concurrent `SERIALIZABLE` writes).

### Hardening

Because `create_activity()` is `SECURITY DEFINER`, you can separate migration ownership
from the application's runtime role so the application cannot tamper with recorded audit
rows or disable triggers:

1.  **Run migrations as an owner role** (e.g. `app_owner`) that owns the audited tables,
    `pga_activity`, `pga_transaction`, and the audit functions.
2.  **Do not grant table ownership to the application role** (e.g. `app_user`). Without
    ownership, `ALTER TABLE ... DISABLE TRIGGER` is rejected by PostgreSQL.
3.  **Grant minimal privileges to the application role**: DML on the audited tables,
    `USAGE` on the audit schema, and `SELECT` on `pga_activity` and `pga_transaction` (if
    the app calls `fetch_activity()`). Revoke write privileges on the audit tables:

    ``` sql
    GRANT USAGE ON SCHEMA audit TO app_user;
    GRANT SELECT ON audit.pga_activity, audit.pga_transaction TO app_user;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE
        ON audit.pga_activity, audit.pga_transaction
        FROM app_user, PUBLIC;
    ```

    If the application calls `audit.insert_transaction()`, also grant `INSERT, UPDATE` on
    `pga_transaction` and `USAGE` on its primary-key sequence (keeping `DELETE, TRUNCATE`
    revoked):

    ``` sql
    GRANT INSERT, UPDATE ON audit.pga_transaction TO app_user;
    GRANT USAGE ON SEQUENCE audit.pga_transaction_id_seq TO app_user;
    ```
4.  **Restrict who can disable auditing with `disable_roles`**: by default, any role can
    skip audit triggers by setting `flask_pga.enable_audit = false` (or using
    `audit.disable()`). Pass `disable_roles` to restrict that escape hatch to specific
    PostgreSQL roles:

    ``` python
    # Only the audit_admin role may bypass triggers with flask_pga.enable_audit = false.
    audit = PostgreSQLAudit(disable_roles=["audit_admin"])

    # Or disallow bypassing auditing for all roles:
    audit = PostgreSQLAudit(disable_roles=[])
    ```

    The trigger checks `current_user`, so members of a listed role must switch with
    `SET ROLE`, and code inside a `SECURITY DEFINER` function is checked as that
    function's owner. Changing `disable_roles` changes the generated trigger `WHEN`
    clauses, so run `flask db migrate` and `flask db upgrade` after changing it.

### Verifying Audit Setup (`audit.verify()` and `flask audit check`)

To detect missing migrations, disabled triggers, stale `exclude` / `truncate` /
`disable_roles` trigger definitions, or orphaned audit triggers on tables that no longer
inherit `Audit`, call `audit.verify()` in Python or run the `flask audit check` CLI
command:

``` python
report = audit.verify(db.session.connection())
if not report.ok:
    for issue in report.issues:
        print(issue.code, issue.target, issue.message)

# Or raise ImproperlyConfigured on any issue:
report.raise_for_issues()
```

```
flask audit check
flask audit check --no-orphans
flask audit check --json
```

`audit.verify()` accepts a SQLAlchemy `Connection`, `Engine`, `Session`, `scoped_session`
(such as `db.session`), or `None` (uses the active app's `db.engine`). Pass
`check_orphans=False` to skip orphan-trigger checks, or `db=other_db` when a single
`PostgreSQLAudit` manages multiple databases. `flask audit check` exits with status `0`
when healthy and `1` when any issue is found.

## Enable Alembic Logger
To see `pg_audit` messages while generating migrations, edit `alembic.ini`
(`migrations/alembic.ini` with Flask-Migrate). Append `pg_audit` to the existing
`keys` in `[loggers]`, keeping the names already there, and add a matching
section:

``` ini
[loggers]
keys = root,sqlalchemy,alembic,flask_migrate,pg_audit

[logger_pg_audit]
level = INFO
handlers =
qualname = pg_audit
```

Every name in `keys` needs its own `[logger_<name>]` section. Do not put a comment
on the `keys` line: it would be read as part of the last logger name.

## Troubleshooting

### Activity not being recorded?

1. **Check triggers are installed**: Run `flask db migrate` and `flask db upgrade` after installing the extension or adding an audited model
2. **Verify audit is initialized**: Ensure you called `audit.init_app(app, db)` before using models
3. **Flush or commit your changes**: Triggers fire when the SQL statement runs, so activity is visible inside the transaction after a flush. Other connections see it only after `db.session.commit()`, and a rollback discards it

### Actor tracking not working?

The default actor ID getter uses `flask_login.current_user.id`. If you're not
using Flask-Login, provide your own function. For example, if your application
stores the user's ID in `flask.g`:

``` python
from flask import g, has_request_context


def my_actor_id():
    if not has_request_context():
        return None
    return g.get("user_id")


audit = PostgreSQLAudit(actor_id_getter=my_actor_id)
```

### Using a custom schema?

See [Different Schema](#different-schema). The usual cause of missing or repeated
migration operations is `include_schemas=True` not being set in `env.py`.

### Fetching activity for custom models?

The `fetch_activity()` method works with:
- A model class: `audit.fetch_activity(MyModel)`
- A single instance: `audit.fetch_activity(my_instance)`
- Multiple instances: `audit.fetch_activity([instance1, instance2])`

### Migration dependency or trigger ordering issues?

Make sure `reorder_migration_ops` and `chain_revision_directives` are wired
into `env.py` as shown in [Configure Alembic](#2-configure-alembic).

`reorder_migration_ops` reorders `flask_postgresql_audit` entities and
`PGTrigger`s. It also creates your own `alembic_utils` entities after the audit
functions if PostgreSQL would reject them before, for example a view that calls
`jsonb_diff()`. All other `alembic_utils` entities keep their generated order.

Generated migrations include the required `USING` clauses when
`native_transaction_id` is migrated between `bigint` and `xid8`. Before 1.3.3, only
`reorder_migration_ops` added them. When the database still has the exclusion
constraint on `pga_transaction.native_transaction_id` used by releases before 1.2.0,
autogenerate drops it before creating the replacement non-unique index and
restores it again on downgrade (recreating the `btree_gist` extension if
needed), so the generated migration can be applied as-is.

## Upgrading to 1.2.0 or later?

After 1.3.0, migrations are designed to work with the code of the release right before
them, so when you upgrade from the previous release you can deploy and migrate in either
order. Any exception is marked **BREAKING CHANGE** in
[CHANGES.md](https://github.com/higamigu/flask-postgresql-audit/blob/main/CHANGES.md)
with the order to follow. This is not checked for upgrades that skip releases: stop
writes while you deploy and migrate, or upgrade one release at a time.

Upgrades from releases before 1.3.0 are different, also when you go directly to a later
release. They require PostgreSQL 14 or newer, and the order of deployment and migration
depends on the version you are upgrading **from**, so follow only the matching checklist.
Both use `reorder_migration_ops` (see [Configure Alembic](#2-configure-alembic)).

### From 1.4.x to 1.5.0

Upgrades from 1.4.x to 1.5.0 can be deployed and migrated in either order. The generated
migration adds the nullable `pga_transaction.extra_data` JSONB column, updates
`create_activity()`, adds `audit_trigger_truncate` triggers to audited tables (unless
`__audit_args__ = {"truncate": False}`), and locks `pga_transaction` before `pga_activity`
to drop `pga_activity_transaction_id_fkey` after trigger creation unless
`PostgreSQLAudit(transaction_fk=True)` is set. `audit.Transaction.extra_data` is deferred
and `audit.fetch_activity()` reads it safely even before the migration runs.

On busy databases, a migration that both installs triggers and drops the foreign key in
one transaction can still contend with concurrent transactions that hold locks in the
other order — for example, transactions that write to several audited tables (including a
`truncate=False` table followed by another audited table), or transactions that call
`fetch_activity()` or `insert_transaction()` before writing an audited table. Set
`lock_timeout` and retry the migration (application transactions may also need a retry),
or move the `pga_activity` foreign-key drop into a separate revision.

### From 1.3.x to 1.4.0

**Deploy the package before you migrate if a primary key contains a `timestamptz` or
`tstzrange` column.** The new triggers record such keys in UTC, whatever the `TimeZone` of
the session is. Older code looks them up in the `TimeZone` of its own session, so it does
not find new rows unless that is UTC. Without such keys, the order does not matter.

The recorded text of a few other key types also no longer depends on the session that
writes. This concerns ranges and multiranges of dates and timestamps, `interval`, `bytea`,
`real` and `double precision`, and arrays of all these types.

`fetch_activity()` finds the new keys, and keys that were recorded with the settings of the
session that calls it. Existing rows are not changed: rows that were written with other
settings are still not found. With 1.4.0, a session finds most of these keys only if it uses
the settings `TimeZone = 'UTC'`, `DateStyle = 'ISO'`, `IntervalStyle = 'postgres'` and
`bytea_output = 'hex'`. Upgrade to 1.4.1 or later if yours do not.

Two limits remain. For `real` and `double precision` keys, `extra_float_digits` must be
greater than 0, which is the default. Composite types and multidimensional arrays that
contain one of these types are found only with the settings above.

The migration adds two indexes to `pga_activity`. Building them blocks writes to **all**
audited tables until the migration commits. If the table is large, build them before you
apply the migration, which then skips them:

``` sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_pga_activity_row
ON pga_activity (schema_name, table_name, jsonb_hash_extended(row_key, 0), id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_pga_activity_transaction_id
ON pga_activity (transaction_id);
```

Run the statements one at a time and outside a transaction. If you configured
`schema_name`, prefix the table with your audit schema. If a statement fails, it leaves an
invalid index behind: drop that index before you try again.

The migration also adds the column `source` to `pga_transaction`, which needs a short
exclusive lock, and a trigger function that takes the actor from the session. Until it has
run:

-   1.4.0 adds a `pga_transaction` row before the first write of every `Session`
    transaction, even if it is not recorded, and needs `INSERT`, `UPDATE` and `SELECT` on
    the table. Afterwards, writes need no privileges on the audit tables.
-   A database function that a `SELECT` calls has an actor only if the transaction has
    written something else before.
-   Do not read `audit.Transaction.source`.

After the upgrade, check reports that count `pga_transaction` rows, or that join on
`native_transaction_id`: a transaction in which the actor changes now has several rows. The
`bulk_*` methods and `session.connection().execute()` now record an actor.

To roll back, downgrade the migration first, and then roll back the package. Keys that were
recorded in UTC stay that way. If you downgrade below 1.3.0 in one go, stop writes to
audited tables with composite primary keys first. Otherwise a write that is waiting for
the downgrade can still record its key in the new order.

### From 1.2.x to 1.3.0

Deploy the package first, then migrate. 1.2.x code uses
`ON CONFLICT ON CONSTRAINT` and fails once the migration drops
`pga_transaction_unique_native_tx_id`.

1.  Prepare the configuration (see [Changes in 1.3.0](#changes-in-130)):
    -   correct any invalid `__audit_args__`;
    -   remove unknown `PostgreSQLAudit` options, which now raise `TypeError`;
    -   set `jsonb_subtract_verbose=True` if you relied on passing `False`;
    -   if the connection's `current_schema()` is not `public`, pass
        `default_schema="public"`. 1.2.x assumed `public` for models without an
        explicit schema, so this keeps their triggers and lookups there, along with
        the audit functions if you do not set `schema_name`. Read the warning about
        `include_schemas=True` in [Different Schema](#different-schema) before
        generating a migration.
2.  Grant the application database role `UPDATE`, `INSERT` and `SELECT` on
    `pga_transaction`.
3.  Deploy 1.3.0 to **every** application instance.
4.  Generate and apply the migration soon after. If you audit tables with composite
    primary keys, use 1.3.1 or later for steps 3 and 4, and read
    [Composite primary keys](#composite-primary-keys) first.

If the database was restored from a dump into a new cluster, deploy 1.3.1 or later
instead of 1.3.0. PostgreSQL can then reuse transaction IDs that already exist in
`pga_transaction`, and 1.3.0 `Session` writes fail with a unique violation until the
migration has dropped the constraint. With 1.3.1 these writes succeed, but until the
migration is applied their activity has no `transaction_id`, or points to the old
transaction, and so to the wrong actor, if that is less than a day old. Stop writes
during steps 3 and 4 if you need the correct actor for every write.

### From a version before 1.2.0

Migrate while writes are stopped. There is no order that works with the
application running: older code cannot write to the migrated table, and 1.3.0
cannot write until `native_transaction_id` has been changed from `bigint` to
`xid8`.

1.  Complete steps 1 and 2 of the checklist above. Versions before 1.2.0 installed
    psycopg2; either switch the database URL to `postgresql+psycopg://` or install
    the `psycopg2` extra (see [Database Drivers](#database-drivers)).
2.  With 1.3.0 installed in development, generate the migration against a database
    that still has the old schema. `reorder_migration_ops` adds the `USING`
    clauses and the constraint swap.
3.  Stop all application writes.
4.  Apply the migration using 1.3.0. If you audit tables with composite primary
    keys, use 1.3.1 or later for all steps, and read
    [Composite primary keys](#composite-primary-keys) first.
5.  Deploy 1.3.0 to every application instance, then resume writes.

### Rolling back from 1.3.0

Downgrade the migration first, and then roll back the package. Downgrade with the version
that generated the migration or a later one, and with 1.3.1 or later if the migration
contains `op.reorder_pga_row_keys()`. If you are returning to a version before 1.2.0, stop
all writes **before downgrading** and keep them stopped until both steps are done.

**Duplicate transaction IDs.** The downgrade restores a constraint on
`pga_transaction.native_transaction_id` and can fail if duplicates exist, which
1.3.0 allows. Find them before downgrading:

```sql
SELECT native_transaction_id, array_agg(id)
FROM pga_transaction
GROUP BY native_transaction_id
HAVING count(*) > 1;
```

The rows belong to different transactions, so merging them loses attribution. If
you accept that, point `pga_activity.transaction_id` at the row you keep, and then
delete the others. If you configured `schema_name`, prefix the tables with your
audit schema, for example `FROM audit.pga_transaction`.

**Composite primary keys.** The downgrade also restores the old `row_key` order for
new rows. It converts existing rows only if the migration contains
`op.reorder_pga_row_keys()` calls, which 1.3.1 and later generate; otherwise see
[Converting rows later](#converting-rows-later).

### Unused transaction rows of 1.3.x

1.3.0 to 1.3.2 added a `pga_transaction` row for every `Session` transaction that wrote
to any table. 1.3.3 adds far fewer unused rows, and 1.4.0 adds none once its migration has
run. Existing unused rows stay. They are
harmless. To delete them, migrate to 1.4.0 first, which adds an index that this needs,
because every deleted row is looked up in `pga_activity`:

``` sql
DELETE FROM pga_transaction AS t
WHERE NOT EXISTS (SELECT 1 FROM pga_activity AS a WHERE a.transaction_id = t.id);
```

If you configured `schema_name`, prefix the tables with your audit schema.

### Changes in 1.3.0

Before 1.5.0, `init_app()` checked `server_version_num` and raised
`ImproperlyConfigured` when the server was older than PostgreSQL 14 (since 1.5.0,
both the default-schema lookup and the server-version check run lazily on first use,
so `init_app()` does not open a database connection). The first audited write also raises
`ImproperlyConfigured` with upgrade guidance when
`pga_transaction.native_transaction_id` is not `xid8`. In 1.3.0 to 1.3.2, all other
`Session` writes raise it as well. Since 1.3.3, a write whose target tables are known
not to be audited logs one warning and succeeds. If it reaches an audited table through
a trigger or cascade before the migration, that activity has no `transaction_id`, as in
releases before 1.3.0. The same applies to audited objects that a `before_flush`
listener of the application adds to a flush without any. Textual SQL still raises the
error, because its tables are not known. While Alembic is running,
`Session` writes skip the transaction row instead if the table is missing or not
migrated yet. Before 1.5.0, the `init_app()` version check opened a database
connection even when `default_schema=` was given (skipping it with a warning when the
database could not be reached), so startup could wait for libpq's connect timeout if
the database host was unreachable.

`jsonb_subtract_verbose` is evaluated by truthiness and
only affects the `jsonb_subtract()` and `jsonb_diff()` query helpers; stored
update `changed_data` is always shallow. Passing `False` leaves the default
mode. If you previously passed `False` and relied on verbose mode, pass `True`
and regenerate and apply migrations so the deployed `jsonb_subtract()` and
`jsonb_diff()` functions keep the FULL OUTER JOIN.

`__audit_args__` is validated when triggers are registered
and before modification checks, autogenerate, and audited ORM writes. Replace
ORM attribute names with database column names and fix typos in `exclude`,
because unsupported keys, invalid `exclude` values, and unknown columns now
raise `ImproperlyConfigured` instead of silently auditing those columns. For
joined-table inheritance, configure an inherited-table column on the class that
owns that table. Regenerate and apply migrations after correcting `exclude` so
the database triggers are updated.

`create_activity()` uses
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

Placeholder `pga_transaction` rows for Core/database-client
writes and database-level cascades are created by an updated `create_activity()`
trigger. Regenerate and apply migrations to deploy the new function; until then
those writes keep a `NULL` `transaction_id`. Session transaction writes update
placeholder rows and use `WHERE NOT EXISTS` to avoid duplicate current-transaction
rows, so the application database role needs `UPDATE`, `INSERT` and `SELECT` on
`pga_transaction` and the columns used by the transaction lookup.

The unique constraint on
`pga_transaction.native_transaction_id` is replaced by a non-unique index, and
transaction lookup matches the current transaction start time (`NOW() AT TIME
ZONE 'UTC'`) rather than a one-day session-timezone-dependent window. Regenerate
and apply migrations to swap the constraint for the index; reused transaction
IDs after a `pg_dump`/`pg_restore` into a fresh cluster now get new transaction
rows alongside historical rows instead of colliding or losing attribution.
`pg_upgrade` keeps the transaction counter and is not affected.

### Composite primary keys

Starting with 1.3.0, composite primary-key `row_key` values are sorted by
database column name instead of physical or model column order. Activity rows
written before the migration have the old order, and
`fetch_activity(instance)` does not find them until they are converted.

Migrations generated by 1.3.1 or later convert them, and convert them back on
downgrade. For each audited table with a composite primary key, they contain an
`op.reorder_pga_row_keys()` call directly before `get_pk_values()` is replaced:

-   Keep the calls directly before the replacement, in the same transaction.
-   Writes to **all** audited tables wait until the migration commits, because the calls
    lock `pga_activity`. Converting 300,000 rows took about 7 seconds in a test on a
    developer machine. If that is too long for your data, remove the calls from **both**
    `upgrade()` and `downgrade()` before you apply the migration, and follow
    [Converting rows later](#converting-rows-later).
-   They require PostgreSQL's default `READ COMMITTED` isolation level, and
    `reorder_migration_ops` (see [Configure Alembic](#2-configure-alembic)). Without that
    hook, a downgrade can deadlock with application writes.
-   Only models that are still audited are included. Add a call for any other table whose
    history you want to look up by key.

Not every row can be converted safely:

-   Rows whose recorded key values match neither order are left alone, and a warning with
    their number is logged by Alembic. This happens if the primary key was changed to other columns,
    or if recorded values were edited.
-   The old order is taken from the current column positions, which change if a key column
    is dropped and added again. Rows from before that are left alone too, if their key
    values are recorded. If the positions now match the name order, only a call without
    `with_function_change=True` warns about them.
-   Rows without recorded key values, because the key columns are excluded from auditing
    or were renamed, are assumed to have the old order that the current column positions
    give. This scrambles rows if you rolled back from 1.3.0 before and left some in the new
    order, or if a key column was dropped and added again since. In both cases, remove the
    calls and follow [Converting rows later](#converting-rows-later), which explains how to
    leave those rows out.

#### Converting rows later

Do this if 1.3.0 generated the migration that replaced `get_pk_values()`, or if you removed
the calls.

**If you already ran the SQL from the 1.3.0 README for a table**, its rows are converted,
unless you rolled back since without the calls shown at the end of this section. Do not
convert them again: with `max_id`, that scrambles rows whose key columns are excluded from
auditing or were renamed. If you may still roll back, only add those calls, without
`min_id`. If you put the SQL in a migration, delete it from there, because it would run again
when you upgrade after a rollback.

Otherwise, once the migration is applied, convert the rows in a separate one, with one call
per table. This does not block writes:

``` python
from alembic import op

import flask_postgresql_audit.alembic  # registers the operation


def upgrade():
    op.reorder_pga_row_keys("membership", schema="public", audit_schema="public")


def downgrade():
    pass
```

`schema` is the schema of the audited table, and `audit_schema` the one that contains
`pga_activity`. You can safely run it again: it compares each `row_key` with the key
values in `old_data` and `changed_data`, and leaves rows alone that already have the
new order.

This is not possible for rows whose key columns are excluded from auditing or were
renamed. If there are any, the call raises an error and changes nothing. Pass
`max_id`, the highest `pga_activity.id` from before `get_pk_values()` was replaced, to
convert them as well. If you did not record it, compare `pga_activity.issued_at`, which is
in UTC, with the time the migration was applied. With `max_id`, run the call **exactly
once** per table, because it reorders every row up to that ID that it cannot recognize.
The ID is different in every database, so do not use it for another one.

If your table has such rows, `max_id` alone is not enough in two cases. Both IDs are
inclusive:

-   **You rolled back from 1.3.0 before and left rows in the new order.** Use two calls that
    leave those rows out: one with `max_id` set to the last ID before them, and one with
    `min_id` set to the first ID after them, and `max_id` as above. Run each exactly once.
    Omit a call if there are no such rows.
-   **A key column was dropped and added again.** The operation cannot convert rows written
    before that, because it only knows the current column positions. Also pass `min_id`, set
    to the first ID written after the column was added again, so that the older rows are left
    alone. `fetch_activity()` finds them only if they happen to have the new order.

If you may still roll back, also edit the migration that replaced `get_pk_values()`, even
though it is already applied. Import `flask_postgresql_audit.alembic` in it, and add a call
for each table directly before the `op.replace_entity()` call for `get_pk_values()`, in
both functions. The one in `upgrade()` converts the rows written after a rollback, when you
upgrade again:

``` python
def upgrade():
    op.reorder_pga_row_keys(
        "membership",
        schema="public",
        audit_schema="public",
        order="name",
        with_function_change=True,
    )
    # op.replace_entity(...)


def downgrade():
    op.reorder_pga_row_keys(
        "membership",
        schema="public",
        audit_schema="public",
        order="position",
        with_function_change=True,
    )
    # op.replace_entity(...)
```

If you passed `max_id` above, make two more changes. Otherwise a rollback scrambles rows
that cannot be recognized:

-   Add `min_id`, set to the highest ID from before the replacement plus one, to both of
    these calls.
-   In the separate migration, replace `pass` in `downgrade()` with the calls from its
    `upgrade()`, and add `order="position"` to each.

Rows that you left out because they already had the new order keep it when you roll back, so
older versions do not find them until you upgrade again.

## Extensions

### Document Staging

The `document_staging` extension provides document lifecycle management and version revision tracking for models. It works with both Flask-SQLAlchemy's `db.Model` and SQLAlchemy 2.0 `DeclarativeBase` models. Staging timestamp columns are naive and receive naive UTC values; deleting a revision re-stamps the parent document's `cancelled_*` fields.

```python
from sqlalchemy.orm import Mapped, mapped_column

from flask_postgresql_audit.extensions.document_staging import (
    DocumentStaging,
    attach_listener,
)


class Article(db.Model, DocumentStaging):
    __tablename__ = "article"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]


# Attach session listener for automatic actor and timestamp tracking
attach_listener()
```

A class that is mapped imperatively works as well. `map_imperatively()` adds the
staging columns that the table does not have. If the table has one of them, it must be
mapped by the name that `DocumentStaging` uses. To change the definition of a staging
column, add it to the table, not to the class:

```python
import sqlalchemy as sa

from flask_postgresql_audit.extensions.document_staging import DocumentStaging


class Invoice(DocumentStaging):
    def __init__(self, number: str) -> None:
        self.number = number


invoice = sa.Table(
    "invoice",
    db.metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("number", sa.String),
)
db.Model.registry.map_imperatively(Invoice, invoice)
```

To audit such a class with the `Audit` mixin, map it before `audit.init_app()`.
Otherwise, its changes are not recorded. A declarative model with `__table__` can use
`DocumentStaging` if the table already has all staging columns except `revision_*`, and
the model maps them by the names that `DocumentStaging` uses. The definitions of the
table apply, so give its `docstatus` column a default of `Docstatus.DRAFT`.

The listener does not use the `actor_id_getter` given to `PostgreSQLAudit`. It
defaults to `flask_login.current_user.id`; for anything else, pass the getter here
too: `attach_listener(actor_id_getter=my_actor_id)`.

#### Lifecycle & Transitions

- **`Docstatus` states**: `DRAFT` (`"draft"`), `SUBMITTED` (`"submitted"`), `CANCELLED` (`"cancelled"`), `REVISED` (`"revised"`). The `docstatus_enum` PostgreSQL type stores member names (`DRAFT`, `SUBMITTED`, ...), so audit `changed_data` shows `'docstatus': 'DRAFT'`.
- **`doc.bump()`**: Advances document status (`DRAFT` -> `SUBMITTED` -> `CANCELLED`).
- **`doc.revise(new_doc)`**: Creates a new revision `new_doc` from a `CANCELLED` document and sets state to `REVISED`.
- **`doc.delete(session)`**: Deletes a `DRAFT` document. If it was a revision, reverts parent document status back to `CANCELLED`. In between, it flushes the whole session, also under `no_autoflush`, so that a constraint which allows one active document is not violated. Other pending objects must be complete at that point, and rows that refer to the revision, and are not removed or unlinked by a cascade, must be deleted before. During a flush, for example in a `before_flush` listener, it cannot do this, and such a constraint still fails.
- **Automatic Fields**: `created_by`, `created_on`, `submitted_by`, `submitted_on`, `cancelled_by`, `cancelled_on` are automatically set during session flush events.

### Custom PostgreSQL Aggregates (`alembic_utils`)

`PGAggregate` extends `alembic_utils` to manage custom PostgreSQL aggregate functions in Alembic migrations.

```python
from alembic_utils.replaceable_entity import register_entities

from flask_postgresql_audit.extensions.alembic_utils import PGAggregate

# Example: Define custom aggregate function entity
sum_agg = PGAggregate(
    schema="public",
    signature="custom_sum(numeric)",
    definition="(SFUNC = numeric_add, STYPE = numeric, INITCOND = '0')",
)

register_entities([sum_agg])
```

Registered aggregates are included when migrations are autogenerated. Run this
code before autogenerate starts, for example in a module your application imports.

## Running the tests

    git clone https://github.com/higamigu/flask-postgresql-audit.git
    cd flask-postgresql-audit
    pip install tox
    python scripts/run_tox_matrix.py

The script requires Docker unless you pass `--no-postgres`. It provisions PostgreSQL 14 through 18 containers, distributes the tox
environments across 4 parallel workers by default, and prints a pass/skip/fail
summary. Each worker gets its own database and Alembic migration directory, so
parallel runs cannot reset each other's schemas. Worker count is capped at the
number of PostgreSQL containers in the matrix (currently 5). Use `--workers N`
to change concurrency, `--verbose` to stream test output, `--fail-fast` to stop
at the first failure (sequential), `--no-postgres` to use an existing database
(sequential), or `--keep-postgres` to leave the containers running for
debugging. Install missing interpreters with `mise install python@3.13` or
`uv python install 3.13` to include them.

To run a single environment, provide a matching PostgreSQL server on `localhost`
yourself. Set `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` and
`POSTGRES_PORT` if they differ from the defaults (`postgres`, `postgres`,
`pg_audit_test` and `5432`). Use a disposable database, because the tests create
and drop objects in it:

    tox -e py315-pg18-schemaDefault-psycopg

The default driver is psycopg 3. For psycopg2, select the matching environment:

    tox -e py315-pg18-schemaDefault-psycopg2

To check that the previous release and your checkout can share a database, before
and after a migration, run this with [uv](https://docs.astral.sh/uv/) installed. It
uses the same `POSTGRES_*` settings, and creates and drops its own databases:

    python scripts/check_release_compat.py

## Pre-commit hooks

The repository uses [pre-commit](https://pre-commit.com/) to run Ruff and the
[ty](https://github.com/astral-sh/ty) type checker before each commit:

    pip install pre-commit
    pre-commit install
    pre-commit run --all-files
