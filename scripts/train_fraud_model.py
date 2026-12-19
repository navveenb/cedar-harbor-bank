"""Train fraud-lr-v1 on SYNTHETIC data and write app/ai/fraud_model_v1.json (Part 20).

    python3 -m scripts.train_fraud_model            # train, evaluate, write the file
    python3 -m scripts.train_fraud_model --check    # train and compare with the file

Seeded, so the same code always produces the same model: a model is an
artefact with a version, like a build, and --check proves the file in the
repo is the one this code makes. Takes a few seconds (plain Python).
"""

from __future__ import annotations

import json
import sys

from app.ai.fraud import FEATURES, MODEL_FILE
from app.ai.fraud_training import train_and_evaluate


def main() -> int:
    model = train_and_evaluate()
    print(f"{model['version']}: {model['training']['data']}")
    print(f"holdout AUC {model['training']['holdout_auc']} (1.0 is perfect, 0.5 is a coin toss)")
    for name, weight in zip(FEATURES, model["weights"]):
        print(f"  {name:<22}{weight:+.3f}")
    if "--check" in sys.argv:
        same = json.loads(MODEL_FILE.read_text()) == model
        print("model file matches this code" if same else "model file DIFFERS from this code")
        return 0 if same else 1
    MODEL_FILE.write_text(json.dumps(model, indent=2) + "\n")
    print(f"wrote {MODEL_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
