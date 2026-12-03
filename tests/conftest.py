"""Pytest configuration for the tests/ directory.

Test modules in this package import repo-root modules directly
(e.g. ``import server``, ``import csam_screening``, ``import fakes_common``).
pytest's rootdir-relative sys.path insertion does not guarantee both the
repo root and this directory are importable in every invocation style
(``pytest``, ``python -m pytest``, running a single test file directly,
different cwd), so we insert both explicitly and deterministically here.

This file intentionally contains no test-behavior logic -- it only fixes
up sys.path so existing bare imports keep resolving after test files were
moved from the repo root into tests/.
"""

import os
import sys

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_TESTS_DIR)

for _path in (_REPO_ROOT, _TESTS_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)
