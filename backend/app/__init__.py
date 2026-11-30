"""CCMS backend application package.

Importing ``app`` also puts the repository root on ``sys.path`` so the shared
routing rule module (``routing_service.respondent_rules``) is importable from
the backend - in Docker both packages live in the image, and locally this
keeps `python -m app.workers.scheduler` working from backend/.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
