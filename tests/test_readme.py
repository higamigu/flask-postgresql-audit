"""Check that the Python snippets in README.md can be followed as written."""

import ast
import configparser
import importlib
import importlib.util
import re
import subprocess
import sys

import pytest

from tests.utils import REPO_ROOT

FENCED_BLOCK = re.compile(r"^``` ?(\w+)\n(.*?)^```$", re.DOTALL | re.MULTILINE)

# Names a snippet may use without defining them, because the surrounding text
# says where they come from.
PROVIDED_NAMES = {
    # Alembic's env.py
    "connection",
    "context",
    "current_app",
    "process_revision_directives",
    "target_metadata",
    # "several instances" in the fetch_activity() example
    "article1",
    "article2",
}

# Not importable here: the reader's own app.py from the Usage section, and
# packages used by examples that are not dependencies of this package.
UNAVAILABLE_MODULES = {"app", "flask_jwt_extended", "flask_login", "flask_migrate"}


@pytest.fixture(autouse=True)
def join_transaction_mode():
    yield


def readme_blocks(language: str) -> list[str]:
    readme = (REPO_ROOT / "README.md").read_text()
    return [body for lang, body in FENCED_BLOCK.findall(readme) if lang == language]


def undefined_names(blocks: list[str]) -> list[str]:
    """Return undefined names when the blocks are read from top to bottom."""
    source = "\n".join([*(f"{name} = ..." for name in PROVIDED_NAMES), *blocks])
    result = subprocess.run(
        [
            *(sys.executable, "-m", "ruff", "check", "--isolated", "--quiet"),
            *("--select", "F821", "--output-format", "concise"),
            *("--stdin-filename", "readme.py", "-"),
        ],
        input=source,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode in (0, 1), result.stderr
    return re.findall(r"F821 Undefined name `(\w+)`", result.stdout)


def broken_imports(blocks: list[str]) -> list[str]:
    broken = []
    for node in ast.walk(ast.parse("\n".join(blocks))):
        if isinstance(node, ast.Import):
            wanted = [(alias.name, None) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            wanted = [(node.module or "", alias.name) for alias in node.names]
        else:
            continue
        for module, name in wanted:
            if module.split(".")[0] in UNAVAILABLE_MODULES:
                continue
            try:
                imported = importlib.import_module(module)
            except ImportError:
                broken.append(module)
                continue
            if name is not None and not hasattr(imported, name):
                broken.append(f"{module}.{name}")
    return broken


needs_ruff = pytest.mark.skipif(
    importlib.util.find_spec("ruff") is None, reason="ruff is not installed"
)


@needs_ruff
def test_undefined_names_reports_a_missing_import():
    assert undefined_names(["stmt = select(1)"]) == ["select"]
    assert undefined_names(["from sqlalchemy import select", "select(1)"]) == []
    # An import that only appears later does not help the reader.
    assert undefined_names(["select(1)\n\n\ndef f():\n    pass"]) == ["select"]


def test_broken_imports_reports_missing_modules_and_names():
    assert broken_imports(["import flask_postgresql_audit.nope"]) == [
        "flask_postgresql_audit.nope"
    ]
    assert broken_imports(["from flask_postgresql_audit import Nope"]) == [
        "flask_postgresql_audit.Nope"
    ]


def test_readme_has_python_snippets():
    assert len(readme_blocks("python")) > 10


@pytest.mark.parametrize("block", readme_blocks("python"))
def test_readme_python_snippet_is_valid_syntax(block):
    ast.parse(block)


@needs_ruff
def test_readme_python_snippets_define_or_import_every_name():
    assert undefined_names(readme_blocks("python")) == []


def test_readme_python_imports_resolve():
    assert broken_imports(readme_blocks("python")) == []


def test_readme_logging_config_names_match_their_sections():
    parser = configparser.ConfigParser()
    parser.read_string("\n".join(readme_blocks("ini")))
    keys = [key.strip() for key in parser["loggers"]["keys"].split(",")]

    assert keys[-1] == "pg_audit"
    assert parser["logger_pg_audit"]["qualname"] == "pg_audit"
