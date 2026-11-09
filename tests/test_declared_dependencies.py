"""Every third-party package the server imports is declared in pyproject.toml.

`cryptography` — which encrypts every stored secret — was imported by
`server/crypto.py` but never declared: it arrived only because `mcp` depends on
`pyjwt[crypto]`. Had `mcp` dropped that, a fresh install would have had no
encryption library and the server could neither read nor write a secret. This
test makes the next such import fail here instead of in someone's install.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from importlib.metadata import packages_distributions
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared() -> set[str]:
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    return {_normalise(re.split(r"[\s<>=!~\[;]", dep, maxsplit=1)[0]) for dep in deps}


def _imported_top_levels() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in (ROOT / "server").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top in sys.stdlib_module_names or top == "server":
                    continue
                found.setdefault(top, set()).add(str(path.relative_to(ROOT)))
    return found


def test_every_imported_package_is_declared():
    declared = _declared()
    distributions = packages_distributions()
    undeclared: dict[str, list[str]] = {}
    for top, files in _imported_top_levels().items():
        dists = distributions.get(top)
        assert dists, f"{top} is imported by {sorted(files)} but is not installed"
        if not any(_normalise(d) in declared for d in dists):
            undeclared[f"{top} (from {', '.join(dists)})"] = sorted(files)
    assert not undeclared, (
        "imported but not declared in pyproject.toml [project].dependencies: "
        f"{undeclared}"
    )


def test_the_encryption_library_is_declared():
    """The one this test exists for, named so a regression reads plainly."""
    assert "cryptography" in _declared()
