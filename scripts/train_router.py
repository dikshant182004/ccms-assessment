"""Train / retrain the e-filing routing service models (thin wrapper).

    python scripts/train_router.py          # rewrites routing_service/artifacts/
"""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from routing_service.train import main  # noqa: E402

if __name__ == "__main__":
    main()
