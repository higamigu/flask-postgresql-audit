# Changelog

Here you can see the full list of changes between each Flask-PostgreSQL-Audit
release.

## Unreleased

-   Order generated migration operations by dependency across upgrades and downgrades: drop audit triggers before tables, create or replace audit functions and triggers after tables, only reorder `flask_postgresql_audit` entities and `PGTrigger`s, and stop dropping schemas with `CASCADE`. Document `reorder_migration_ops` in the main README Usage section.
-   Render `XID8` in generated migrations as `flask_postgresql_audit.types.XID8()` with an explicit package import, keep the `postgresql.XID8` alias for previously generated migrations, and always resolve reflected `xid8` columns to the package type.
-   Preserve all `PGAggregate` options in `from_database()` (`COMBINEFUNC`, serialize/deserialize functions, `PARALLEL`, `FINALFUNC_MODIFY`, moving-aggregate options, `HYPOTHETICAL` and ordered-set signatures) and quote argument types so definitions round-trip.

## 1.2.3 (2026-12-21)

-   Ignore empty or invalid client addresses instead of letting PostgreSQL's `INET` parser abort the application's write; invalid values are logged and stored as `NULL`.
-   Check only pending session changes when deciding whether to create a transaction row, instead of scanning every loaded audited object on each flush.
-   Detect relationship changes and cascade deletes on non-audited parents whose foreign key lives on an audited child, so no-backref one-to-many updates keep their actor and client address attribution.
-   Scope `audit.disable()` to the session passed to it so other sessions keep their triggers and transaction attribution, including transactions already open or started inside the block.
-   Keep database triggers disabled after a savepoint rollback inside `audit.disable()`.
-   Give each `Audit` model its own `__audit_args__` dict, use one global mapper configuration listener, bind audit schema only in `init_app()`, and configure joined-table subclasses for their own tables. `Audit.__audit_schema__` no longer defaults to `""`, and the internal `Audit.__init_audit__` hook was removed.
-   Load `__audit_relid__` and `__audit_rowkey__` lazily so selecting audited models no longer runs `get_table_relid`/`get_pk_values` per row, and build `fetch_activity()` row keys from object identity. Reading either column on a detached instance now raises `DetachedInstanceError`.
-   Return no activity from `fetch_activity()` for an empty sequence without constructing an empty `or_()`.
-   Make `document_staging.attach_listener()` idempotent so repeated registrations keep one global `before_flush` listener and use the latest actor getter.
-   Find existing `DocumentStaging` `revision_<pk>` columns by database column name as well as key, so models with a custom column key no longer get a duplicate column.
-   Stamp `submitted_*` and `cancelled_*` for all intermediate `DocumentStaging` transitions made before a flush, such as `DRAFT -> SUBMITTED -> CANCELLED` in one commit.
-   Update README examples for `row_key`, empty JSONB data, JSON value types and `Docstatus` values, fix the `records` typo, and document the `__audit_args__` exclude and `jsonb_subtract_verbose` options.

## 1.2.2 (2026-12-21)

-   **BREAKING CHANGE**: Raise the minimum supported PostgreSQL version from 13 to 14 (PostgreSQL 13 reached end of life in November 2025), and cover PostgreSQL 14 and the audit schema in the tox matrix and CI.
-   Fix the `Different Schema` README example to pass `schema_name` instead of the ignored `schema` keyword.
-   Insert the transaction row for ORM bulk UPDATE/DELETE statements so their activities keep actor and client address attribution.
-   Create a transaction row for new audited objects whose tracked attributes did not change, such as rows with only server defaults or excluded columns.
-   Restore nested `audit.disable()` blocks correctly, keep auditing disabled across commits made inside the block, and switch auditing back on for other sessions that began a transaction inside the block.
-   Resolve audit model relation IDs using schema-qualified table names and filter `fetch_activity()` by table schema so same-named tables in different schemas stay separate.
-   Allow `DocumentStaging` models to declare their own `revision_<pk>` column without raising `TypeError`, and avoid adding duplicate revision foreign key constraints.
-   Stop the `DocumentStaging` listener from overwriting `submitted_*` and `cancelled_*` fields on later edits; stamp them only when `docstatus` transitions to that state.

## 1.2.1 (2026-12-21)

-   Register the `XID8` type when `flask_postgresql_audit` is imported rather than in `init_app`, so generated migrations that use `postgresql.XID8()` load in processes that never call `init_app`.
-   Find the legacy `native_transaction_id` exclusion constraint through the connection's `search_path` when no audit schema is configured, instead of assuming `public`.
-   Recreate the `btree_gist` extension, if missing, before restoring the legacy exclusion constraint on downgrade.
-   Warn during autogenerate when existing `pga_transaction` rows share a `native_transaction_id`, which would make the new unique constraint fail.
-   Document the PostgreSQL 13 requirement and the 1.2.0 upgrade steps in `README.md`.
-   Add a release workflow that builds, publishes to PyPI and creates the GitHub release for `v*` tags.

## 1.2.0 (2026-11-13)

-   **BREAKING CHANGE**: Require PostgreSQL 13 or newer for `pg_current_xact_id()` and the `xid8` type.
-   **BREAKING CHANGE**: Generate and apply the `native_transaction_id` migration (with `reorder_migration_ops`) before deploying this version. Audited writes insert `xid8` values and fail while the column is still `bigint`.
-   **BREAKING CHANGE**: `native_transaction_id` must be unique in `pga_transaction`. Rows the old exclusion constraint allowed (the same ID more than an hour apart, e.g. after restoring into a new cluster) must be resolved before migrating.
-   Add support for psycopg 3 and make it the default PostgreSQL driver.
-   Keep psycopg2 support available through the `psycopg2` optional dependency extra.
-   Add support for Python 3.14 and 3.15.
-   Run the test suite against both psycopg 3 and psycopg2.
-   Add pre-commit hooks for Ruff and the ty type checker.
-   Add PostgreSQL 15 through 18 as a tox matrix dimension.
-   Run the tox matrix in parallel with isolated per-worker databases and migrations, capped by the number of PostgreSQL containers.
-   Add `scripts/run_tox_matrix.py` to run the full tox matrix with one command, including temporary PostgreSQL containers.
-   Replace deprecated `txid_current()` with `pg_current_xact_id()` and store `native_transaction_id` as PostgreSQL `xid8`. Existing `bigint` columns are migrated with `USING native_transaction_id::text::xid8` when `reorder_migration_ops` is used.
-   Replace the `native_transaction_id` exclusion constraint with a unique constraint. This keeps one transaction row per database transaction without requiring the `btree_gist` extension, which is no longer created.
-   Add Alembic autogenerate support for `xid8`, including type reflection and `USING` clauses when `native_transaction_id` changes between `bigint` and `xid8`.
-   Drop the legacy `native_transaction_id` exclusion constraint during autogenerate and restore it on downgrade, so the generated migration runs without manual edits.
-   Re-register audit entities after blind create detection, keeping repeated autogenerate runs in the same process accurate.

## 1.1.3 (2026-08-21)

-   Add `jsonb_diff()` function to recursively compute differences across JSONB objects and arrays.

## 1.1.2 (2026-08-21)

-   Add dedicated `jsonb_array_subtract()` function to support set difference operations on JSONB arrays.
-   Add unit tests for `DocumentStaging` and `PGAggregate` extensions.
-   Add `reorder_migration_ops` troubleshooting guide to `README.md`.

## 1.1.1 (2026-08-08)

-   Fix test teardown downgrade error in migration listener.
-   Fix `pg_audit_enabled` state thread-safety using `ContextVar`.
-   Quote schema names and parameterize schema existence queries in Alembic operations.
-   Remove unused templates and unused `hybridmethod` descriptor.
-   Document `DocumentStaging` and `PGAggregate` extensions in `README.md`.

## 1.1.0 (2026-08-07)

-   Bump `alembic` dependency to `>=1.18.0`.
-   Refactor Alembic integration to use the official Plugin API and DispatchPriority system.
-   Add multi-schema test matrix and schema-aware support to the test suite.
-   Modernize Python type annotations, imports, string formatting, and clean up code using Ruff.
-   Simplify context managers and type-hint fixtures in tests.

## 1.0.9 (2026-08-07)

-   Change `fetch_activity` join clause to `outerjoin`.
-   Resolve type checking errors.

## 1.0.8 (2026-03-30)

-   Update `Audit` mixin class and refactor `fetch_activity` method, removing rowkey filter on class scope.
-   Add PostgreSQL function `get_table_relid`.
-   Fix `get_pk_values` returns wrong jsonb type if primary key columns are null.

## 1.0.7 (2025-12-15)

-   Fix cartesian join when providing a table model to `fetch_activity()`.

## 1.0.6 (2025-12-15)

-   Add `fetch_activity()` statement constructor with optional `verb` filtering, ordered by ID descending.
-   Add `hybridmethod` descriptor.
-   Add extension `document_staging`.

## 1.0.5 (2025-11-27)

-   Add `alembic_utils` extension `pg_aggregate`.

## 1.0.4 (2025-11-17)

-   Fix: use explicit schema prefix to call `get_pk_values()` in `create_activity`.

## 1.0.3 (2025-11-14)

-   Fix: use schema prefix when calling `jsonb_subtract()` in audit trigger functions.

## 1.0.2 (2025-11-14)

-   Support optional verbose value comparison in `jsonb_subtract()`.

## 1.0.1 (2025-10-30)

-   Update authors in `pyproject.toml` and update `README.md`.

## 1.0.0 (2025-10-30)

-   Forked from PostgreSQL-Audit.
-   Rename `VersioningManager` to `PostgreSQLAudit`.
-   Drop `__versioned__` attribute pattern in favor of `Audit` mixin class.
-   Use `alembic` to make database objects required by pg_audit stateful.
-   Utilize `alembic_utils` to generate migration operations.
-   Blindly create newly generated database object
    to circumvent `alembic_utils` known issue when
    object depends on another object in same migration, issue: [#41](https://github.com/olirice/alembic_utils/issues/41).
-   Update README and LICENSE.

## 0.17.1 (2023-11-06)

-   Fix package name to be in lowercase in `pyproject.toml`.

## 0.17.0 (2023-11-04)

-   Use the `pyproject.toml` standard to specify project metadata,
    dependencies and tool configuration. Use Hatch to build the project.
-   Make the documentation buildable again.
-   Fix some grammar and formatting issues in the documentation
-   Refactor `VersioningManager.audit_table()` method and extract the
    query building logic into a new method
    `VersioningManager.build_audit_table_query()`.
-   Fix a deprecation warning about `sqlalchemy.orm.mapper()` symbol
    usage on SQLAlchemy 2.0.

## 0.16.0 (2023-08-04)

-   **BREAKING CHANGE**: Drop support for PostgreSQL 9.5, 9.6 and 10,
    which have reached end of their lives.
-   Add support for SQLAlchemy 2.0
-   Remove unused `VersioningManager.cached_ddls` attribute
-   Removed redundant statement caching from
    `VersioningManager.audit_table`

## 0.15.0 (2023-05-15)

-   **BREAKING CHANGE**: `flask.activity_values` doesn\'t require
    request context (#75, courtesy of tvuotila)
-   **BREAKING CHANGE**: Drop support for Python 3.7
-   Fix some SQLAlchemy 2.0 deprecation warnings (#76, courtesy of
    tchapi)
-   Remove unnecessary checks for Flask request context
-   Remove unnecessary `__future__` import

## 0.14.1 (2023-04-26)

-   Fix compatibility with Flask-SQLAlchemy\<3.0

## 0.14.0 (2023-04-26)

-   **BREAKING CHANGE**: Drop support for Python 3.6, which reached the
    end of its life on December 23rd, 2021.
-   **BREAKING CHANGE**: Drop support for SQLAlchemy 1.1, 1.2 and 1.3,
    which are no longer maintained.
-   Fix `SAWarning` from SQLAlchemy 1.4 about missing `inherit_cache`
    attribute
-   Fix deprecation warnings from Flask 2.2 about `_app_ctx_stack.top`
    and `_request_ctx_stack.top` usage.
-   Add support for Flask-SQLAlchemy 3.0
-   Add support for Python 3.10 and 3.11

## 0.13.0 (2021-05-16)

-   Add SQLAlchemy 1.4 support
-   Add Python 3.9 support
-   **BREAKING CHANGE**: Drop Python 2.7 and 3.5 support. Python 2.7
    reached the end of its life on January 1st, 2020 and Python 3.5 on
    September 13th, 2020.

## 0.12.4 (2020-02-18)

-   Specify the column names when inserting new audit rows (#49,
    courtesy of quantus)

## 0.12.3 (2020-01-16)

-   Added nesting of activity values (#48, courtesy of tvuotila)

## 0.12.2 (2019-11-12)

-   Made disable context manager use a finally block (#42, courtesy of
    ElPicador)

## 0.12.1 (2019-10-18)

-   Added commits missing from 0.12.0

## 0.12.0 (2019-10-15)

-   Create only single transaction per database transaction (#37)

## 0.11.1 (2019-03-20)

-   Fixed `postgresql_audit.enable_versioning` parameter to work in
    situations where the transaction is rolled back and this parameter
    is set by the rollback operation as an empty string.

## 0.11.0 (2019-03-10)

-   Changed the use of `session_replication_role` to
    `postgresql_audit.enable_versioning` parameter. This change was made
    in order to allow temporarly disable versioning in environments such
    as Heroku where changing `session_replication_role` configuration
    setting even on transaction level is impossible. (#31)
-   Drop and create `jsonb_substract` function instead of replacing it
    (#29, courtesy of AdamSelene)

## 0.10.0 (2018-07-20)

-   Added support for PostgreSQL 10 statement level trigger transition
    tables. Huge performance boost for heavy inserts.

## 0.9.3 (2018-05-13)

-   Force timestamps to use UTC as timezone (#30, courtesy of quantus)
-   Dropped Python 3.3 support

## 0.9.2 (2017-12-13)

-   Added PostgreSQL 10 support

## 0.9.1 (2017-10-10)

-   Fixed `jsonb_subtract` (jsonb - jsonb) support for arrays as values

## 0.9.0 (2017-09-06)

-   Added different PostgreSQL versions (9.4, 9.5 and 9.6) to test
    matrix
-   Defined activity `old_data` and `changed_data` defaults as empty
    JSONBs
-   Made `Activity.data` use new 9.6 JSONB `concat` operator. On
    PostgreSQL 9.5 and 9.4 this still uses fallback function.

## 0.8.4 (2016-03-27)

-   Allowed passing `transaction_cls` parameter to `activity_base`
    function (#23, pull request courtesy jmagnusson)

## 0.8.3 (2016-08-20)

-   Fixed Flask ExtDeprecationWarnings (#17, courtesy of jpvanhal)

## 0.8.2 (2016-08-20)

-   Added a workaround for SQLAlchemy issue #3778

## 0.8.1 (2016-08-20)

-   Fixed `modified_columns` method to work with synonym properties

## 0.8.0 (2016-08-03)

-   Added `transaction` table
-   Moved `actor_id` and `client_addr` columns to `transaction` table

## 0.7.0 (2016-03-06)

-   Added support for PostgreSQL 9.5. Certain JSONB subtraction
    operators are only created if used PostgreSQL version is below 9.5.
-   Added `rename_table` migration function

## 0.6.0 (2016-01-13)

-   Added support for activity schema configuration (#4, courtesy of
    jmagnusson)

## 0.5.2 (2016-01-09)

-   Avoid empty string INET value with Flask `VersioningManager` (#10,
    courtesy of asfaltboy)

## 0.5.1 (2015-04-14)

-   Fixed migration helpers to work with alembic operations object

## 0.5.0 (2015-04-13)

-   Added `alter_column` migration helper function
-   Added `change_column_name` migration helper function
-   Added flake8 checks
-   Added isort checks
-   Added `jsonb_change_key_name` function expression
-   Added `jsonb` substraction operator to support text data type
-   Added `remove_column` migration helper

## 0.4.2 (2015-03-13)

-   Added `data` `hybrid_property` for `Activity` model. This property
    makes it easy to find all changes made in given record.

## 0.4.1 (2015-03-13)

-   Made `client_addr` overridable
-   Removed `client_port` column from `activity` table (doesn\'t make
    sense in web environment)

## 0.4.0 (2015-03-12)

-   Added default value for `audit_table` exclude parameter
-   Changed `row_data` and `changed_fields` types from HSTORE to JSONB
-   Removed `object_id` column from `activity` table
-   Renamed `row_data` to `old_data` and `changed_fields` to
    `changed_data`

## 0.3.0 (2015-02-24)

-   Added Flask extension
-   Rewrote activity values setting. Now values are set after the flush
    phase occurs.

## 0.2.3 (2015-02-21)

-   Added explicit committing of `audit_table` ddl statements

## 0.2.2 (2015-02-21)

-   Made `actor_id` and `actor` properties of `Activity` model
    configured during mapper configuration phase

## 0.2.1 (2015-02-20)

-   Added `audit_table` function

## 0.2.0 (2015-02-19)

-   Added `__versioned__` configuration parameter for models
-   Added customizable column exclusion support for versioned models

## 0.1.7 (2015-02-18)

-   Removed foreign key from `actor_id` in `Activity` model

## 0.1.6 (2015-02-18)

-   Added support for callables as activity values
-   Changed composite primary key separator from \',\' to \'\|\'

## 0.1.5 (2015-02-18)

-   Fixed pypi setup

## 0.1.4 (2015-02-18)

-   Made `actor` class and `actor_id` column customizable

## 0.1.3 (2015-02-17)

-   Made all file reads use absolute paths

## 0.1.2 (2015-02-17)

-   Removed all default indexes from activity table

## 0.1.1 (2015-02-17)

-   Added `__repr__` for activity classes
-   Removed session user name column from activity table
-   Removed application name column from activity table

## 0.1 (2015-02-17)

-   Initial public release
