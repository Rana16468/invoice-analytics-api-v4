"""Per-user forecasting engine (numpy + scikit-learn).

For every request the engine trains models ON THAT USER'S OWN DATA, validates them with a rolling-origin
backtest, picks the best model per metric, and caches the trained result (TTL) so identical data is not retrained.

Candidates : linear_trend, moving_avg, seasonal_naive, ridge (calendar + lag features), gbr (gradient boosting),
             ensemble (ridge + gbr).  Models that need more history are only used when enough data exists.
Selection  : lowest WAPE on the backtest folds.  Intervals: empirical quantiles of backtest errors.
"""
import hashlib
import json
import threading
import time
from datetime import datetime, timezone

import numpy as np
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from .festivals import bucket_matrix, daily_matrix
from .forecast import confidence as n_confidence
from .forecast import project as linear_project

CFG = {
    "day": dict(season=7, lags=(1, 2, 7, 14), roll=7, min_ridge=35, min_gbr=70, bt_h=7, min_train=21),
    "week": dict(season=None, lags=(1, 2, 4), roll=4, min_ridge=16, min_gbr=40, bt_h=4, min_train=8),
    "month": dict(season=12, lags=(1, 2, 3), roll=3, min_ridge=15, min_gbr=36, bt_h=3, min_train=6),
    "year": dict(season=None, lags=(1,), roll=2, min_ridge=10**9, min_gbr=10**9, bt_h=1, min_train=3),
}
ORDER = ["ensemble", "gbr", "ridge", "seasonal_naive", "linear_trend", "moving_avg"]  # tie-break: first wins


# ------------------------------------------------------------------ cache
class TTLCache:
    def __init__(self, maxsize: int = 256, ttl: int = 3600):
        self.maxsize, self.ttl, self._d, self._lock = maxsize, ttl, {}, threading.Lock()

    def get(self, key: str):
        with self._lock:
            hit = self._d.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
            self._d.pop(key, None)
            return None

    def set(self, key: str, value) -> None:
        with self._lock:
            if len(self._d) >= self.maxsize:
                self._d.pop(min(self._d, key=lambda k: self._d[k][0]), None)
            self._d[key] = (time.time() + self.ttl, value)


_cache = TTLCache(maxsize=8, ttl=900)


def _key(*parts) -> str:
    return hashlib.sha1(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()


# ------------------------------------------------------------------ features
def calendar(dates: list, unit: str) -> np.ndarray:
    days = [d.date() if isinstance(d, datetime) else d for d in dates]
    cols: list = []
    if unit == "day":
        dow = np.fromiter((d.weekday() for d in days), dtype=int, count=len(days))
        cols += [(dow == k).astype(float) for k in range(7)]
        month = np.fromiter((d.month for d in days), dtype=float, count=len(days))
        day = np.fromiter((d.day for d in days), dtype=float, count=len(days))
        cols += [np.sin(2 * np.pi * month / 12), np.cos(2 * np.pi * month / 12), day / 31.0]
    elif unit == "week":
        w = np.fromiter((d.isocalendar().week for d in days), dtype=float, count=len(days))
        cols += [np.sin(2 * np.pi * w / 52), np.cos(2 * np.pi * w / 52)]
    elif unit == "month":
        month = np.fromiter((d.month for d in days), dtype=float, count=len(days))
        cols += [np.sin(2 * np.pi * month / 12), np.cos(2 * np.pi * month / 12)]
    base = np.column_stack(cols) if cols else np.empty((len(days), 0))
    return np.hstack([base, bucket_matrix(list(dates), unit)])


def _make(kind: str):
    if kind == "ridge":
        return make_pipeline(StandardScaler(), Ridge(alpha=3.0))
    return GradientBoostingRegressor(n_estimators=120, max_depth=2, learning_rate=0.08, subsample=0.8, random_state=42)


def _fit_predict(kind: str, y: np.ndarray, cal: np.ndarray, unit: str, h: int, clamp: bool) -> np.ndarray:
    cfg = CFG[unit]
    lags, roll, start, n = cfg["lags"], cfg["roll"], max(cfg["lags"]), len(y)

    def row(i: int, ser) -> list:
        return [float(i), *cal[i], *[ser[i - l] for l in lags], float(np.mean(ser[max(0, i - roll) : i]))]

    X = np.array([row(i, y) for i in range(start, n)])
    model = _make(kind).fit(X, y[start:])
    ext, out = [float(v) for v in y], []
    for k in range(h):
        p = float(model.predict(np.array([row(n + k, ext)]))[0])
        p = max(p, 0.0) if clamp else p
        ext.append(p)
        out.append(p)
    return np.array(out)


def _candidates(y: np.ndarray, cal: np.ndarray, h: int, unit: str, level: str, clamp: bool, allow_gbr: bool = True) -> dict:
    cfg, n = CFG[unit], len(y)
    out = {"linear_trend": np.array(linear_project(y.tolist(), h, cfg["season"], clamp)["values"])}
    w = cfg["season"] or 3
    out["moving_avg"] = np.full(h, float(np.mean(y[-w:])))
    if cfg["season"] and n >= cfg["season"]:
        s = cfg["season"]
        out["seasonal_naive"] = np.array([y[n - s + (k % s)] for k in range(h)], dtype=float)
    if level in ("ridge", "gbr"):
        out["ridge"] = _fit_predict("ridge", y, cal, unit, h, clamp)
    if level == "gbr" and allow_gbr:
        out["gbr"] = _fit_predict("gbr", y, cal, unit, h, clamp)
        out["ensemble"] = (out["ridge"] + out["gbr"]) / 2
    return out


def _wape(err: np.ndarray, actual: np.ndarray) -> float:
    return float(np.abs(err).sum() / max(np.abs(actual).sum(), 1e-9))


# ------------------------------------------------------------------ selection + forecast
def select_and_forecast(values, cal: np.ndarray, h: int, unit: str, allow_gbr: bool = True, clamp: bool = True, mode: str = "auto") -> dict:
    y, cfg = np.asarray(values, dtype=float), CFG[unit]
    n = len(y)
    lin = linear_project(y.tolist(), h, cfg["season"], clamp)
    fallback = {
        "values": lin["values"], "lower": lin["lower"], "upper": lin["upper"], "model": "linear_trend",
        "leaderboard": [], "wape": None, "folds": 0, "confidence": n_confidence(n),
        "slope": lin["slope"], "sd": lin["sd"],
    }
    if mode == "linear" or n < cfg["min_train"] + 1 or h < 1:
        return fallback

    bt_h = max(1, min(h, cfg["bt_h"]))
    need = {"gbr": cfg["min_gbr"] if allow_gbr else None, "ridge": cfg["min_ridge"], "base": cfg["min_train"]}
    level, origins = None, []
    for lv in ("gbr", "ridge", "base"):
        if need[lv] is None:
            continue
        origins = [o for o in (n - bt_h * f for f in (3, 2, 1)) if o >= need[lv]]
        if origins:
            level = lv
            break
    if level is None:
        return fallback

    errs: dict = {}
    actuals = []
    for o in origins:
        cands = _candidates(y[:o], cal, bt_h, unit, level, clamp, allow_gbr)
        actual = y[o : o + bt_h]
        actuals.append(actual)
        for name, pred in cands.items():
            errs.setdefault(name, []).append(actual - pred)
    names = [k for k, v in errs.items() if len(v) == len(origins)]
    if not names:
        return fallback
    actual_all = np.concatenate(actuals)
    board = sorted(
        (
            {"model": k, "wape": round(_wape(np.concatenate(errs[k]), actual_all), 4),
             "mae": round(float(np.abs(np.concatenate(errs[k])).mean()), 2)}
            for k in names
        ),
        key=lambda r: (r["wape"], ORDER.index(r["model"])),
    )
    best = board[0]["model"]

    final = _candidates(y, cal, h, unit, level, clamp, allow_gbr)
    if best not in final:
        return fallback
    pred = final[best]

    e = np.concatenate(errs[best])
    if len(e) >= 6:
        ql, qh = np.quantile(e, [0.05, 0.95])
    else:
        sd = float(np.std(e)) if len(e) > 1 else lin["sd"]
        ql, qh = -1.645 * sd, 1.645 * sd
    ql, qh = min(ql, 0.0), max(qh, 0.0)
    scale = np.sqrt(np.maximum(1.0, (np.arange(h) + 1) / bt_h))
    lower, upper = pred + ql * scale, pred + qh * scale
    if clamp:
        lower = np.maximum(lower, 0.0)

    wape = board[0]["wape"]
    return {
        "values": pred.tolist(), "lower": lower.tolist(), "upper": upper.tolist(), "model": best,
        "leaderboard": board, "wape": wape, "folds": len(origins),
        "confidence": "high" if wape < 0.15 else "medium" if wape < 0.35 else "low",
        "slope": lin["slope"], "sd": float(np.std(e)),
    }


# ------------------------------------------------------------------ entry points (run in a threadpool)
def train_sales(user_id: str, unit: str, periods: int, mode: str, dates: list, future: list, series: dict) -> dict:
    key = _key("sales", user_id, unit, periods, mode, [d.isoformat() for d in dates], series)
    hit = _cache.get(key)
    if hit:
        return {**hit, "cached": True}
    cal = calendar(list(dates) + list(future), unit)
    metrics = {
        m: select_and_forecast(v, cal, len(future), unit, allow_gbr=True, clamp=(m != "profit"), mode=mode)
        for m, v in series.items()
    }
    res = {"metrics": metrics, "trainedAt": datetime.now(timezone.utc).isoformat(), "cached": False}
    _cache.set(key, res)
    return res


def train_products(user_id: str, unit: str, periods: int, mode: str, dates: list, future: list, series: dict) -> dict:
    key = _key("products", user_id, unit, periods, mode, [d.isoformat() for d in dates], series)
    hit = _cache.get(key)
    if hit:
        return {**hit, "cached": True}
    cal = calendar(list(dates) + list(future), unit)
    # per-product models stay light (no gradient boosting) so hundreds of products remain fast
    metrics = {pid: select_and_forecast(v, cal, len(future), unit, allow_gbr=False, clamp=True, mode=mode) for pid, v in series.items()}
    res = {"metrics": metrics, "trainedAt": datetime.now(timezone.utc).isoformat(), "cached": False}
    _cache.set(key, res)
    return res


# ------------------------------------------------------------------ long-horizon engine (business outlook)
PHI = 0.995          # daily damping of the trend so a 12-month forecast does not explode
BT_H = 30            # backtest horizon (days)
MIN_OUTLOOK_DAYS = 1   # cold start is handled by heuristics, not by refusing


def _ofeat(dates: list, t: np.ndarray, use_month: bool, with_t: bool) -> np.ndarray:
    days = [d.date() if isinstance(d, datetime) else d for d in dates]
    dow = np.fromiter((d.weekday() for d in days), dtype=int, count=len(days))
    cols = [(dow == k).astype(float) for k in range(7)]
    if use_month:
        month = np.fromiter((d.month for d in days), dtype=float, count=len(days))
        cols += [np.sin(2 * np.pi * month / 12), np.cos(2 * np.pi * month / 12)]
    X = np.column_stack(cols)
    X = np.hstack([X, bucket_matrix(list(dates), "day")])
    return np.column_stack([t, X]) if with_t else X


def _outlook_candidates(y: np.ndarray, dates_all: list, o: int, h: int, cap: float) -> dict:
    """Train on y[:o] and predict the h days after it. No lag features -> no error build-up over long horizons."""
    use_month = o >= 365
    tr = np.arange(o, dtype=float)
    t_f = (o - 1) + np.cumsum(PHI ** np.arange(1, h + 1))
    out = {}
    X_r = _ofeat(dates_all[:o], tr, use_month, True)
    X_rf = _ofeat(dates_all[o : o + h], t_f, use_month, True)
    ridge = make_pipeline(StandardScaler(), Ridge(alpha=5.0)).fit(X_r, y[:o])
    out["ridge_cal"] = ridge.predict(X_rf)
    X_g = _ofeat(dates_all[:o], tr, use_month, False)
    X_gf = _ofeat(dates_all[o : o + h], t_f, use_month, False)
    gbr = GradientBoostingRegressor(n_estimators=120, max_depth=2, learning_rate=0.08, subsample=0.8, random_state=42).fit(X_g, y[:o])
    out["gbr_cal"] = gbr.predict(X_gf)
    out["ensemble_cal"] = (out["ridge_cal"] + out["gbr_cal"]) / 2

    recent = float(np.mean(y[max(0, o - 28) : o]))
    train_days = [d.date() if isinstance(d, datetime) else d for d in dates_all[:o]]
    dow_hist = np.fromiter((d.weekday() for d in train_days), dtype=int, count=o)
    overall = float(np.mean(y[:o])) or 1.0
    dow_idx = {
        k: float(np.mean(y[:o][dow_hist == k])) / overall
        for k in range(7)
        if (dow_hist == k).any()
    }
    future_days = [d.date() if isinstance(d, datetime) else d for d in dates_all[o : o + h]]
    fdow = [d.weekday() for d in future_days]
    out["dow_level"] = np.array([recent * dow_idx.get(int(k), 1.0) for k in fdow])
    out["moving_avg"] = np.full(h, recent)
    return {k: np.clip(v, 0.0, cap) for k, v in out.items()}


def _cold_forecast(y: np.ndarray, all_dates: list, h: int, cap: float) -> tuple:
    """Sparse-data heuristic (< ~3 months): recent level x shrunk weekday pattern, wide interval."""
    n = len(y)
    window = y[-min(n, 28):]
    recent = float(np.mean(window))
    if n < 14:
        pred, name = np.full(h, recent), "cold_start_average"
    else:
        history_days = [d.date() if isinstance(d, datetime) else d for d in all_dates[:n]]
        dows = np.fromiter((d.weekday() for d in history_days), dtype=int, count=n)
        overall = float(np.mean(y)) or 1.0
        w = min(1.0, n / 56)  # trust the weekday pattern more as data grows
        idx = {k: 1 + (float(np.mean(y[dows == k])) / overall - 1) * w for k in range(7) if (dows == k).any()}
        future_days = [d.date() if isinstance(d, datetime) else d for d in all_dates[n : n + h]]
        fdow = [d.weekday() for d in future_days]
        pred, name = np.array([recent * idx.get(int(k), 1.0) for k in fdow]), "cold_start_weekday_pattern"
    sd = max(float(np.std(window)), 0.15 * recent)
    return np.clip(pred, 0.0, cap), sd, name


def train_outlook(user_id: str, dates: list, future: list, revenue: list, mode: str = "auto") -> dict:
    key = _key("outlook2", user_id, mode, len(future), [d.isoformat() for d in dates], revenue)
    hit = _cache.get(key)
    if hit:
        return {**hit, "cached": True}

    y = np.asarray(revenue, dtype=float)
    n, h_all = len(y), len(future)
    cap = float(max(y[-90:].max(), 1.0) * 3)
    all_dates = list(dates) + list(future)
    origins = [o for o in (n - BT_H * f for f in (3, 2, 1)) if o >= 56]
    seen = daily_matrix(dates[0], dates[-1])
    groups_seen = [g for i, g in enumerate(("fitr", "adha", "other")) if seen[:, 2 * i : 2 * i + 2].max() > 0]

    if mode == "linear" or not origins:  # cold start / sparse data
        pred, sd, name = _cold_forecast(y, all_dates, h_all, cap)
        res = {
            "values": pred.tolist(), "model": name, "leaderboard": [], "wape": None, "monthlyTotalError": None,
            "folds": 0, "confidence": "low", "festivalGroupsLearned": groups_seen,
            "errLow": -1.645 * sd, "errHigh": 1.645 * sd, "coldStart": True,
        }
    else:
        errs, acts, sums = {}, [], {}
        for o in origins:
            c = _outlook_candidates(y, all_dates, o, BT_H, cap)
            a = y[o : o + BT_H]
            acts.append(a)
            for k, p in c.items():
                errs.setdefault(k, []).append(a - p)
                sums.setdefault(k, []).append(abs(p.sum() - a.sum()) / max(a.sum(), 1e-9))
        act = np.concatenate(acts)
        board = sorted(
            ({"model": k, "wape": round(_wape(np.concatenate(v), act), 4),
              "monthlyTotalError": round(float(np.mean(sums[k])), 4)} for k, v in errs.items()),
            key=lambda r: (r["wape"], r["model"]),
        )
        best, wape = board[0]["model"], board[0]["wape"]
        e = np.concatenate(errs[best])
        ql, qh = (np.quantile(e, [0.05, 0.95]) if len(e) >= 30 else (-1.645 * np.std(e), 1.645 * np.std(e)))
        final = _outlook_candidates(y, all_dates, n, h_all, cap)
        res = {
            "values": final[best].tolist(), "model": best, "leaderboard": board, "wape": wape,
            "monthlyTotalError": board[0]["monthlyTotalError"], "folds": len(origins),
            "confidence": "high" if wape < 0.2 else "medium" if wape < 0.45 else "low",
            "festivalGroupsLearned": groups_seen, "errLow": min(float(ql), 0.0), "errHigh": max(float(qh), 0.0),
            "coldStart": False,
        }
    res["trainedAt"] = datetime.now(timezone.utc).isoformat()
    res["cached"] = False
    _cache.set(key, res)
    return res
