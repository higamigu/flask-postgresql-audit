from pathlib import Path

import pytest

import flask_postgresql_audit


@pytest.fixture(autouse=True)
def join_transaction_mode():
    yield


def test_py_typed_marker_is_installed():
    package_dir = Path(flask_postgresql_audit.__file__).parent
    assert (package_dir / "py.typed").is_file()
