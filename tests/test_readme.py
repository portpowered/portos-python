"""The README's "Testing your integration" snippet is tests/test_readme_example.py, verbatim."""

from __future__ import annotations

import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_readme_testing_snippet_is_the_real_test() -> None:
    snippet = (ROOT / "tests" / "test_readme_example.py").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "```python\n" + snippet + "```" in readme, "copy tests/test_readme_example.py into the README unchanged"


def test_readme_dpop_snippet_type_checks_under_mypy_strict(tmp_path: pathlib.Path) -> None:
    mypy_api = pytest.importorskip("mypy.api")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", readme, re.S)
    snippet = next(b for b in blocks if "dpop.private_pem()" in b)
    prelude = (
        "from typing import Any\n"
        "refresh_token: str = ''\nclient_id: str = ''\n"
        "def save(tokens: Any) -> None: ...\n"
    )
    target = tmp_path / "snippet.py"
    target.write_text(prelude + snippet, encoding="utf-8")
    out, err, status = mypy_api.run(
        ["--strict", "--python-version", "3.10", "--cache-dir", str(tmp_path / "cache"), str(target)]
    )
    assert status == 0, out + err
