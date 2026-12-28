# Changelog

Here you can see the full list of changes between each Flask-PostgreSQL-Audit
release.

## Unreleased

-   Document that `DISCARD ALL` in `AUTOCOMMIT` mode needs psycopg 3.3.5 or newer, or connections without prepared statements. The minimum version of psycopg stays the same (#209).
-   Raise the error if switching auditing off or on for a `disable()` block makes the transaction fail, for example because the statement is canceled. Before, it was ignored, and PostgreSQL silently rolled the transaction back at the commit (#199).
-   Recognize statements such as `SET TRANSACTION`, `RESET ALL` and `COMMIT` after a nested comment. Before, `SET TRANSACTION` could fail there because the actor was sent first, and later writes could lose their actor. Also search a statement with many `;/*` in linear time (#202).
-   Do not call the getters for the actor, the client address and the metadata when `fetch_activity()` reads the activities of a row whose key is a `timestamptz`, range, multirange, `interval`, `bytea`, or an array of these (#217).
-   Keep the pending objects of a `db.session` with its own `scopefunc` when the extension looks up the default schema, or `audit.verify(db=...)` the engine. Before, both could remove the session (#220).
-   Read the activities of many instances with `fetch_activity([...])` in linear time. For 2,000 instances, this takes less than a second instead of several (#193).
-   Support `DocumentStaging` classes that are mapped with `registry.map_imperatively()`, and declarative ones with a `__table__` that has the staging columns (#110).
-   Autogenerate triggers for an excluded column whose name contains `:` only once, instead of in every migration, and also when `exclude` changes later (#216, contributed by @Aaqibhafeezkhan).
-   Lock the tables in the same statement that changes a foreign key of `pga_activity` or `pga_transaction`. Before, a migration on a connection in `AUTOCOMMIT` mode released the locks too early, so dropping or creating the foreign key of `pga_activity` could deadlock with audited writes (#213).
-   Drop the foreign key to the old actor table before the table itself if a migration changes `actor_cls` and drops the table (#214).
-   Create your own `alembic_utils` views and functions that call an audit function, such as `jsonb_diff()`, after the audit functions if the same migration creates both. Before, autogenerate or the migration failed (#79).

## 1.5.0 (2026-12-25)

-   Extend `fetch_activity()` with primary-key lookup (`pk=...`, supporting single and composite PKs and deleted records without an extra `SELECT`) and optional `verbs`, `actor_id`, `transaction_id`, `since`, `until`, and `changed_columns` filters (#61).
-   Automatically filter `fetch_activity()` by the polymorphic discriminator when querying a single-table inheritance (STI) subclass or instance, including descendant subclasses across `insert`, `update`, `delete`, and table-wide `truncate` on class queries, while leaving queries on the base STI class unfiltered (#96).
-   Add `audit.verify()` (`VerificationReport` / `VerificationIssue`) and the `flask audit check` CLI command to detect missing audit tables/columns/functions, wrong `xid8`/`jsonb` column types, missing or disabled triggers, stale `exclude`/`truncate`/`disable_roles` trigger definitions, and orphaned audit triggers (#59).
-   Add `audit.transaction_context(actor_id=..., client_addr=..., **extra_data)` (a thread- and async-safe `ContextVar` context manager), `PostgreSQLAudit(metadata_getter=...)`, the nullable deferred `pga_transaction.extra_data` JSONB column, `flask_pga.extra_data` support in `create_activity()`, and `transaction_extra_data` in `fetch_activity()` (#47).
-   Add `actor_fk` (default `True`) and `actor_ondelete` options for `actor_cls` so applications that hard-delete users can either omit the foreign-key constraint (keeping the actor's PK value in `pga_transaction` with a viewonly `Transaction.actor` relationship) or configure `ON DELETE SET NULL` / `RESTRICT` / `NO ACTION` / `CASCADE` (#35).
-   Start a new unattributed `pga_transaction` row when a direct database client clears `flask_pga.actor_id` or `flask_pga.client_addr` to `''` within a transaction, instead of reusing the earlier actor (#197).
-   **Behaviour change**: avoid `SERIALIZABLE` serialization failures on concurrent audited writes to unrelated rows by caching the transaction's `pga_transaction` row in a transaction-local setting verified via `Tid Scan` and omitting the database-level `pga_activity.transaction_id` foreign key by default. Queries that join `Activity` and `Transaction` without an explicit `ON` clause (such as `select(Activity).join(Transaction)`, `join_from(Activity, Transaction)`, or `Activity.__table__.outerjoin(Transaction.__table__)`) now require an explicit `ON` condition or `join(Activity.transaction)`; pass `PostgreSQLAudit(transaction_fk=True)` to keep the database-level foreign key (#187).
-   Audit `TRUNCATE` statements on audited tables via an `AFTER TRUNCATE ... FOR EACH STATEMENT` trigger that records one `pga_activity` row with `verb = 'truncate'`, `row_key = '[]'`, and empty data; opt out per model with `__audit_args__ = {"truncate": False}` (#46).
-   Remove the unused `revoke_cmd` entry from `audit.context`, add a `disable_roles` allow-list option to restrict which PostgreSQL roles may bypass auditing with `flask_pga.enable_audit = false` / `audit.disable()`, and document audit trail hardening with a minimal-privilege application role (#45).
-   Use `MetaData.schema` for audit functions and triggers when `schema_name` is not set and the application's `MetaData` defines a default schema (#146).
-   Raise `ImproperlyConfigured` when an explicit `default_schema` differs from `current_schema()` on a new database where `pga_activity` does not yet exist in `default_schema`, instead of generating a migration that fails (#140).
-   Defer the `current_schema()` lookup and PostgreSQL 14+ version check until first use instead of opening a database connection during `init_app()`, and retry default-schema resolution if the database was temporarily unreachable (#89).
-   Scope generated audit models, entity sets, triggers, and session attribution per `SQLAlchemy` database so one `PostgreSQLAudit` instance can be initialized on multiple databases without overwriting the earlier database's state, with `audit.Activity`/`audit.Transaction` following the active app context and `audit.activity_model(db)`/`audit.transaction_model(db)` for direct access (#82).
-   Add explicit Alembic comparator binding via `context.configure(..., pga_audit=audit)` and `register_audit_metadata(metadata, audit)`, and stop applying a sole registered audit's operations to unrelated secondary databases whose metadata has no audit tables (#85).
-   Extend `scripts/check_release_compat.py` to cover `DocumentStaging`, `PGAggregate`, `__audit_args__["exclude"]`, `actor_cls`, and `fetch_activity()` on rows written before the migration (#144).

## 1.4.1 (2026-12-23)

-   Support connections and engines with the execution option `stream_results` or `yield_per`. Since 1.4.0, a `SELECT` that calls a function could fail there with `syntax error at or near "SHOW"`. `disable()`, `pg_audit_enabled = False` and `insert_transaction()` failed there in earlier versions too (#188).
-   Record the actor and client address of the right `PostgreSQLAudit` when a process has several `SQLAlchemy` objects, each with its own database and `PostgreSQLAudit`. Before, writes to one database could get the actor of another one's getter, or fail with its error. This covers `db.session`; a `Session` that you create yourself still uses the first `PostgreSQLAudit` whose tables exist in the database (#189).
-   Document that `disable(session)` also stops auditing for other sessions that share a connection with this one, as in `Session(connection)`. Keep it off there in two more cases: when another session rolls back a savepoint inside the block, also the one with which it has joined the transaction of the connection, and when the block begins in a failed transaction (#181).
-   Document that `insert_transaction()` raises an error in a read-only transaction and on a hot standby. Reads work there, also if they call functions (#99).
-   Document which function calls in a `SELECT` are not noticed as a possible write. Writes in `EXPLAIN ANALYZE`, `EXECUTE` and lambda statements have recorded the actor since 1.4.0, and are now tested (#100).
-   Find the activities of rows whose key is a range of dates or timestamps, an `interval`, `bytea`, or an array or multirange with `timestamptz`, with `fetch_activity(instance)` for any `TimeZone`, `DateStyle`, `IntervalStyle` and `bytea_output` of the session. Since 1.4.0, such rows were only found if the session used PostgreSQL's defaults and UTC. Fetching the activities of many rows with such a key, or with a `timestamptz` key, is also several times faster (#184).
-   Sort `__audit_args__["exclude"]` if it is a `set` or `frozenset`. Before, the order could change between processes, so `flask db check` could fail and `flask db migrate` could propose replacing the triggers again and again. Such a model may get one last migration that puts the names in order (#190).
-   Accept a `client_address_getter` value with leading zeros in the prefix length of an IPv6 address, such as `2001:db8::1/064`. Before, the write failed (#191).
-   Support models that use SQLAlchemy's `AbstractConcreteBase`. The tables of its subclasses are audited, not the union to which the base is mapped. Before, `init_app()` raised `UnmappedClassError` if there was such a model, even if it was not audited, or the generated migration failed with `relation "public.pjoin" does not exist` (#156).
-   Document that a write to an audited table fails if a value is too large for `jsonb`, which is about 134 MB for `bytea`, even if its column is excluded (#192).
-   Keep the actor, and keep auditing off in a `disable()` block, after `RESET ALL`, `RESET flask_pga.*` or `DISCARD ALL`. Before, later writes in the transaction could lose their actor, and were recorded inside the block (#195).
-   Do not send the actor before a statement such as `SET TRANSACTION` or `LOCK TABLE` because of a word or semicolon in one of its comments or strings, which some tracing tools add. Since 1.4.0, `SET TRANSACTION ISOLATION LEVEL` could fail with `must be called before any query` (#196).
-   Document that `COMMIT`, `ROLLBACK` and similar statements that are executed as text can lose the actor, or end a `disable()` block early, if they share a string with a write, are sent with a cursor of the driver, or are used with psycopg2 (#198).

## 1.4.0 (2026-12-23)

-   Do not fail Core and textual DML through a `ShardedSession` with an `AssertionError`, also for tables that are not audited. Such writes now record the actor on every shard that they reach (#173, contributed by @devoleve).
-   **Can stop an application from starting:** raise `ImproperlyConfigured` when a single-table subclass uses `Audit` but the class that owns the table does not. Before, nothing was recorded for such a model, without a warning. Add `Audit` to the class named in the error and generate a migration, which audits all rows of the table, or remove `Audit` from the subclass (#155).
-   Stop recording writes on connections in `AUTOCOMMIT` mode when auditing is switched off with `pg_audit_enabled = False` or `disable()`. Before, both had no effect there. The README names a limitation with PgBouncer (#172).
-   Raise the minimum `alembic` version to 1.18.3. With older versions, autogenerate stopped with `NoReferencedTableError` when a foreign key in the database referred to a table that was not reflected (#165).
-   **BREAKING CHANGE**: record values independently of the settings of the session that writes them, with `timestamptz` values in UTC. Before, `fetch_activity(instance)` missed rows of tables with a `timestamptz` or `tstzrange` primary key if they were written in another `TimeZone`. **Deploy the package before you migrate** if you audit such tables: older code does not find the new keys unless its sessions use UTC. Existing rows are not changed. A few other key types have a similar limitation, also listed there: see [From 1.3.x to 1.4.0](https://github.com/higamigu/flask-postgresql-audit/blob/main/README.md#from-13x-to-140) (#113).
-   Do not fail writes to audited tables with a `json` column when the value is valid for `json`, but not for `jsonb`, such as one that contains `\u0000`. Such a value is recorded as a string with its JSON text (#112).
-   Leave virtual generated columns, which PostgreSQL 18 added, out of `old_data` and `changed_data`. Before, they were recorded as `null`, because triggers do not see their values (#114).
-   Make bulk writes to audited tables about 3 to 4 times faster, by looking up the primary key once per statement instead of for every row, and comparing the rows of an `UPDATE` only once. Declare the volatility of the installed query functions, so that PostgreSQL can optimize calls to them. The README has a section about the cost of bulk writes (#43).
-   Leave columns that a primary key only includes, as in `PRIMARY KEY (id) INCLUDE (name)`, out of `row_key`. Before, `fetch_activity(instance)` did not find the rows of such a table, and an update of an included column was recorded as a `delete` and an `insert`. Existing rows are not changed (#183).
-   Add indexes to `pga_activity` for `fetch_activity()` and for `transaction_id`. Building them blocks writes to audited tables until the migration commits; the README explains how to build them before the migration instead (#36).
-   Send the actor and client address to the audit trigger once per transaction, instead of writing `pga_transaction` around every `Session` write. The `bulk_*` methods, `session.connection().execute()`, database functions, deferred triggers, and flushes to several shards or databases now record the actor. Transactions that record no activity no longer add a row, transactions that only read send nothing, and a role that writes needs no privileges on `pga_transaction` any more. All this needs the migration; until then, 1.4.0 adds a row for every `Session` transaction that writes. `audit.insert_transaction()` still writes the row at once, and is now documented for `COPY` with a cursor of the driver. Other database clients can name an actor with `set_config()` (#119).
-   **Behaviour change**: record each actor when the actor or client address changes within one transaction. Before, all activities of the transaction got the first actor. Such a transaction now has several `pga_transaction` rows with the same `native_transaction_id`, so join on `transaction_id` instead. A write without an actor, for example after a logout, keeps the previous one (#176).
-   Add the column `source` to `pga_transaction`: `session` if a `Session` sent the actor, even if there was none, and `trigger` otherwise. It is `NULL` for existing rows, because their origin is not known (#98).
-   Keep auditing switched on or off as requested when a transaction or savepoint is ended by a `ROLLBACK TO SAVEPOINT`, `ROLLBACK` or `COMMIT` that is executed as text, or by the connection of the driver, and when several sessions share a connection. Before, this could bring back an earlier setting: writes after a `disable()` block were then not recorded, or writes while auditing was off were (#185).

## 1.3.3 (2026-12-22)

-   Do not leave an unused `pga_transaction` row for `Session` writes to tables that are not audited. Since 1.3.0, each transaction with only such writes added one. If these writes change audited tables through a trigger or cascade, the row is still written, with the actor. To find out, each such write with an actor or client address is now followed by one statement instead of preceded by two, and the transaction sends three more when it commits. A write that involves an audited model can still leave an unused row if it records no activity, for example if it matches no row, changes only excluded columns, or only adds a child to a collection of an audited object. **Behaviour change**: if only a deferred constraint trigger changes an audited table, during the commit, its activity no longer has an actor. **Behaviour change**: if the actor changes within a transaction, all its activities now usually get the actor of the first `Session` write that targets or changes an audited table, not of the first `Session` write of any kind. Commit before you switch to another actor. The README explains how to delete the existing unused rows (#168).
-   Do not fail `Session` writes to unaudited tables until `pga_transaction.native_transaction_id` is migrated to `xid8`. This was the case since 1.3.0; now they log one warning and succeed. Until the migration, changes that such a write causes in audited tables through a trigger or cascade have no `transaction_id`, as before 1.3.0. Writes to audited tables and textual SQL still raise `ImproperlyConfigured` (#169).
-   Stop recording writes when `pg_audit_enabled` is set to `False` while a session's transaction is open, and keep them off when a `disable()` block ends while the flag is `False`. Before, these writes were recorded without an actor (#162).
-   Do not write an unused `pga_transaction` row for an ORM `INSERT` or `UPDATE` with a list of parameters if SQLAlchemy sends it to another database than the one of the statement's bind (#163).
-   Allow deleting a `DocumentStaging` revision when a constraint permits only one active document per key. Since 1.3.0, this failed with a unique or exclusion violation, because the parent was set back to `CANCELLED` before the revision was deleted. For a revision, `delete()` now flushes the whole session in between, also under `no_autoflush`. Complete other pending objects, and delete rows that refer to the revision and are not removed or unlinked by a cascade, before you call it (#167).
-   Add the `USING` clauses for the `bigint` to `xid8` change of `native_transaction_id` to generated migrations even if `env.py` does not use `reorder_migration_ops`. Before, such a migration failed when it was applied (#170).

## 1.3.2 (2026-12-22)

-   Do not fail migrations that write through a `Session` before `pga_transaction` exists, after it is dropped, or before its `native_transaction_id` column is changed to `xid8`. Since 1.3.0, this broke upgrading an empty database if an older revision contained such a write (#160).
-   Resume auditing in an open transaction when `pg_audit_enabled` is set back to `True`. Before, writes were not recorded until the next transaction if the current one began while it was `False` (#149).
-   Record the actor and client address for `session.execute()` DML when a custom `Session.get_bind()` chooses the engine by the kind of statement, such as one that sends only writes to a leader (#151).
-   Do not write a `pga_transaction` row that no activity refers to for each `Session` write in `AUTOCOMMIT` mode, unless a transaction was opened with an explicit `BEGIN`. These writes are still recorded without an actor, which is now documented and logged as a warning once per engine (#150).
-   Do not propose dropping and recreating the foreign keys of the audit tables in every migration when `schema_name` names the default schema, such as `schema_name="public"`. `flask db check` can pass there now (#142).
-   Do not raise `KeyError` on flush after setting an attribute that a single-table subclass leaves out with `exclude_properties` (#157).
-   Support `fetch_activity(instance)` for joined-table inheritance with three or more levels. Before, it raised `ImproperlyConfigured` (#154).

## 1.3.1 (2026-12-22)

-   Correct the README: split the upgrade guide into separate checklists for 1.2.x and for versions before 1.2.0, which need opposite deploy and migration orders; make the quick start, Flask-Migrate setup, logging and `PGAggregate` examples work as written; replace the JWT actor getter example, which failed writes outside a request; list the `Session.bulk_*` methods as unattributed; state that activity is recorded on flush and that `jsonb_diff()` reports removed keys only with `jsonb_subtract_verbose=True`; and document `actor_cls`, `client_address_getter`, `audit.func` and the separate `DocumentStaging` actor getter.
-   Warn in the README that autogenerate can propose dropping tables with `include_schemas=True` when they are on the `search_path` but not in `current_schema()`, and explain which `schema_name` and `default_schema` settings are safe there.
-   List 1.3.x as the supported release line in `SECURITY.md`.
-   Check README snippets in the test suite for valid syntax, undefined names and imports that do not resolve.
-   Check the contents and metadata of the wheel and sdist in CI and before publishing.
-   Adopt a compatibility policy: a release's migration must keep working with the previous release's code. CI checks it by writing with both versions before and after the migration, and with the previous release after a downgrade.
-   Create, replace and drop audit triggers correctly on tables whose name or schema needs quoting, such as `Tenant.article` or `public.MixedCase`. Their migrations failed before. Names that contain double quotes or backslashes are not supported and now raise `ValueError` when a migration is generated.
-   Parse `PGAggregate` definitions that contain parentheses in an option, and reflect aggregates with mixed-case or special-character names, so autogenerate no longer fails or generates invalid SQL for them.
-   Create the `docstatus_enum` type shared by `DocumentStaging` models only if it is missing, and drop it on downgrade only if nothing uses it. Before, the migration of every staged model after the first failed with `type "docstatus_enum" already exists`.
-   Support `alembic check` and `flask db check` when the audit schema does not exist yet (contributed by @jay23606), and document the command as the way to find out whether a database needs a migration.
-   Never let autogenerate propose dropping the audit tables in use. This happened when they were on the `search_path` but not in `current_schema()`, and applying the migration deleted all audit history.
-   Make `disable()` work for sessions with several binds, without a default bind, or with non-PostgreSQL binds. Before, it raised `UnboundExecutionError` or sent PostgreSQL statements to other databases. It also no longer raises when the session's transaction has failed and still has to be rolled back.
-   Keep auditing on after a `disable()` block when a savepoint that was created inside the block is rolled back later. Before, the rest of the transaction was not recorded.
-   Record the actor and client address for writes on a connection that is passed in `bind_arguments` or returned by a custom `Session.get_bind()`.
-   Record the actor and client address for DML inside a CTE of a `Session` statement.
-   Keep the audit transaction row in the audit schema when a `schema_translate_map` is used. Before, every `Session` write failed, also for models that are not audited.
-   Do not fail `Session` writes with a unique violation when a restored database reuses transaction IDs before the 1.3.0 migration is applied.
-   **Can stop an application from starting:** raise `ImproperlyConfigured` when a subclass excludes a column that the triggers still record, because they use the `__audit_args__` of the class that owns the table. Before, such an `exclude` was silently ignored and the column's values were written to `pga_activity`. Move the `exclude` to the class named in the error and generate a migration.
-   Treat the tables of concrete-table inheritance as separate when validating `exclude` and in `fetch_activity()`. A concrete class whose own `exclude` names a column that only its parent's table has now raises `ImproperlyConfigured` at startup.
-   Do not fail ORM updates of a concrete-table subclass with `NotImplementedError`. This happened with `ConcreteBase`, and when the parent has columns that the subclass does not have.
-   Do not turn auditing back on when `init_app()` is called for another application after `pg_audit_enabled = False`.
-   Load the `__audit__` column group through `with_polymorphic()` without an `AttributeError`. `__audit_rowkey__` is now computed from the model's primary key, so it no longer matches the stored `row_key` if the table's primary key has more columns than the model declares.
-   Add `op.reorder_pga_row_keys()`, an Alembic operation that converts composite `row_key` values written before 1.3.0, so that `fetch_activity()` finds them, or converts them back. It recognizes rows that are already converted, and leaves rows alone, with a warning, whose recorded key values match neither order. If you applied the 1.3.0 migration and audit tables with composite primary keys, see [Composite primary keys](https://github.com/higamigu/flask-postgresql-audit/blob/main/README.md#composite-primary-keys).
-   Convert these `row_key` values automatically in newly generated migrations from versions before 1.3.0, and convert them back on downgrade. Writes to audited tables wait while the migration converts them. Databases that already use 1.3.0 get no new migration.

## 1.3.0 (2026-12-22)

-   **Upgrade note:** Composite primary-key `row_key` values are sorted by database column name in `get_pk_values()` and `fetch_activity(instance)` lookups instead of using physical or model column order, so mismatched key column order no longer misses activity or returns another record's history. Existing composite-key activity rows keep their old `row_key` order; regenerate and apply migrations to update `get_pk_values()` and reorder historical rows if needed.
-   Declare `sqlalchemy>=2.0.45` as a direct dependency and raise the `psycopg[binary]` minimum to `>=3.2.1`, so the supported SQLAlchemy minimum includes the late-model support added in 1.3.0. Add CI coverage for the lowest declared dependency versions and the latest SQLAlchemy 2.0.x release.
-   Harden the `SECURITY DEFINER` audit trigger: set `create_activity()`'s `search_path` to `pg_catalog, pg_temp`, schema-qualify `pg_catalog.pg_index` / `pg_catalog.pg_attribute` in `get_pk_values()`, and revoke `PUBLIC` `EXECUTE` on `create_activity()` in generated migrations so only the function owner can attach it as a trigger. Regenerate and apply migrations to update deployed functions and privileges.
-   Order generated migration operations by dependency across upgrades and downgrades: drop audit triggers before tables, create or replace audit functions and triggers after tables, only reorder `flask_postgresql_audit` entities and `PGTrigger`s, and stop dropping schemas with `CASCADE`. Migrations generated by earlier releases also stop cascading on downgrade; pass `cascade=True` to `op.drop_schema()` to opt in. Document `reorder_migration_ops` in the main README Usage section.
-   Render `XID8` in generated migrations as `flask_postgresql_audit.types.XID8()` with an explicit package import added through autogenerate's `render_item` hook even without `reorder_migration_ops`, keep the `postgresql.XID8` alias for previously generated migrations, and always resolve reflected `xid8` columns to the package type.
-   Preserve all `PGAggregate` options in `from_database()` (`COMBINEFUNC`, serialize/deserialize functions, `PARALLEL`, `FINALFUNC_MODIFY` including ordered-set/hypothetical defaults, moving-aggregate options, `HYPOTHETICAL` and ordered-set signatures) and quote argument types so definitions round-trip.
-   Make `PostgreSQLAudit.init_app()` idempotent per database: create the audit models, register entities/triggers and attach session listeners once, register the autogenerate comparator once per process, and unregister a replaced owner's entities, while binding `app.extensions["postgresql-audit"]` for every app.
-   Resolve audit column property schemas at compile time, and reject re-initializing an existing database with a different `schema_name`, `actor_cls` or `init_app()` keyword arguments so audit tables, triggers and entities cannot split across schemas.
-   Configure joined-table inherited audit column properties on each mapper without replacing inherited ORM attributes or emitting `SADeprecationWarning`.
-   Discover `Audit` models defined after `init_app()` (including single-table subclasses and non-public table schemas) and configure their schema metadata, deferred audit properties, triggers and Alembic entities automatically.
-   Quote schema and table identifiers and PostgreSQL array literals across templates, audit entities, schema DDL and revoke statements, and quote sequence names inside `nextval()`, so mixed-case, hyphenated and reserved schema names work. Schema names containing embedded double quotes or backslashes are rejected because alembic_utils cannot represent them safely.
-   Resolve the default PostgreSQL schema with `current_schema()` for models without an explicit table schema in audit metadata, trigger registration and `fetch_activity()` instead of assuming `public`. When `schema_name` is `None`, audit functions and tables use the default schema resolved at `init_app()` from the default engine's `search_path` (falling back to `public`); pass `default_schema="public"` (or set `schema_name="public"`) to keep the previous placement. Existing `public.*` audit functions are left untouched when the default schema changes; drop them manually if no longer needed.
-   Validate `PostgreSQLAudit` keyword arguments and reject unknown options with `TypeError`; `jsonb_subtract_verbose` remains the supported option.
-   Check `server_version_num` during `init_app()` and raise `ImproperlyConfigured` when the server is older than PostgreSQL 14. The check opens a database connection at `init_app()` (even with `default_schema=`) and is also repeated lazily on first audited write; it is skipped only if the database is unreachable at init, and the first-write repeat is skipped while Alembic is running.
-   Fail fast with an `ImproperlyConfigured` error when the first audited write finds `pga_transaction.native_transaction_id` is not `xid8` (for example an unmigrated `bigint` column), pointing to the upgrade instructions; the check is skipped while Alembic is running.
-   Expose `audit.is_enabled_for(session)` to report whether auditing is active for a specific session, reflecting both the context-wide `pg_audit_enabled` flag and per-session `disable()` blocks.
-   Treat `jsonb_subtract_verbose` by truthiness rather than key presence, so passing `False` leaves `jsonb_subtract()` and `jsonb_diff()` in their default mode instead of enabling FULL OUTER JOIN; pass `True` to keep verbose mode. Existing functions keep the FULL OUTER JOIN until you regenerate and apply migrations.
-   Make `fetch_activity()` compute row keys from instance identity so newly flushed, detached, expired and deleted instances work; append `schema_name`, `row_key` and `transaction_id` as additional columns at the end of its projection, and raise `TypeError` for strings, bytes, non-`Audit` models/instances, or invalid sequences.
-   Include inherited-table activity when `fetch_activity()` is called with a joined-table subclass model or instance, matching each table's row key and schema; base-class queries keep returning only the base table's activity.
-   Validate `__audit_args__` when registering audit triggers and checking modifications: reject unsupported keys, require `exclude` to be a non-string iterable of strings, and verify every excluded name is a database column on the audited model or an inherited table, raising `ImproperlyConfigured` instead of silently auditing sensitive columns. Column checks also run before autogenerate and audited ORM writes, with a note to regenerate migrations after fixing `exclude`.
-   Create `pga_transaction` rows for all Session writes, including raw DML executed through `session.execute()`, so actor and client address attribution are preserved; writes through Core connections or other database clients get a placeholder `pga_transaction` row from the audit trigger with `actor_id` and `client_addr` set to `NULL` instead of a `NULL` `transaction_id`. Regenerate and apply migrations to deploy the updated `create_activity()` trigger. Session transaction writes update placeholder rows and avoid duplicate current-transaction rows with `WHERE NOT EXISTS`, so the application role needs `UPDATE`, `INSERT` and `SELECT` on `pga_transaction` and its lookup columns. Session listeners skip non-PostgreSQL binds and binds other than the one containing `pga_transaction`; when `pga_transaction` is missing on PostgreSQL, one warning is logged and the Session transaction insert is skipped instead of failing on the missing table.
-   Preserve transaction attribution for database-level `ON DELETE CASCADE` and `SET NULL` changes on audited child tables of non-audited parents, using Session transaction rows for ORM deletes and placeholder rows for Core/database-client deletes; Core/database-client cascades require the regenerated `create_activity()` migration.
-   Replace the unique constraint on `pga_transaction.native_transaction_id` with a non-unique index and insert/upgrade only the current transaction's row using `WHERE NOT EXISTS`, so reused transaction IDs from restored dumps no longer collide or drop actors. Regenerate and apply migrations to swap the constraint for the index.
-   Match the current transaction in `create_activity()` using `NOW() AT TIME ZONE 'UTC'` (the transaction start) instead of a one-day window, fixing session `TimeZone` dependence and preserving attribution in long transactions. Regenerate and apply migrations to update the trigger function.
-   Make update `changed_data` shallow: store the full new value of every changed top-level column, including JSONB values with removed nested keys, while keeping `jsonb_subtract()` and `jsonb_diff()` as recursive query helpers. `jsonb_subtract_verbose` no longer affects stored `changed_data`; compare with `old_data` or use `jsonb_diff()` to find removed nested keys. Regenerate and apply migrations to update `create_activity()`.
-   Correlate UPDATE trigger old and new transition-table rows by primary key instead of unordered `row_number()`, so multi-row updates match `old_data`, `changed_data`, and `row_key` correctly; primary-key updates record a `delete` for the old row and an `insert` for the new row. Tables without a primary key record each updated row as a delete/insert pair, including no-op or excluded-only updates. Regenerate and apply migrations to update `create_activity()`.
-   Mark `get_table_relid()` as `STABLE` so the planner can cache and inline deferred audit column lookups. Regenerate and apply migrations to update the audit function.
-   Configure `DocumentStaging` revision columns and foreign keys from a global mapper instrumentation listener so SQLAlchemy 2.0 `DeclarativeBase` and `SQLAlchemy(model_class=Base)` models work.
-   Fix `DocumentStaging` unflushed transitions, self-referential FK ambiguity and naive UTC timestamp handling: guard missing `docstatus` defaults in `bump()`/`revise()`/`delete()`, disambiguate `foreign_keys` and `back_populates` on revision relationships, keep naive timestamp columns and write naive UTC from Python defaults/listener, and stamp created plus initial submitted/cancelled fields for non-DRAFT inserts; also fix annotations and remove unused `__unique_docstatus__`. Existing rows written with a non-UTC session `TimeZone` are not converted; new rows use naive UTC. Deleting an unflushed revision clears the parent revision link and cancels the parent without a session warning.
-   Deleting a revision re-stamps the parent document's `cancelled_by` and `cancelled_on` fields with the deletion actor and time.
-   Add the missing `from sqlalchemy import desc, select` import to the README usage example.
-   Add the PEP 561 `flask_postgresql_audit/py.typed` marker so downstream type checkers use the package's inline annotations.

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
