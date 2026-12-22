import re
import typing as t

import sqlalchemy as sa
from alembic_utils.exceptions import SQLParseFailure
from alembic_utils.replaceable_entity import ReplaceableEntity
from alembic_utils.statement import strip_terminating_semicolon
from sqlalchemy.orm import Session

T = t.TypeVar("T", bound="ReplaceableEntity")


_IDENTIFIER = r'"(?:[^"]|"")+"|[^\s".(]+'
_CREATE_AGGREGATE = re.compile(
    rf"\s*CREATE\s+(?:OR\s+REPLACE\s+)?AGGREGATE\s+"
    rf"(?P<schema>{_IDENTIFIER})\.(?P<name>{_IDENTIFIER})\s*\(",
    re.IGNORECASE,
)


def _closing_parenthesis(sql: str, start: int) -> int:
    """Return the position after the parenthesis closing the one at ``start``."""
    depth = 0
    # Parentheses inside quoted identifiers are skipped.
    for match in re.compile(r'"[^"]*"|[()]').finditer(sql, start):
        depth += {"(": 1, ")": -1}.get(match[0], 0)
        if depth == 0:
            return match.end()
    return len(sql)


def _preserve_argument_quotes(signature: str) -> str:
    """Keep type quotes in arguments while unquoting the aggregate name."""
    name, separator, arguments = signature.partition("(")
    if not separator:
        return signature.replace('"', "")
    cleaned_name = name.replace('"', "")
    return f"{cleaned_name}({arguments}"


class PGAggregate(ReplaceableEntity):
    def __init__(self, schema: str, signature: str, definition: str):
        clean_signature = " ".join(signature.split()).strip()
        super().__init__(schema, signature, definition)
        self.signature = _preserve_argument_quotes(clean_signature)
        self.definition: str = strip_terminating_semicolon(definition)

    @property
    def type_(self):
        return "aggregate"

    @property
    def literal_signature(self):
        name, remainder = self.signature.split("(", 1)
        return '"' + name.strip() + '"(' + remainder

    @classmethod
    def from_sql(cls, sql: str) -> "PGAggregate":
        match = _CREATE_AGGREGATE.match(sql)
        if match is not None:
            arguments_end = _closing_parenthesis(sql, match.end() - 1)
            definition = strip_terminating_semicolon(sql[arguments_end:])
            if definition.startswith("(") and definition.endswith(")"):
                arguments = sql[match.end() - 1 : arguments_end]
                return cls(
                    schema=match["schema"],
                    signature=match["name"] + arguments,
                    definition=definition,
                )
        raise SQLParseFailure(f'Failed to parse SQL into PGAggregate """{sql}"""')

    def to_sql_statement_create(self, *, replace: bool = False):
        return sa.text(
            f"{'CREATE OR REPLACE' if replace else 'CREATE'} AGGREGATE "
            f"{self.literal_schema}.{self.literal_signature} {self.definition}"
        )

    def to_sql_statement_create_or_replace(self):
        yield self.to_sql_statement_create(replace=True)

    def to_sql_statement_drop(self, cascade=False):
        return sa.text(
            f"DROP AGGREGATE {self.literal_schema}.{self.literal_signature}"
            + (" CASCADE" if cascade else "")
        )

    @classmethod
    def from_database(cls, sess: Session, schema: str = "%") -> "list[PGAggregate]":
        PG_GTE_11 = """
            and p.prokind = 'a'
        """

        # NOTE: not tested
        # PG_LT_11 = """
        #     and p.proisagg
        #     and not p.proiswindow
        # """

        # Retrieve the postgres server version e.g. 90603 for 9.6.3 or 120003 for 12.3
        pg_version_str = sess.execute(sa.text("show server_version_num")).scalar_one()
        pg_version = int(pg_version_str)

        sql = sa.text(
            """
            WITH extension_functions AS (
                SELECT objid AS extension_function_oid, classid
                FROM pg_depend
                WHERE deptype='e' -- depends on an extension
                    AND classid = 'pg_proc'::regclass -- is a proc/function
            )

            SELECT  n.nspname AS function_schema
                ,   p.proname AS function_name
                ,   pg_get_function_arguments(p.oid) AS function_arguments
                ,   concat(
                        'CREATE AGGREGATE '
                        , format(
                            '%I.%I(%s)'
                            , n.nspname
                            , p.proname
                            , pg_get_function_arguments(p.oid)
                        )
                        , ' (SFUNC = ', r.aggtransfn::regproc::text
                        , ', STYPE = ', r.aggtranstype::regtype::text
                        , CASE WHEN r.aggtransspace <> 0
                            THEN ', SSPACE = ' || r.aggtransspace ELSE '' END
                        , CASE WHEN r.aggfinalfn <> 0
                            THEN ', FINALFUNC = ' || r.aggfinalfn::regproc::text ELSE '' END
                        , CASE WHEN r.aggfinalextra
                            THEN ', FINALFUNC_EXTRA' ELSE '' END
                        , CASE WHEN r.aggfinalfn <> 0
                            AND r.aggfinalmodify <> CASE WHEN r.aggkind = 'n' THEN 'r' ELSE 'w' END
                            THEN ', FINALFUNC_MODIFY = ' ||
                                CASE r.aggfinalmodify
                                    WHEN 's' THEN 'SHAREABLE'
                                    WHEN 'w' THEN 'READ_WRITE'
                                    ELSE 'READ_ONLY'
                                END
                            ELSE '' END
                        , CASE WHEN r.aggcombinefn <> 0
                            THEN ', COMBINEFUNC = ' || r.aggcombinefn::regproc::text ELSE '' END
                        , CASE WHEN r.aggserialfn <> 0
                            THEN ', SERIALFUNC = ' || r.aggserialfn::regproc::text ELSE '' END
                        , CASE WHEN r.aggdeserialfn <> 0
                            THEN ', DESERIALFUNC = ' || r.aggdeserialfn::regproc::text ELSE '' END
                        , CASE WHEN r.agginitval IS NOT NULL
                            THEN ', INITCOND = ' || quote_literal(r.agginitval) ELSE '' END
                        , CASE WHEN r.aggmtransfn <> 0
                            THEN ', MSFUNC = ' || r.aggmtransfn::regproc::text ELSE '' END
                        , CASE WHEN r.aggminvtransfn <> 0
                            THEN ', MINVFUNC = ' || r.aggminvtransfn::regproc::text ELSE '' END
                        , CASE WHEN r.aggmtranstype <> 0
                            THEN ', MSTYPE = ' || r.aggmtranstype::regtype::text ELSE '' END
                        , CASE WHEN r.aggmtransspace <> 0
                            THEN ', MSSPACE = ' || r.aggmtransspace ELSE '' END
                        , CASE WHEN r.aggmfinalfn <> 0
                            THEN ', MFINALFUNC = ' || r.aggmfinalfn::regproc::text ELSE '' END
                        , CASE WHEN r.aggmfinalextra
                            THEN ', MFINALFUNC_EXTRA' ELSE '' END
                        , CASE WHEN r.aggmfinalfn <> 0 AND r.aggmfinalmodify <> 'r'
                            THEN ', MFINALFUNC_MODIFY = ' ||
                                CASE r.aggmfinalmodify
                                    WHEN 's' THEN 'SHAREABLE'
                                    WHEN 'w' THEN 'READ_WRITE'
                                    ELSE 'READ_ONLY'
                                END
                            ELSE '' END
                        , CASE WHEN r.aggminitval IS NOT NULL
                            THEN ', MINITCOND = ' || quote_literal(r.aggminitval) ELSE '' END
                        , CASE WHEN r.aggsortop <> 0
                            THEN ', SORTOP = OPERATOR(' ||
                                (
                                    SELECT format('%I.%s', opn.nspname, o.oprname)
                                    FROM pg_operator o
                                    JOIN pg_namespace opn ON opn.oid = o.oprnamespace
                                    WHERE o.oid = r.aggsortop
                                ) || ')'
                            ELSE '' END
                        , CASE p.proparallel
                            WHEN 's' THEN ', PARALLEL = SAFE'
                            WHEN 'r' THEN ', PARALLEL = RESTRICTED'
                            ELSE '' END
                        , CASE WHEN r.aggkind = 'h'
                            THEN ', HYPOTHETICAL' ELSE '' END
                        , ')'
                    ) AS create_statement
                ,   t.typname AS return_type
                ,   l.lanname AS function_language
            FROM pg_aggregate r
                LEFT JOIN pg_proc p ON p.oid = aggfnoid
                LEFT JOIN pg_namespace n ON p.pronamespace = n.oid
                LEFT JOIN pg_language l ON p.prolang = l.oid
                LEFT JOIN pg_type t ON t.oid = p.prorettype
                LEFT JOIN extension_functions ef ON p.oid = ef.extension_function_oid
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') 
                AND ef.extension_function_oid IS NULL -- Filter out functions from extensions
                AND n.nspname = :schema
            """
            + (PG_GTE_11 if pg_version >= 110000 else "")
        ).bindparams(schema=schema)

        rows = sess.execute(sql)
        db_aggregates = [cls.from_sql(x[3]) for x in rows]

        for agg in db_aggregates:
            assert agg is not None

        return db_aggregates
