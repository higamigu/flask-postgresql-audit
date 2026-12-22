"""Check that the Python snippets in README.md can be followed as written."""

import ast
import configparser
import importlib
import importlib.util
import re
import subprocess
import sys
import textwrap

import pytest

from tests.utils import REPO_ROOT

FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*(.*?)\s*$")
# Any other info string fails, so that no Python snippet is skipped unnoticed.
LANGUAGES = {"", "ini", "python", "sql"}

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


def fenced_blocks(markdown: str) -> list[tuple[str, str]]:
    """Return the language and the dedented body of every fenced block."""
    blocks = []
    fence = None
    language, body = "", []
    for line in markdown.splitlines():
        match = FENCE.match(line)
        if fence is None:
            # A fence in a quote or on the line of a list marker.
            assert match or not re.search(r"`{3}|~{3}", line), (
                f"unsupported code block position: {line!r}"
            )
            if match is not None:
                fence, language = match.groups()
                assert language in LANGUAGES, f"unknown code block style: {line!r}"
                body = []
        elif match is not None and match[1].startswith(fence) and not match[2]:
            blocks.append((language, textwrap.dedent("\n".join(body)) + "\n"))
            fence = None
        else:
            body.append(line)
    assert fence is None, "the last code block is not closed"
    return blocks


def readme_blocks(language: str) -> list[str]:
    readme = (REPO_ROOT / "README.md").read_text()
    return [body for lang, body in fenced_blocks(readme) if lang == language]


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
            if name in (None, "*") or hasattr(imported, name):
                continue
            try:
                importlib.import_module(f"{module}.{name}")
            except ImportError:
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


def test_broken_imports_accepts_submodules_and_star_imports():
    assert broken_imports(["from sqlalchemy.ext import mutable"]) == []
    assert broken_imports(["from flask_postgresql_audit.base import *"]) == []


@pytest.mark.parametrize(
    "markdown",
    [
        "```python\nx = 1\n```",
        "``` python \nx = 1\n```",
        "~~~python\nx = 1\n~~~",
        "````python\nx = 1\n````",
        "1.  Item\n\n    ```python\n    x = 1\n    ```",
    ],
)
def test_fenced_blocks_finds_every_fence_style(markdown):
    assert fenced_blocks(f"Text\n{markdown}\nText") == [("python", "x = 1\n")]


@pytest.mark.parametrize("info", ["py", "Python", "python3", 'python title="x"'])
def test_fenced_blocks_rejects_unknown_languages(info):
    with pytest.raises(AssertionError, match="unknown code block style"):
        fenced_blocks(f"```{info}\nx = 1\n```")


@pytest.mark.parametrize("line", ["> ```python", "- ```python", "1. ~~~python"])
def test_fenced_blocks_rejects_unsupported_positions(line):
    with pytest.raises(AssertionError, match="unsupported code block position"):
        fenced_blocks(f"{line}\n  x = 1\n  ```")


def test_fenced_blocks_rejects_an_unclosed_block():
    with pytest.raises(AssertionError, match="not closed"):
        fenced_blocks("```python\nx = 1")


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
