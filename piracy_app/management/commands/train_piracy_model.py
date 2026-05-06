# piracy_app/management/commands/train_piracy_model.py
from django.core.management.base import BaseCommand, CommandError
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import train_test_split
import joblib
import numpy as np

from piracy_app.models import MatchResult
from piracy_app.services import FEATURE_ORDER, model_artifact_path


class Command(BaseCommand):
    help = "Train a modality-specific piracy classifier from admin-reviewed MatchResult rows."

    def add_arguments(self, parser):
        parser.add_argument("--modality", required=True, choices=list(FEATURE_ORDER.keys()))
        parser.add_argument("--min-samples", type=int, default=10)

    def handle(self, *args, **options):
        modality = options["modality"]
        min_samples = options["min_samples"]

        qs = (
            MatchResult.objects
            .select_related("asset")
            .filter(asset__modality=modality, admin_label__isnull=False)
        )

        if qs.count() < min_samples:
            raise CommandError(
                f"Need at least {min_samples} reviewed rows for modality '{modality}'. Current: {qs.count()}"
            )

        feature_order = FEATURE_ORDER[modality]
        X, y = [], []

        for row in qs:
            X.append([float(row.features.get(name, 0.0)) for name in feature_order])
            y.append(1 if row.admin_label else 0)

        if len(set(y)) < 2:
            raise CommandError("You need both positive and negative reviewed rows.")

        X = np.asarray(X, dtype=np.float32)
        y = np.asarray(y, dtype=np.int32)

        if len(y) >= 20:
            X_train, X_test, y_train, y_test = train_test_split(
                X, y, test_size=0.25, random_state=42, stratify=y
            )
            model = LogisticRegression(max_iter=1000, class_weight="balanced")
            model.fit(X_train, y_train)
            probs = model.predict_proba(X_test)[:, 1]
            auc = roc_auc_score(y_test, probs)
        else:
            model = LogisticRegression(max_iter=1000, class_weight="balanced")
            model.fit(X, y)
            probs = model.predict_proba(X)[:, 1]
            auc = roc_auc_score(y, probs)

        artifact = {
            "model": model,
            "feature_order": feature_order,
            "modality": modality,
            "auc": float(auc),
            "samples": int(len(y)),
        }
        path = model_artifact_path(modality)
        joblib.dump(artifact, path)

        self.stdout.write(self.style.SUCCESS(
            f"Saved model to {path} | modality={modality} | samples={len(y)} | roc_auc={auc:.4f}"
        ))
