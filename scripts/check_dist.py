#!/usr/bin/env python3
"""Check the contents and metadata of a built wheel and sdist.

Usage:
    uv build --out-dir dist
    python scripts/check_dist.py dist
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tarfile
import zipfile
from email.parser import Parser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "flask_postgresql_audit"
REQUIRED_CLASSIFIERS = ("Typing :: Typed",)
REQUIRED_SDIST_FILES = ("CHANGES.md", "LICENSE", "PKG-INFO", "README.md")
# Files the build backend always adds.
OPTIONAL_SDIST_FILES = (".gitignore", "pyproject.toml")


def tracked_files(directory: str, root: Path = ROOT) -> set[str]:
    """List files known to git, so that stray local files count as unexpected."""
    result = subprocess.run(
        ["git", "-C", root, "ls-files", "-z", "--", directory],
        capture_output=True,
        text=True,
        check=True,
    )
    return set(result.stdout.split("\0")) - {""}


def package_files(root: Path = ROOT) -> set[str]:
    return tracked_files(PACKAGE, root)


def package_version(root: Path = ROOT) -> str:
    source = (root / PACKAGE / "__init__.py").read_text()
    match = re.search(r'^__version__ = "([^"]+)"$', source, re.MULTILINE)
    if match is None:
        raise ValueError("could not find __version__")
    return match.group(1)


def check_metadata(metadata: str, version: str) -> list[str]:
    parsed = Parser().parsestr(metadata)
    problems = [
        f"metadata has no classifier {classifier!r}"
        for classifier in REQUIRED_CLASSIFIERS
        if classifier not in parsed.get_all("Classifier", [])
    ]
    if parsed["Version"] != version:
        problems.append(f"metadata version is {parsed['Version']}, expected {version}")
    if not parsed["Requires-Python"]:
        problems.append("metadata has no Requires-Python")
    return problems


def check_wheel(path: Path, expected: set[str], version: str) -> list[str]:
    with zipfile.ZipFile(path) as wheel:
        names = {name for name in wheel.namelist() if not name.endswith("/")}
        metadata_name = next(
            (name for name in names if name.endswith(".dist-info/METADATA")), None
        )
        metadata = wheel.read(metadata_name).decode() if metadata_name else ""
    contents = {name for name in names if ".dist-info/" not in name}
    problems = [f"wheel is missing {name}" for name in sorted(expected - contents)]
    problems += [f"wheel has unexpected {name}" for name in sorted(contents - expected)]
    if not metadata_name:
        return [*problems, "wheel has no METADATA"]
    return problems + [f"wheel {p}" for p in check_metadata(metadata, version)]


def check_sdist(
    path: Path, expected: set[str], tests: set[str], version: str
) -> list[str]:
    with tarfile.open(path) as sdist:
        files = {
            member.name.partition("/")[2]: member
            for member in sdist.getmembers()
            if member.isfile()
        }
        metadata_member = files.get("PKG-INFO")
        extracted = sdist.extractfile(metadata_member) if metadata_member else None
        metadata = extracted.read().decode() if extracted else ""
    wanted = expected | set(REQUIRED_SDIST_FILES)
    allowed = wanted | tests | set(OPTIONAL_SDIST_FILES)
    problems = [f"sdist is missing {name}" for name in sorted(wanted - set(files))]
    problems += [
        f"sdist has unexpected {name}" for name in sorted(set(files) - allowed)
    ]
    if metadata:
        problems += [f"sdist {p}" for p in check_metadata(metadata, version)]
    return problems


def check_dist(directory: Path, root: Path = ROOT) -> list[str]:
    wheels = sorted(directory.glob("*.whl"))
    sdists = sorted(directory.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        found = f"found {len(wheels)} and {len(sdists)}"
        return [f"expected one wheel and one sdist in {directory}, {found}"]
    expected = package_files(root)
    version = package_version(root)
    return [
        *check_wheel(wheels[0], expected, version),
        *check_sdist(sdists[0], expected, tracked_files("tests", root), version),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("directory", type=Path, help="directory with the built files")
    problems = check_dist(parser.parse_args().directory)
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if not problems:
        print("Distribution contents and metadata are correct.")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
