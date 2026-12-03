"""Aggregation pipelines + business logic. All DB work is done with MongoDB aggregation."""
from datetime import date, datetime, timedelta
from math import ceil
from threading import Lock
from typing import Any, Optional

import calendar as _cal

from bson import ObjectId
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from .config import settings
from .db import get_db
from . import festivals
from .forecast import trend_label
from .utils import TZ, DateRange, Pagination, make_range, pct_change, slice_page

_model_training_lock = Lock()


def _train_products(*args):
    from . import ml

    with _model_training_lock:
        return ml.train_products(*args)


def _train_outlook(*args):
    from . import ml

    with _model_training_lock:
        return ml.train_outlook(*args)


# Amount still owed on an invoice (remainingBalnace, or full amount when UNPAID and no balance stored)
DUE_EXPR = {
    "$switch": {
        "branches": [
            {
                "case": {"$eq": ["$status", "REMAINING"]},
                "then": {"$ifNull": ["$remainingBalnace", 0]},
            },
            {
                "case": {"$eq": ["$status", "UNPAID"]},
                "then": {"$ifNull": ["$amount", 0]},
            },
        ],
        "default": 0,
    }
}


# ---------------------------------------------------------------- pipeline helpers
def base_match(user_id: ObjectId, dr: DateRange, **extra: Any) -> dict:
    m = {"userId": user_id, "isDeleted": False, "date": {"$gte": dr.start_utc, "$lt": dr.end_utc}}
    m.update(extra)
    return m


def item_stages(detail: bool = False) -> list[dict]:
    """Join invoice_items -> products and compute cost (base price x qty) and profit per invoice.
    Uses the invoiceId index on invoice_items."""
    price, name = settings.product_price_field, settings.product_name_field
    item_project: dict[str, Any] = {
        "_id": 0,
        "quantity": "$productQuantity",
        "unitPrice": {"$ifNull": [f"$p.{price}", 0]},
    }
    if detail:
        item_project.update({"productId": {"$toString": "$productId"}, "name": f"$p.{name}", "lineAmount": {"$ifNull": ["$amount", 0]}})
    return [
        {
            "$lookup": {
                "from": "invoice_items",
                "let": {"iid": "$_id"},
                "pipeline": [
                    {"$match": {"$expr": {"$eq": ["$invoiceId", "$$iid"]}, "isDeleted": False}},
                    {
                        "$lookup": {
                            "from": settings.products_collection,
                            "localField": "productId",
                            "foreignField": "_id",
                            "as": "p",
                        }
                    },
                    {"$addFields": {"p": {"$first": "$p"}}},
                    *([{"$match": {"p": {"$ne": None}}}] if detail else []),
                    {"$project": item_project},
                    {"$addFields": {"lineCost": {"$multiply": ["$quantity", "$unitPrice"]}}},
                ],
                "as": "items",
            }
        },
        {"$addFields": {"cost": {"$sum": "$items.lineCost"}}},
        {"$addFields": {"profit": {"$subtract": ["$amount", "$cost"]}}},
    ]


# ---------------------------------------------------------------- date buckets
def bucket_start(d: date, unit: str) -> date:
    if unit == "day":
        return d
    if unit == "week":
        return d - timedelta(days=d.weekday())  # Monday
    if unit == "month":
        return d.replace(day=1)
    return d.replace(month=1, day=1)


def next_bucket(d: date, unit: str) -> date:
    if unit == "day":
        return d + timedelta(days=1)
    if unit == "week":
        return d + timedelta(days=7)
    if unit == "month":
        return date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return date(d.year + 1, 1, 1)


def label(d: date, unit: str) -> str:
    if unit == "week":
        y, w, _ = d.isocalendar()
        return f"{y}-W{w:02d}"
    return {"day": d.isoformat(), "month": d.strftime("%Y-%m"), "year": str(d.year)}[unit]


def bucket_list(dr: DateRange, unit: str) -> list[dict]:
    out, b = [], bucket_start(dr.start_date, unit)
    while b <= dr.end_date:
        end = next_bucket(b, unit) - timedelta(days=1)
        out.append({"start": b, "end": end, "partial": b < dr.start_date or end > dr.end_date})
        b = next_bucket(b, unit)
    return out


def trunc_spec(unit: str) -> dict:
    spec: dict[str, Any] = {"date": "$date", "unit": unit, "timezone": settings.timezone}
    if unit == "week":
        spec["startOfWeek"] = "monday"
    return {"$dateTrunc": spec}


def local_date(dt: datetime) -> date:
    return dt.astimezone(TZ).date()


# ---------------------------------------------------------------- summary / series
async def summarize(user_id: ObjectId, dr: DateRange) -> dict:
    pipeline = [
        {"$match": base_match(user_id, dr)},
        *item_stages(False),
        {"$addFields": {"due": DUE_EXPR}},
        {
            "$group": {
                "_id": None,
                "invoices": {"$sum": 1},
                "revenue": {"$sum": "$amount"},
                "cost": {"$sum": "$cost"},
                "profit": {"$sum": "$profit"},
                "unitsSold": {"$sum": "$quentity"},
                "outstanding": {"$sum": "$due"},
                "paid": {"$sum": {"$cond": [{"$eq": ["$status", "PAID"]}, 1, 0]}},
                "unpaid": {"$sum": {"$cond": [{"$eq": ["$status", "UNPAID"]}, 1, 0]}},
                "remaining": {"$sum": {"$cond": [{"$eq": ["$status", "REMAINING"]}, 1, 0]}},
            }
        },
    ]
    rows = await get_db().invoices.aggregate(pipeline).to_list(1)
    r = rows[0] if rows else {}
    g = lambda k: r.get(k, 0) or 0  # noqa: E731
    revenue, profit, inv = g("revenue"), g("profit"), g("invoices")
    return {
        "invoices": inv,
        "unitsSold": g("unitsSold"),
        "revenue": revenue,
        "cost": g("cost"),
        "profit": profit,
        "profitMarginPct": round(profit / revenue * 100, 2) if revenue else 0,
        "avgOrderValue": round(revenue / inv, 2) if inv else 0,
        "outstandingDue": g("outstanding"),
        "byStatus": {"PAID": g("paid"), "UNPAID": g("unpaid"), "REMAINING": g("remaining")},
    }


async def sales_series(user_id: ObjectId, dr: DateRange, unit: str) -> list[dict]:
    """Gap-filled (zero for empty buckets) series of revenue/cost/profit/invoices/units."""
    pipeline = [
        {"$match": base_match(user_id, dr)},
        *item_stages(False),
        {
            "$group": {
                "_id": trunc_spec(unit),
                "revenue": {"$sum": "$amount"},
                "cost": {"$sum": "$cost"},
                "invoices": {"$sum": 1},
                "units": {"$sum": "$quentity"},
            }
        },
    ]
    rows = await get_db().invoices.aggregate(pipeline).to_list(None)
    by_key = {local_date(r["_id"]): r for r in rows}
    out = []
    for b in bucket_list(dr, unit):
        r = by_key.get(b["start"], {})
        revenue, cost = r.get("revenue", 0), r.get("cost", 0)
        out.append(
            {
                "period": label(b["start"], unit),
                "periodStart": b["start"],
                "periodEnd": b["end"],
                "isPartial": b["partial"],
                "revenue": revenue,
                "cost": cost,
                "profit": revenue - cost,
                "invoices": r.get("invoices", 0),
                "unitsSold": r.get("units", 0),
            }
        )
    return out


# ---------------------------------------------------------------- predictions
def future_starts(last_start: date, unit: str, periods: int) -> list[date]:
    out, s = [], next_bucket(last_start, unit)
    for _ in range(periods):
        out.append(s)
        s = next_bucket(s, unit)
    return out


async def product_forecast(
    user_id: ObjectId, dr: DateRange, unit: str, periods: int, product_id: Optional[ObjectId],
    p: Pagination, mode: str = "auto", max_products: int = 100,
) -> tuple[dict, list[dict], int]:
    pipeline: list[dict] = [
        {"$match": base_match(user_id, dr)},
        *item_stages(True),
        {"$unwind": "$items"},
    ]
    if product_id:
        pipeline.append({"$match": {"items.productId": str(product_id)}})
    pipeline.append(
        {
            "$group": {
                "_id": {"pid": "$items.productId", "b": trunc_spec(unit)},
                "qty": {"$sum": "$items.quantity"},
                "name": {"$first": "$items.name"},
                "unitPrice": {"$first": "$items.unitPrice"},
            }
        }
    )
    rows = await get_db().invoices.aggregate(pipeline).to_list(None)

    buckets = bucket_list(dr, unit)
    full_idx = [i for i, b in enumerate(buckets) if not b["partial"]]
    if len(full_idx) < 3:
        full_idx = list(range(len(buckets)))
    keys = [buckets[i]["start"] for i in full_idx]
    future = future_starts(keys[-1], unit, periods)

    info: dict[str, dict] = {}
    for r in rows:
        d = info.setdefault(r["_id"]["pid"], {"name": r["name"], "unitPrice": r["unitPrice"], "qty": {}})
        d["qty"][local_date(r["_id"]["b"])] = r["qty"]

    # model only the top-selling products (bounds CPU on small servers)
    top = sorted(info, key=lambda k: -sum(info[k]["qty"].values()))[:max_products]
    series = {pid: [float(info[pid]["qty"].get(k, 0)) for k in keys] for pid in top}
    res = await run_in_threadpool(_train_products, str(user_id), unit, periods, mode, keys, future, series)

    out = []
    for pid in top:
        d, r = info[pid], res["metrics"][pid]
        avg = sum(series[pid]) / len(series[pid]) if series[pid] else 0
        total = sum(r["values"])
        out.append(
            {
                "productId": pid,
                "name": d["name"],
                "unitPrice": d["unitPrice"],
                "soldInRange": sum(d["qty"].values()),
                "avgPerPeriod": avg,
                "predictedUnits": ceil(total),
                "predictedNextPeriodUnits": ceil(r["values"][0]) if r["values"] else 0,
                "predictedBaseValue": total * (d["unitPrice"] or 0),
                "trend": trend_label(r["slope"], avg),
                "model": r["model"],
                "backtestWape": r["wape"],
            }
        )
    out.sort(key=lambda x: (-x["predictedUnits"], x["name"] or ""))
    report = {
        "generatedAt": datetime.now(TZ),
        "interval": unit,
        "mode": mode,
        "forecastFrom": future[0],
        "forecastTo": next_bucket(future[-1], unit) - timedelta(days=1),
        "periods": periods,
        "periodsAnalyzed": len(keys),
        "productsModeled": len(top),
        "productsTotal": len(info),
        "trainedAt": res["trainedAt"],
        "cachedModel": res["cached"],
    }
    return report, slice_page(out, p), len(out)


# ================================================================ business outlook (festival-aware, profit / loss)
def add_months(d: date, m: int) -> date:
    y, mo = divmod(d.month - 1 + m, 12)
    y, mo = y + d.year, mo + 1
    return date(y, mo, min(d.day, _cal.monthrange(y, mo)[1]))


async def first_invoice_date(user_id: ObjectId) -> Optional[date]:
    r = await get_db().invoices.aggregate(
        [{"$match": {"userId": user_id, "isDeleted": False}}, {"$group": {"_id": None, "d": {"$min": "$date"}}}]
    ).to_list(1)
    return local_date(r[0]["d"]) if r and r[0].get("d") else None


async def resolve_outlook_range(
    user_id: ObjectId,
    start: Optional[date],
    end: Optional[date],
    max_days: Optional[int] = 3660,
) -> DateRange:
    end = end or (datetime.now(TZ).date() - timedelta(days=1))  # today is incomplete -> default to yesterday
    start = start or await first_invoice_date(user_id) or end - timedelta(days=180)
    if start > end:
        raise HTTPException(422, "Not enough history yet: at least one completed day of sales is needed")
    if max_days is not None and (end - start).days > max_days:
        raise HTTPException(422, f"Date range too large (max {max_days} days)")
    return make_range(start, end)


async def expense_stats(user_id: ObjectId, dr: DateRange) -> dict:
    match = {"userId": user_id, "isDeleted": False, "date": {"$gte": dr.start_utc, "$lt": dr.end_utc}}
    pipeline = [
        {"$match": match},
        {
            "$facet": {
                "monthly": [{"$group": {"_id": {"$dateTrunc": {"date": "$date", "unit": "month", "timezone": settings.timezone}}, "total": {"$sum": "$amount"}}}],
                "cats": [{"$group": {"_id": "$category", "total": {"$sum": "$amount"}, "count": {"$sum": 1}}}, {"$sort": {"total": -1}}],
                "all": [{"$group": {"_id": None, "total": {"$sum": "$amount"}}}],
            }
        },
    ]
    res = (await get_db().expenses.aggregate(pipeline).to_list(1))[0]
    return {
        "total": res["all"][0]["total"] if res["all"] else 0,
        "monthly": {local_date(r["_id"]): r["total"] for r in res["monthly"]},
        "categories": [{"category": r["_id"], "total": r["total"], "count": r["count"]} for r in res["cats"]],
    }


def expense_baseline(stats: dict, dr: DateRange) -> float:
    """Expected monthly expenses = mean of the last (up to) 3 complete months, else daily average x 30.4."""
    full, m = [], dr.start_date.replace(day=1)
    while add_months(m, 1) - timedelta(days=1) <= dr.end_date:
        if m >= dr.start_date:
            full.append(stats["monthly"].get(m, 0.0))
        m = add_months(m, 1)
    if full:
        recent = full[-3:]
        return sum(recent) / len(recent)
    days = (dr.end_date - dr.start_date).days + 1
    if days < 30:  # under a month of data: bills (rent, salary...) are usually entered once, so do not scale them up
        return float(stats["total"])
    return stats["total"] / days * 30.4


async def compute_outlook(user_id: ObjectId, dr: DateRange, months: int, capital: Optional[float], growth_pct: float, mode: str) -> dict:
    series = await sales_series(user_id, dr, "day")
    n = len(series)
    if n < 1 or sum(r["revenue"] for r in series) <= 0:
        raise HTTPException(422, "No sales found for this account yet. Create invoices first.")
    dates = [r["periodStart"] for r in series]
    rev = [float(r["revenue"]) for r in series]
    cost = [float(r["cost"]) for r in series]

    f_start = dr.end_date + timedelta(days=1)
    f_end = add_months(f_start.replace(day=1), months) - timedelta(days=1)  # whole calendar months; first may be partial
    future = [f_start + timedelta(days=i) for i in range((f_end - f_start).days + 1)]
    res = await run_in_threadpool(_train_outlook, str(user_id), dates, future, rev, mode)

    tr, tc = sum(rev[-90:]), sum(cost[-90:])
    cost_ratio = min(max(tc / tr, 0.0), 1.5) if tr > 0 else 0.0
    exp = await expense_stats(user_id, dr)
    base_exp = expense_baseline(exp, dr)

    by_month: dict = {}
    for d, v in zip(future, res["values"]):
        by_month.setdefault((d.year, d.month), []).append(v)
    events = festivals.events_between(f_start, f_end)
    rel = 0.30 if res["monthlyTotalError"] is None else max(res["monthlyTotalError"], 0.05)  # wider band on sparse data

    rows, cum = [], 0.0
    for idx, ((y, m), vals) in enumerate(by_month.items()):
        days, dim = len(vals), _cal.monthrange(y, m)[1]
        revenue = float(sum(vals))
        gross = revenue * (1 - cost_ratio)
        expenses = base_exp * (days / dim) * ((1 + growth_pct / 100) ** (idx + 1))
        net = gross - expenses
        w = min(0.9, 1.645 * rel * (idx + 1) ** 0.5)
        cum += net
        rows.append(
            {
                "month": f"{y}-{m:02d}",
                "days": days,
                "isPartial": days < dim,
                "predictedRevenue": revenue,
                "revenueLow": revenue * (1 - w),
                "revenueHigh": revenue * (1 + w),
                "predictedGrossProfit": gross,
                "predictedExpenses": expenses,
                "predictedNetProfit": net,
                "netProfitLow": revenue * (1 - w) * (1 - cost_ratio) - expenses,
                "netProfitHigh": revenue * (1 + w) * (1 - cost_ratio) - expenses,
                "cumulativeNetProfit": cum,
                "status": "PROFIT" if net >= 0 else "LOSS",
                "festivals": [e["name"] for e in events if e["start"].year == y and e["start"].month == m],
            }
        )

    f_rev = sum(r["predictedRevenue"] for r in rows)
    f_gross = sum(r["predictedGrossProfit"] for r in rows)
    f_exp = sum(r["predictedExpenses"] for r in rows)
    f_net = f_gross - f_exp
    h_rev, h_gross = sum(rev), sum(rev) - sum(cost)
    h_exp = exp["total"]
    h_months = n / 30.44
    loss_rows = [r for r in rows if r["status"] == "LOSS"]
    verdict = "PROFIT" if f_net > 0.02 * f_rev else "LOSS" if f_net < -0.02 * f_rev else "BREAK_EVEN"
    f_months = ((f_end - f_start).days + 1) / 30.44
    avg_net = f_net / f_months
    runway = None
    if capital is not None:
        if avg_net < 0:
            runway = {"capital": capital, "monthsOfRunway": round(capital / -avg_net, 1),
                      "message": "At the forecast monthly loss, this capital lasts about this many months."}
        else:
            runway = {"capital": capital, "monthsOfRunway": None, "message": "Forecast is not loss-making, so no cash burn is projected."}

    report = {
        "generatedAt": datetime.now(TZ),
        "basedOn": {"startDate": dr.start_date, "endDate": dr.end_date, "daysAnalyzed": n},
        "model": {
            "mode": mode, "selected": res["model"], "confidence": res["confidence"],
            "backtestDailyWape": res["wape"], "backtestMonthlyTotalError": res["monthlyTotalError"],
            "backtestFolds": res["folds"], "leaderboard": res["leaderboard"],
            "festivalGroupsLearned": res["festivalGroupsLearned"],
            "trainedAt": res["trainedAt"], "cachedModel": res["cached"],
            "note": "Retrained automatically whenever the invoice history changes. Festival effects are only learned "
            "from festivals present in your own history; band = indicative range from backtest error, widening with time.",
        },
        "assumptions": {
            "costRatioPct": round(cost_ratio * 100, 2),
            "monthlyExpenseBaseline": base_exp,
            "expenseGrowthPctPerMonth": growth_pct,
            "grossProfit": "predicted revenue x (1 - recent product cost ratio)",
            "expenses": "mean of the last 3 complete months; with under 30 days of data the expenses recorded so far are treated as the monthly level",
        },
        "history": {
            "revenue": h_rev, "grossProfit": h_gross,
            "grossMarginPct": round(h_gross / h_rev * 100, 2) if h_rev else 0,
            "expenses": h_exp, "netProfit": h_gross - h_exp,
            "avgMonthlyRevenue": h_rev / h_months, "avgMonthlyNetProfit": (h_gross - h_exp) / h_months,
        },
        "forecast": {
            "from": f_start, "to": f_end, "months": months,
            "revenue": f_rev, "grossProfit": f_gross, "expenses": f_exp, "netProfit": f_net,
            "netProfitLow": sum(r["netProfitLow"] for r in rows), "netProfitHigh": sum(r["netProfitHigh"] for r in rows),
            "avgMonthlyNetProfit": avg_net, "verdict": verdict,
            "lossMonths": len(loss_rows), "firstLossMonth": loss_rows[0]["month"] if loss_rows else None,
            "revenueChangeVsHistoryPct": pct_change(f_rev / f_months, h_rev / h_months),
            "runway": runway,
        },
    }
    return {
        "report": report, "rows": rows,
        "ctx": {"dates": dates, "revenue": rev, "cost": cost, "f_end": f_end, "cost_ratio": cost_ratio, "expenses": exp, "base_exp": base_exp,
                "events": events, "res": res, "n": n, "months": months, "f_start": f_start},
    }


async def loss_invoices(user_id: ObjectId, dr: DateRange) -> dict:
    pipeline = [
        {"$match": base_match(user_id, dr)}, *item_stages(False), {"$match": {"profit": {"$lt": 0}}},
        {"$group": {"_id": None, "count": {"$sum": 1}, "loss": {"$sum": "$profit"}}},
    ]
    r = await get_db().invoices.aggregate(pipeline).to_list(1)
    return {"count": r[0]["count"], "loss": r[0]["loss"]} if r else {"count": 0, "loss": 0.0}


# ================================================================ business position + product analytics
async def position_stats(user_id: ObjectId) -> dict:
    """Inventory at cost (supplier_products) and supplier payables (supplier_transactions) for this user only."""
    db = get_db()
    inv = await db[settings.products_collection].aggregate(
        [
            *_product_stock_stages(user_id),
            {"$group": {"_id": None, "value": {"$sum": "$stockValue"}, "units": {"$sum": "$stock"}}},
        ]
    ).to_list(1)
    trx = await db.supplier_transactions.aggregate(
        [
            {"$match": {"userId": user_id, "isDeleted": False}},
            {"$group": {"_id": "$type", "total": {"$sum": "$amount"}}},
        ]
    ).to_list(None)
    t = {r["_id"]: r["total"] for r in trx}
    return {
        "inventoryAtCost": inv[0]["value"] if inv else 0.0,
        "inventoryUnits": inv[0]["units"] if inv else 0,
        "supplierPayables": max(0.0, t.get("PURCHASE", 0.0) - t.get("PAYMENT", 0.0) - t.get("RETURN", 0.0)),
    }


async def product_sales_stats(user_id: ObjectId, dr: Optional[DateRange] = None) -> dict:
    """Per-product units / revenue / cost in the range. Revenue = InvoiceItem.amount when stored, otherwise
    the invoice amount allocated across its items by base-cost share, then quantity share.

    Products are grouped by normalized product name, matching the Node analytics endpoint.
    """
    invoice_match: dict[str, Any] = {"userId": user_id, "isDeleted": False}
    if dr is not None:
        invoice_match["date"] = {"$gte": dr.start_utc, "$lt": dr.end_utc}
    pipeline = [
        {"$match": invoice_match},
        *item_stages(True),
        {"$match": {"items.0": {"$exists": True}}},
        {
            "$addFields": {
                "invoiceCost": {"$sum": "$items.lineCost"},
                "invoiceQty": {"$sum": "$items.quantity"},
                "itemsAmount": {"$sum": "$items.lineAmount"},
            }
        },
        {"$unwind": "$items"},
        {
            "$addFields": {
                "lineRevenue": {
                    "$switch": {
                        "branches": [
                            {
                                "case": {"$gt": ["$itemsAmount", 0]},
                                "then": {
                                    "$multiply": [
                                        "$items.lineAmount",
                                        {
                                            "$cond": [
                                                {"$gt": ["$amount", 0]},
                                                {"$divide": ["$amount", "$itemsAmount"]},
                                                1,
                                            ]
                                        },
                                    ]
                                },
                            },
                            {
                                "case": {"$gt": ["$invoiceCost", 0]},
                                "then": {
                                    "$divide": [
                                        {"$multiply": ["$amount", "$items.lineCost"]},
                                        "$invoiceCost",
                                    ]
                                },
                            },
                            {
                                "case": {"$gt": ["$invoiceQty", 0]},
                                "then": {
                                    "$divide": [
                                        {"$multiply": ["$amount", "$items.quantity"]},
                                        "$invoiceQty",
                                    ]
                                },
                            },
                        ],
                        "default": 0,
                    }
                }
            }
        },
        {
            "$group": {
                "_id": {
                    "$toLower": {
                        "$trim": {"input": {"$ifNull": ["$items.name", "Unknown"]}}
                    }
                },
                "name": {"$max": {"$ifNull": ["$items.name", "Unknown"]}},
                "productIds": {"$addToSet": "$items.productId"},
                "units": {"$sum": "$items.quantity"},
                "revenue": {"$sum": "$lineRevenue"},
                "cost": {"$sum": "$items.lineCost"},
                "lastSale": {"$max": "$date"},
            }
        },
        {
            "$addFields": {
                "unitCost": {
                    "$cond": [
                        {"$gt": ["$units", 0]},
                        {"$divide": ["$cost", "$units"]},
                        0,
                    ]
                }
            }
        },
    ]
    rows = await get_db().invoices.aggregate(pipeline).to_list(None)
    return {
        r["_id"]: {
            **r,
            "productIds": sorted(r["productIds"]),
            "lastSale": local_date(r["lastSale"]),
        }
        for r in rows
    }


def _product_stock_stages(user_id: ObjectId) -> list[dict]:
    """Compute each active purchase batch's remaining stock from active invoice items."""
    return [
        {"$match": {"userId": user_id, "isDeleted": False}},
        {
            "$lookup": {
                "from": "invoice_items",
                "localField": "_id",
                "foreignField": "productId",
                "pipeline": [
                    {"$match": {"isDeleted": False}},
                    {"$group": {"_id": None, "sold": {"$sum": "$productQuantity"}}},
                ],
                "as": "soldAgg",
            }
        },
        {
            "$addFields": {
                "sold": {"$ifNull": [{"$first": "$soldAgg.sold"}, 0]},
            }
        },
        {
            "$addFields": {
                "stock": {"$max": [0, {"$subtract": ["$quantity", "$sold"]}]},
                "purchaseValue": {"$multiply": ["$quantity", f"${settings.product_price_field}"]},
                "stockValue": {
                    "$multiply": [
                        {"$max": [0, {"$subtract": ["$quantity", "$sold"]}]},
                        f"${settings.product_price_field}",
                    ]
                },
            }
        },
    ]


async def product_catalog(user_id: ObjectId) -> dict:
    """Current stock by normalized product name, matching Node's active-item stock calculation."""
    rows = await get_db()[settings.products_collection].aggregate(
        [
            *_product_stock_stages(user_id),
            {
                "$project": {
                    "_id": 0,
                    "productId": {"$toString": "$_id"},
                    "name": f"${settings.product_name_field}",
                    "nameKey": {
                        "$toLower": {
                            "$trim": {
                                "input": {
                                    "$ifNull": [f"${settings.product_name_field}", "Unknown"]
                                }
                            }
                        }
                    },
                    "unitCost": f"${settings.product_price_field}",
                    "bought": "$quantity",
                    "purchaseValue": 1,
                    "stock": 1,
                    "stockValue": 1,
                    "date": 1,
                }
            },
        ]
    ).to_list(None)
    grouped: dict[str, dict] = {}
    for row in rows:
        key = row["nameKey"]
        group = grouped.setdefault(
            key,
            {
                "name": row.get("name") or "Unknown",
                "productIds": [],
                "bought": 0,
                "purchaseValue": 0.0,
                "stock": 0,
                "stockValueAtCost": 0.0,
                "purchasedOn": None,
                "firstPurchase": None,
            },
        )
        name = row.get("name") or "Unknown"
        group["name"] = max(group["name"], name)
        group["productIds"].append(row["productId"])
        group["bought"] += row.get("bought") or 0
        group["purchaseValue"] += row.get("purchaseValue") or 0.0
        group["stock"] += row.get("stock") or 0
        group["stockValueAtCost"] += row.get("stockValue") or 0.0
        if row.get("date"):
            first_purchase = local_date(row["date"])
            if group["firstPurchase"] is None or first_purchase < group["firstPurchase"]:
                group["firstPurchase"] = first_purchase
        if row.get("stock", 0) > 0 and row.get("date"):
            purchased_on = local_date(row["date"])
            if group["purchasedOn"] is None or purchased_on < group["purchasedOn"]:
                group["purchasedOn"] = purchased_on

    for group in grouped.values():
        group["productIds"] = sorted(group["productIds"])
        group["unitCost"] = group["purchaseValue"] / group["bought"] if group["bought"] else 0.0
    return grouped
