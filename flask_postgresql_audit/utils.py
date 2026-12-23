import os
import re
import string

from sqlalchemy.dialects.postgresql import dialect as _postgresql_dialect

ROOT_PATH = os.path.dirname(os.path.abspath(__file__))
_QUOTED_IDENTIFIER = r'"(?:[^"]|"")+"'
_IDENTIFIER = rf"(?:{_QUOTED_IDENTIFIER}|[A-Za-z0-9_$]+)"
_QUALIFIED_IDENTIFIER = rf"{_IDENTIFIER}(?:\.{_IDENTIFIER})*"

SQL_DEFINITION_PATTERN = re.compile(
    rf"""
    # Group 'type': Capture the start statement (e.g., CREATE FUNCTION)
    ^\s*(?P<type>CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE|TRIGGER))
    # Group 'signature': Capture the qualified name and optional arguments
    \s+(?P<signature>{_QUALIFIED_IDENTIFIER}\s*(?:\([^;]*?\))?)
    # Group 'definition': The entire body of the definition.
    (?P<definition>[\s\S]*)
    """,
    re.IGNORECASE | re.DOTALL | re.MULTILINE | re.VERBOSE,
)


def load_template(tmpl_name: str):
    with open(os.path.join(ROOT_PATH, f"templates/{tmpl_name}")) as f:
        s = f.read()
    # Keep dollar quotes, and the parameters of EXECUTE.
    return string.Template(re.sub(r"\$\$|\$(?=\d)", lambda match: match[0] * 2, s))


def parse_template(tmpl_name: str, **context):
    sql = load_template(tmpl_name).substitute(**context).strip()
    res = SQL_DEFINITION_PATTERN.search(sql)
    if not res:
        return {}
    return {k: v.strip() for k, v in res.groupdict().items()}


_identifier_preparer = _postgresql_dialect().identifier_preparer


def quote_identifier(name: str, *, schema: bool = False) -> str:
    """Quote a PostgreSQL identifier when required by its spelling."""
    if schema:
        return _identifier_preparer.quote_schema(name)
    return _identifier_preparer.quote(name)


def quote_sql_literal(value: str) -> str:
    """Return a single-quoted PostgreSQL string literal."""
    return "'" + value.replace("'", "''") + "'"


def postgres_array_literal(values) -> str:
    """Encode a list of strings as a PostgreSQL text[] literal."""
    elements = []
    for value in values:
        needs_quotes = (
            not value
            or value.lower() == "null"
            or re.search(r"""[\s,"\\{}']""", value) is not None
        )
        if needs_quotes:
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            elements.append(f'"{escaped}"')
        else:
            elements.append(value)
    return quote_sql_literal("{" + ",".join(elements) + "}")
