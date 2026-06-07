"""Pytest configuration.

Placing a ``conftest.py`` at the project root ensures the root directory is
added to ``sys.path`` so tests can ``import bot`` regardless of the working
directory pytest is invoked from.
"""

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
