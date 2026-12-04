"""Test setup for the backend.

- backend/ goes on sys.path: modules import each other as ``models``,
  ``task_models``, ``services.*``.
- ``services/task_manager.py`` builds a global ``TaskManager()`` at import time,
  which creates ``data/`` in the current directory and loads ``data/tasks.json``.
  It is imported here from inside a throwaway directory so the tests never touch
  a real task store.
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_cwd = os.getcwd()
os.chdir(tempfile.mkdtemp(prefix="ares-tests-"))
try:
    import services.task_manager  # noqa: F401,E402
finally:
    os.chdir(_cwd)
