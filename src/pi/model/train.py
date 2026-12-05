"""Models for the 60-day outperformance label (WP C3, architecture §11.1 and §14.1).

Pure functions over polars frames; no data access. Two model kinds:

- ``linear``: train-median imputation, StandardScaler, LogisticRegression(C=1).
- ``gbt``: sklearn HistGradientBoostingClassifier (depth 3, lr 0.05, 200 iterations).
  NaN features are handled natively.

Calibration is a time-aware Platt scaling. Splitting train rows at random would let the
calibrator see the same periods as the base model, so the split is chronological:

1. the first 80% of the train dates fit the base model;
2. the last 20% fit Platt scaling (a 1-feature logistic regression on the base logit);
3. the base model is refit on all train dates and keeps the Platt parameters.

Step 3 is the usual compromise: the refit model's score distribution differs slightly from
the 80% model's, so the Platt parameters are a close, not exact, calibration of it. The
alternative (keep the 80% model) throws away the most recent 20% of training data, which
matters most for a drifting target. Test rows never enter any of these steps.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

import numpy as np
import polars as pl
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

Kind = Literal["linear", "gbt"]
_PLATT_C = 1e6  # effectively unregularised, as in Platt (1999)
_CAL_FRACTION = 0.2
_EPS = 1e-6


@dataclass(frozen=True)
class FittedModel:
    kind: str
    features: tuple[str, ...]
    medians: np.ndarray | None  # linear only: train medians for imputation
    scaler: StandardScaler | None  # linear only
    base: Any
    platt_a: float
    platt_b: float
    platt_fitted: bool  # False when the calibration slice was unusable (identity used)


def _matrix(df: pl.DataFrame, features: list[str]) -> np.ndarray:
    return df.select([pl.col(f).cast(pl.Float64) for f in features]).to_numpy().astype(float)


def _two_classes(df: pl.DataFrame) -> bool:
    return df.height > 0 and df["label"].n_unique() == 2


def _fit_base(
    df: pl.DataFrame, features: list[str], kind: str
) -> tuple[Any, np.ndarray | None, StandardScaler | None]:
    x = _matrix(df, features)
    y = df["label"].to_numpy().astype(int)
    if len(np.unique(y)) < 2:
        raise ValueError("training labels contain a single class")
    if kind == "linear":
        med = np.nan_to_num(np.nanmedian(x, axis=0), nan=0.0)
        x = np.where(np.isnan(x), med, x)
        scaler = StandardScaler().fit(x)
        clf = LogisticRegression(C=1.0, max_iter=1000).fit(scaler.transform(x), y)
        return clf, med, scaler
    if kind == "gbt":
        clf = HistGradientBoostingClassifier(
            max_depth=3,
            learning_rate=0.05,
            max_iter=200,
            early_stopping=False,
            random_state=0,
        ).fit(x, y)
        return clf, None, None
    raise ValueError(f"unknown model kind {kind!r}")


def _score(
    kind: str,
    base: Any,
    medians: np.ndarray | None,
    scaler: StandardScaler | None,
    df: pl.DataFrame,
    features: list[str],
) -> np.ndarray:
    """Base-model logit score."""
    x = _matrix(df, features)
    if kind == "linear":
        assert medians is not None and scaler is not None
        x = np.where(np.isnan(x), medians, x)
        return base.decision_function(scaler.transform(x))
    p = np.clip(base.predict_proba(x)[:, 1], _EPS, 1 - _EPS)
    return np.log(p / (1 - p))


def fit(train_df: pl.DataFrame, features: list[str], kind: Kind, horizon: int = 60) -> FittedModel:
    """Fit `kind` on `train_df` (needs asof_date, label and the feature columns).

    If either chronological slice holds a single class, Platt scaling is skipped and the
    identity calibration is used (`platt_fitted` False).

    Purge: labels look `horizon` trading days ahead, so base-fit dates just before the
    calibration cut have labels that run into the calibration window. Early-slice dates
    within `horizon` trading days of the cut are dropped from the 80% fit. Only dates are
    available here, so trading days are approximated as ceil(horizon * 7 / 5) calendar days.
    The final refit on all train dates is not purged (it makes no calibration claim)."""
    dates = sorted(train_df["asof_date"].unique().to_list())
    n_cal = round(len(dates) * _CAL_FRACTION)
    a, b, platt = 1.0, 0.0, False
    if len(dates) >= 2 and n_cal >= 1:
        cut = dates[len(dates) - n_cal]
        gap = timedelta(days=-(-horizon * 7 // 5))
        early = train_df.filter(pl.col("asof_date") < cut - gap)
        late = train_df.filter(pl.col("asof_date") >= cut)
        if _two_classes(early) and _two_classes(late):
            base0, med0, sc0 = _fit_base(early, features, kind)
            s = _score(kind, base0, med0, sc0, late, features)
            y_late = late["label"].to_numpy().astype(int)
            cal = LogisticRegression(C=_PLATT_C, max_iter=1000).fit(s.reshape(-1, 1), y_late)
            a, b, platt = float(cal.coef_[0, 0]), float(cal.intercept_[0]), True
    base, med, scaler = _fit_base(train_df, features, kind)
    return FittedModel(kind, tuple(features), med, scaler, base, a, b, platt)


def predict_proba(model: FittedModel, df: pl.DataFrame) -> np.ndarray:
    """Calibrated P(label = 1) for each row of `df`."""
    s = _score(model.kind, model.base, model.medians, model.scaler, df, list(model.features))
    z = model.platt_a * s + model.platt_b
    return 1.0 / (1.0 + np.exp(-z))
