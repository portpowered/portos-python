"""The README's "Testing your integration" snippet is tests/test_readme_example.py, verbatim."""

from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_readme_testing_snippet_is_the_real_test() -> None:
    snippet = (ROOT / "tests" / "test_readme_example.py").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "```python\n" + snippet + "```" in readme, "copy tests/test_readme_example.py into the README unchanged"
