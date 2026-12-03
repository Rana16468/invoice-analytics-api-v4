"""Dependency-free forecasting: OLS linear trend (+ additive seasonality when enough data).

Lightweight on purpose (no numpy/pandas) so it deploys easily on Render/Vercel."""
from math import sqrt
from typing import Optional

Z95 = 1.96


def project(values: list[float], periods: int, season: Optional[int] = None, clamp: bool = True) -> dict:
    n = len(values)
    if n == 0:
        z = [0.0] * periods
        return {"values": z, "lower": z, "upper": z, "slope": 0.0, "sd": 0.0, "seasonal": False}

    mean = sum(values) / n
    slope, intercept, seas = 0.0, mean, None
    mx = (n - 1) / 2
    sxx = sum((i - mx) ** 2 for i in range(n))

    if n >= 3 and sxx:
        slope = sum((i - mx) * (y - mean) for i, y in enumerate(values)) / sxx
        intercept = mean - slope * mx
        if season and n >= 2 * season:
            # Estimate the trend from whole-cycle block means so seasonality cannot bias the slope.
            blocks = n // season
            start = n - blocks * season
            bm = [sum(values[start + b * season : start + (b + 1) * season]) / season for b in range(blocks)]
            bmx = (blocks - 1) / 2
            slope = sum((b - bmx) * (m - sum(bm) / blocks) for b, m in enumerate(bm)) / sum((b - bmx) ** 2 for b in range(blocks)) / season
            tail_mean = sum(bm) / blocks
            intercept = tail_mean - slope * (start + (blocks * season - 1) / 2)
            sums, cnt = [0.0] * season, [0] * season
            for i, y in enumerate(values):
                sums[i % season] += y - (intercept + slope * i)
                cnt[i % season] += 1
            seas = [sums[s] / cnt[s] for s in range(season)]
            c = sum(seas) / season
            seas = [x - c for x in seas]

    def fit(i: int) -> float:
        return intercept + slope * i + (seas[i % season] if seas else 0.0)

    params = (2 if n >= 3 else 1) + (season - 1 if seas else 0)
    sse = sum((y - fit(i)) ** 2 for i, y in enumerate(values))
    sd = sqrt(sse / max(1, n - params))

    vals, lo, hi = [], [], []
    for k in range(periods):
        i = n + k
        v = fit(i)
        widen = sqrt(1 + 1 / n + ((i - mx) ** 2 / sxx if sxx else 0))
        band = Z95 * sd * widen
        lower, upper = v - band, v + band
        if clamp:
            v, lower, upper = max(0.0, v), max(0.0, lower), max(0.0, upper)
        vals.append(v), lo.append(lower), hi.append(upper)
    return {"values": vals, "lower": lo, "upper": hi, "slope": slope, "sd": sd, "seasonal": seas is not None}


def trend_label(slope: float, avg: float) -> str:
    if not avg:
        return "stable"
    r = slope / avg
    return "up" if r > 0.02 else "down" if r < -0.02 else "stable"


def confidence(n_points: int) -> str:
    return "low" if n_points < 6 else "medium" if n_points < 12 else "high"
