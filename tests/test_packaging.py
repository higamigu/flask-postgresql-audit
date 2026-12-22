from pathlib import Path

import flask_postgresql_audit


def test_py_typed_marker_is_installed():
    package_dir = Path(flask_postgresql_audit.__file__).parent
    assert (package_dir / "py.typed").is_file()
