"""Compare the embedding model's vectors with the reference ones next to this file.

``reference.json`` was computed with the model as the existing stores were built:
sentence-transformers on PyTorch. ``test_local_models.py`` uses this, and CI runs it
inside the Docker image, where there is no pytest:

    python check_reference.py
"""

import json
import sys
from pathlib import Path

import numpy as np

from sme_chatbot.local_models import get_embedder

LIMIT = 1e-5


def largest_difference() -> float:
    rows = json.loads(Path(__file__).with_name("reference.json").read_text(encoding="utf-8"))["texts"]
    vectors = get_embedder().encode([row["text"] for row in rows])
    return float(np.abs(vectors - np.array([row["vector"] for row in rows])).max())


if __name__ == "__main__":
    difference = largest_difference()
    print(f"largest difference from the reference vectors: {difference:.1e} (limit {LIMIT:.0e})")
    sys.exit(difference >= LIMIT)
