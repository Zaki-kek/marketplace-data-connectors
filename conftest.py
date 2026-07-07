"""Pytest bootstrap: put the repo root on sys.path so `import connectors`
works regardless of the directory pytest is launched from."""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
