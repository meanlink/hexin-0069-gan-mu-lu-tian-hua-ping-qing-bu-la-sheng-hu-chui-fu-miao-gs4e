"""Monotone histogram gradient boosting for the two simulated physical axes."""
from sklearn.ensemble import HistGradientBoostingRegressor

from core.errors import DomainError

MODEL_SEED = 623
MODEL_PARAMS = dict(
    monotonic_cst=[1, 1], max_iter=125, max_leaf_nodes=13, min_samples_leaf=6,
    random_state=MODEL_SEED,
)


def fit_model(training):
    """Fit the shared monotone model once.

    The two-span shared-middle search must call this a single time and score
    both spans (and every candidate middle position) with the same estimator;
    fitting per span or per candidate would let the shared buckle be resolved
    twice with two different models.
    """
    if len(training) < 24:
        raise DomainError(409, "At least 24 synthetic sag observations are needed")
    features = [[r["span_cm"], r["fabric_g"]] for r in training]
    target = [float(r["droop_mm"]) for r in training]
    model = HistGradientBoostingRegressor(**MODEL_PARAMS)
    model.fit(features, target)
    return model


def within_envelope(training, span_cm, fabric_g):
    features = [[r["span_cm"], r["fabric_g"]] for r in training]
    return (
        min(row[0] for row in features) <= span_cm <= max(row[0] for row in features)
        and min(row[1] for row in features) <= fabric_g <= max(row[1] for row in features)
    )


def predict(model, span_cm, fabric_g):
    return round(float(model.predict([[span_cm, fabric_g]])[0]), 4)


def estimate(training, span_cm, fabric_g):
    if not within_envelope(training, span_cm, fabric_g):
        raise DomainError(409, "Current span or textile weight exceeds the measured training envelope")
    model = fit_model(training)
    weights = sorted({max(50, fabric_g - 20), fabric_g, min(180, fabric_g + 20)})
    predictions = [{"fabric_g": weight, "predicted_mm": predict(model, span_cm, weight)}
                   for weight in weights]
    expected = next(r["predicted_mm"] for r in predictions if r["fabric_g"] == fabric_g)
    return expected, predictions
