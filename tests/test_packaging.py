import importlib.util
import io
import tarfile
import zipfile
from pathlib import Path

import pytest

import flask_postgresql_audit
from tests.utils import REPO_ROOT


@pytest.fixture(autouse=True)
def join_transaction_mode():
    yield


def test_py_typed_marker_is_installed():
    package_dir = Path(flask_postgresql_audit.__file__).parent
    assert (package_dir / "py.typed").is_file()


def _load_check_dist():
    path = REPO_ROOT / "scripts" / "check_dist.py"
    if not path.exists():
        pytest.skip("scripts/ is not included in the sdist")
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("check_dist.py needs a git checkout")
    spec = importlib.util.spec_from_file_location("check_dist", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_dist(
    directory: Path,
    *,
    skip: tuple[str, ...] = (),
    typed: bool = True,
    add: tuple[str, ...] = (),
):
    check_dist = _load_check_dist()
    version = check_dist.package_version()
    files = {name: b"" for name in check_dist.package_files() if name not in skip}
    assert files
    metadata = f"Name: x\nVersion: {version}\nRequires-Python: >=3.11\n"
    if typed:
        metadata += "Classifier: Typing :: Typed\n"

    with zipfile.ZipFile(directory / "x.whl", "w") as wheel:
        for name, body in files.items():
            wheel.writestr(name, body)
        wheel.writestr("x.dist-info/METADATA", metadata)

    extra = {
        name: metadata.encode()
        for name in check_dist.REQUIRED_SDIST_FILES
        if name not in skip
    } | {name: b"" for name in add}
    with tarfile.open(directory / "x.tar.gz", "w:gz") as sdist:
        for name, body in (files | extra).items():
            info = tarfile.TarInfo(f"x-1/{name}")
            info.size = len(body)
            sdist.addfile(info, io.BytesIO(body))
    return check_dist.check_dist(directory)


def test_check_dist_accepts_complete_distributions(tmp_path):
    assert _build_dist(tmp_path) == []


def test_check_dist_reports_missing_files(tmp_path):
    marker = "flask_postgresql_audit/py.typed"
    template = "flask_postgresql_audit/templates/create_activity.sql"

    assert _build_dist(tmp_path, skip=(marker, template, "CHANGES.md")) == [
        f"wheel is missing {marker}",
        f"wheel is missing {template}",
        "sdist is missing CHANGES.md",
        f"sdist is missing {marker}",
        f"sdist is missing {template}",
    ]


def test_check_dist_reports_unexpected_sdist_files(tmp_path):
    expected = ("pyproject.toml", ".gitignore", "tests/conftest.py")
    stray = ("scripts/check_dist.py", "tests/local_credentials.json")

    assert _build_dist(tmp_path, add=expected + stray) == [
        f"sdist has unexpected {name}" for name in stray
    ]


def test_check_dist_reports_missing_typed_classifier(tmp_path):
    assert _build_dist(tmp_path, typed=False) == [
        "wheel metadata has no classifier 'Typing :: Typed'",
        "sdist metadata has no classifier 'Typing :: Typed'",
    ]


def test_check_dist_requires_one_wheel_and_one_sdist(tmp_path):
    assert "found 0 and 0" in _load_check_dist().check_dist(tmp_path)[0]
