"""Index of every citable id in data/: when it became available, which record it belongs to,
its text, and edits/deletions. Used by the scorers (time-leak and deletion checks).

Canonical definitions now live in `src.domain.records`; this module re-exports them
for backward compatibility with standalone evaluation harness scripts.
"""

import sys
from pathlib import Path

_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from src.domain.records import LOCAL_TZ, Unit, _dt, context, load, visible  # noqa: E402

__all__ = ["LOCAL_TZ", "Unit", "_dt", "context", "load", "visible"]
