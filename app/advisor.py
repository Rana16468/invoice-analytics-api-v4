"""Business logic of the three /predict endpoints. All data is scoped to the JWT user's id (done in services)."""
import math
from datetime import date, datetime, timedelta
from statistics import mean, stdev
from typing import Optional

from bson import ObjectId

from . import festivals
from .loan_catalog import AS_OF, DISCLAIMER, DOCUMENTS, LOAN_OPTIONS, SOURCES
from .services import (
    compute_outlook, loss_invoices, position_stats, product_catalog, product_forecast,
    product_sales_stats, resolve_outlook_range, summarize,
)
from .utils import TZ, Pagination, clean, make_range, pagination_meta, slice_page


def fmt(v: float) -> str:
    return f"{v:,.0f}"


def _tr(lang: str):
    return lambda en, bn: bn if lang == "bn" else en


def _history_level(days: int) -> str:
    return "very_limited" if days < 30 else "limited" if days < 90 else "moderate" if days < 365 else "good"


# =============================================================================================== runway
def compute_runway(avg_monthly_net: float, dues: float, pos: dict, cash: Optional[float], lang: str) -> dict:
    t = _tr(lang)
    if avg_monthly_net >= 0:
        return {
            "status": "SUSTAINABLE", "monthlyBurn": 0.0, "months": None, "years": None, "availableFunds": cash, "fundsBasis": None,
            "message": t("At the current pace the business is not projected to burn cash, so no survival limit applies as long as nothing worsens.",
                         "বর্তমান গতিতে ব্যবসায় নগদ টাকা ক্ষয় হওয়ার পূর্বাভাস নেই, তাই পরিস্থিতি খারাপ না হলে টিকে থাকার সময়সীমা প্রযোজ্য নয়।"),
        }
    burn = -avg_monthly_net
    if cash is not None:
        funds, basis = cash, t("cash you provided", "আপনার দেওয়া নগদ টাকা")
    else:
        funds = max(0.0, pos["inventoryAtCost"] + dues - pos["supplierPayables"])
        basis = t("estimated: inventory at cost + customer dues - supplier payables (pass ?cash=<amount> for an exact figure)",
                  "আনুমানিক: মজুদ মালের কেনা দাম + গ্রাহকের বকেয়া - সরবরাহকারীর পাওনা (সঠিক হিসাবের জন্য ?cash=<টাকা> দিন)")
    months = funds / burn
    status = "CRITICAL" if months < 3 else "AT_RISK" if months < 12 else "WATCH"
    return {
        "status": status, "monthlyBurn": burn, "availableFunds": funds, "fundsBasis": basis,
        "months": round(months, 1), "years": round(months / 12, 1),
        "breakEvenGapPerMonth": burn,
        "message": t(f"If nothing changes, the projected loss is about {fmt(burn)} per month; with funds of {fmt(funds)} the business can last roughly {months:.1f} months ({months / 12:.1f} years).",
                     f"কিছু না বদলালে প্রতি মাসে আনুমানিক {fmt(burn)} লোকসান হবে; {fmt(funds)} তহবিল দিয়ে ব্যবসা প্রায় {months:.1f} মাস ({months / 12:.1f} বছর) চলতে পারে।"),
    }


# =============================================================================================== charts
def _daily_chart(ctx: dict, daily: list) -> dict:
    hist_d, hist_v = ctx["dates"][-60:], ctx["revenue"][-60:]
    fut = daily[:31]  # today .. tomorrow + 29 (history ends yesterday)
    labels = [d.isoformat() for d in hist_d] + [r["date"].isoformat() for r in fut]
    nh, nf = len(hist_d), len(fut)
    ev = festivals.events_between(hist_d[0], fut[-1]["date"] if fut else hist_d[-1])
    return {
        "labels": labels,
        "datasets": {
            "actual": [float(v) for v in hist_v] + [None] * nf,
            "predicted": [None] * nh + [r["expected"] for r in fut],
            "lower": [None] * nh + [r["lower"] for r in fut],
            "upper": [None] * nh + [r["upper"] for r in fut],
        },
        "festivalMarkers": [
            {"date": e["start"], "label": e["name"], "group": e["group"],
             "index": labels.index(e["start"].isoformat()) if e["start"].isoformat() in labels else None,
             "shoppingWindowStart": e["start"] - timedelta(days=e["pre"])} for e in ev
        ],
    }


def _monthly_chart(ctx: dict, rows: list) -> dict:
    hist: dict = {}
    for d, r, c in zip(ctx["dates"], ctx["revenue"], ctx["cost"]):
        h = hist.setdefault((d.year, d.month), [0.0, 0.0])
        h[0] += r
        h[1] += c
    fut = {tuple(int(x) for x in r["month"].split("-")): r for r in rows}
    keys = sorted(set(hist) | set(fut))[-(24 + len(fut)):]
    exp = ctx["expenses"]["monthly"]
    labels = [f"{y}-{m:02d}" for y, m in keys]
    ev = festivals.events_between(date(keys[0][0], keys[0][1], 1), ctx["f_end"])
    return {
        "labels": labels,
        "datasets": {
            "actualRevenue": [hist[k][0] if k in hist else None for k in keys],
            "predictedRevenue": [fut[k]["predictedRevenue"] if k in fut else None for k in keys],
            "actualNetProfit": [hist[k][0] - hist[k][1] - exp.get(date(k[0], k[1], 1), 0.0) if k in hist else None for k in keys],
            "predictedNetProfit": [fut[k]["predictedNetProfit"] if k in fut else None for k in keys],
            "predictedNetProfitLow": [fut[k]["netProfitLow"] if k in fut else None for k in keys],
            "predictedNetProfitHigh": [fut[k]["netProfitHigh"] if k in fut else None for k in keys],
        },
        "festivalMarkers": [{"month": f"{e['start'].year}-{e['start'].month:02d}", "date": e["start"], "label": e["name"], "group": e["group"]} for e in ev],
        "note": "The current month shows actual-to-date and the predicted remainder.",
    }


# =============================================================================================== ENDPOINT 1
async def sales_forecast_report(user_id: ObjectId, cash: Optional[float], lang: str) -> dict:
    t = _tr(lang)
    dr = await resolve_outlook_range(user_id, None, None)
    out = await compute_outlook(user_id, dr, 12, None, 0.0, "auto")
    rep, rows, ctx = out["report"], out["rows"], out["ctx"]
    res, fc, hist = ctx["res"], rep["forecast"], rep["history"]

    f_start, vals = ctx["f_start"], res["values"]
    ev_days: dict = {}
    for e in festivals.events_between(f_start, f_start + timedelta(days=len(vals))):
        d = e["start"]
        while d <= e["end"]:
            ev_days.setdefault(d, []).append(e["name"])
            d += timedelta(days=1)
    daily = []
    for k, v in enumerate(vals):
        d, sc = f_start + timedelta(days=k), min(1.5, 1 + 0.01 * k)
        daily.append({"date": d, "weekday": d.strftime("%A"), "expected": v, "lower": max(0.0, v + res["errLow"] * sc),
                      "upper": v + res["errHigh"] * sc, "festivals": ev_days.get(d, [])})

    today = datetime.now(TZ).date()
    tom_i = next((i for i, r in enumerate(daily) if r["date"] == today + timedelta(days=1)), 1)
    tomorrow, nxt = daily[tom_i], daily[tom_i : tom_i + 30]
    total = sum(r["expected"] for r in nxt)
    rel = 0.30 if res["monthlyTotalError"] is None else max(res["monthlyTotalError"], 0.05)
    w = min(0.9, 1.645 * rel)

    f_days = (ctx["f_end"] - f_start).days + 1
    avg_net = fc["netProfit"] / (f_days / 30.44)
    dues = (await summarize(user_id, dr))["outstandingDue"]
    pos = await position_stats(user_id)
    runway = compute_runway(avg_net, dues, pos, cash, lang)

    n_days = ctx["n"]
    level = _history_level(n_days)
    dq_msg = {
        "very_limited": t(f"Only {n_days} days of sales data: forecasts use a simple weekday-average heuristic with wide ranges. Keep recording invoices daily - accuracy improves every month.",
                          f"মাত্র {n_days} দিনের বিক্রির ডেটা: পূর্বাভাস সাধারণ সাপ্তাহিক-গড় হিসাবে, পরিসর বড়। প্রতিদিন ইনভয়েস দিতে থাকুন - প্রতি মাসে সঠিকতা বাড়বে।"),
        "limited": t(f"{n_days} days of data: forecasts are indicative; models are validated only when enough history exists.",
                     f"{n_days} দিনের ডেটা: পূর্বাভাস আনুমানিক; যথেষ্ট ইতিহাস হলেই মডেল যাচাই করা হয়।"),
        "moderate": t(f"{n_days} days of data: models are back-tested; festival effects are learned only for festivals present in your history.",
                      f"{n_days} দিনের ডেটা: মডেল ব্যাকটেস্ট করা; শুধু আপনার ইতিহাসে থাকা উৎসবের প্রভাব শেখা হয়।"),
        "good": t(f"{n_days} days of data: seasonal and festival patterns are well supported.", f"{n_days} দিনের ডেটা: মৌসুমি ও উৎসবের ধরন ভালোভাবে বোঝা যাচ্ছে।"),
    }[level]

    verdict = fc["verdict"]
    trend_msg = {
        "PROFIT": t(f"On the current trajectory the business is trending toward PROFIT: projected net {fmt(fc['netProfit'])} over the next 12 months.",
                    f"বর্তমান গতিতে ব্যবসা লাভের দিকে যাচ্ছে: আগামী ১২ মাসে প্রক্ষেপিত নিট {fmt(fc['netProfit'])}।"),
        "LOSS": t(f"On the current trajectory the business is trending toward LOSS: projected net {fmt(fc['netProfit'])} over the next 12 months (first loss month: {fc['firstLossMonth']}).",
                  f"বর্তমান গতিতে ব্যবসা লোকসানের দিকে যাচ্ছে: আগামী ১২ মাসে প্রক্ষেপিত নিট {fmt(fc['netProfit'])} (প্রথম লোকসানের মাস: {fc['firstLossMonth']})।"),
        "BREAK_EVEN": t(f"The business is projected to roughly BREAK EVEN (net {fmt(fc['netProfit'])}) over the next 12 months - small changes decide profit or loss.",
                        f"আগামী ১২ মাসে ব্যবসা প্রায় সমান সমান (নিট {fmt(fc['netProfit'])}) থাকবে - সামান্য পরিবর্তনেই লাভ বা লোকসান ঠিক হবে।"),
    }[verdict]

    return clean({
        "success": True,
        "generatedAt": datetime.now(TZ),
        "dataQuality": {"daysOfHistory": n_days, "level": level, "confidence": res["confidence"], "message": dq_msg,
                        "historyFrom": dr.start_date, "historyTo": dr.end_date,
                        "note": t("History is counted up to yesterday; today's partial sales are not used for training.",
                                  "ইতিহাস গতকাল পর্যন্ত ধরা হয়; আজকের আংশিক বিক্রি ট্রেনিংয়ে ব্যবহার হয় না।")},
        "tomorrow": {"date": tomorrow["date"], "weekday": tomorrow["weekday"], "expectedSales": tomorrow["expected"],
                     "lower": tomorrow["lower"], "upper": tomorrow["upper"], "festivals": tomorrow["festivals"],
                     "intervalNote": t("Range = ~90% interval from back-tested errors (wider heuristic range on sparse data).",
                                       "পরিসর = ব্যাকটেস্টের ভুল থেকে ~৯০% ব্যবধান (ডেটা কম হলে বড় আনুমানিক পরিসর)।")},
        "next30Days": {
            "total": {"expected": total, "low": total * (1 - w), "high": total * (1 + w), "from": nxt[0]["date"], "to": nxt[-1]["date"]},
            "data": nxt,
        },
        "next12Months": {
            "verdict": verdict, "message": trend_msg,
            "totals": {"revenue": fc["revenue"], "grossProfit": fc["grossProfit"], "expenses": fc["expenses"], "netProfit": fc["netProfit"],
                       "netProfitLow": fc["netProfitLow"], "netProfitHigh": fc["netProfitHigh"], "lossMonths": fc["lossMonths"],
                       "firstLossMonth": fc["firstLossMonth"], "revenueChangeVsHistoryPct": fc["revenueChangeVsHistoryPct"]},
            "assumptions": rep["assumptions"],
            "data": rows,
        },
        "survivalRunway": runway,
        "charts": {"daily": _daily_chart(ctx, daily), "monthly": _monthly_chart(ctx, rows)},
        "model": {"selected": res["model"], "coldStart": res["coldStart"], "confidence": res["confidence"],
                  "backtestDailyWape": res["wape"], "backtestMonthlyTotalError": res["monthlyTotalError"], "backtestFolds": res["folds"],
                  "festivalGroupsLearned": res["festivalGroupsLearned"], "trainedAt": res["trainedAt"], "cachedModel": res["cached"],
                  "note": "Retrained automatically whenever the account's data changes. Festival effects are only learned from festivals in your own history."},
    })


# =============================================================================================== product analysis
async def analyze_products(user_id: ObjectId, days: Optional[int], lang: str) -> dict:
    t = _tr(lang)
    history_range = await resolve_outlook_range(user_id, None, None, max_days=None)
    today = history_range.end_date + timedelta(days=1)
    history_start = history_range.start_date
    start = max(history_start, today - timedelta(days=days - 1)) if days is not None else history_start
    dr_w = make_range(start, today) if days is not None else None
    days_eff = max(1, (today - start).days + 1)
    forecast_start = max(history_start, history_range.end_date - timedelta(days=3659))
    product_forecast_range = make_range(forecast_start, history_range.end_date)

    stats = await product_sales_stats(user_id, dr_w)
    catalog = await product_catalog(user_id)
    _, fc_rows, _ = await product_forecast(
        user_id, product_forecast_range, "week", 4, None, Pagination(1, 300), "auto", 300
    )
    name_by_product_id = {
        product_id: key
        for key, group in catalog.items()
        for product_id in group["productIds"]
    }
    name_by_product_id.update(
        {
            product_id: key
            for key, group in stats.items()
            for product_id in group["productIds"]
        }
    )
    pred: dict[str, int] = {}
    for row in fc_rows:
        key = name_by_product_id.get(row["productId"])
        if key is None:
            key = (row.get("name") or "Unknown").strip().lower()
        pred[key] = pred.get(key, 0) + int(row["predictedUnits"])

    recs = []
    for key in sorted(set(catalog) | set(stats)):
        c, s = catalog.get(key, {}), stats.get(key)
        units = int(s["units"]) if s else 0
        revenue, cost = (float(s["revenue"]), float(s["cost"])) if s else (0.0, 0.0)
        profit = revenue - cost
        unit_cost = float(s["unitCost"] if units else (c.get("unitCost") or 0))
        velocity_days = days_eff
        if days is None and c.get("firstPurchase"):
            velocity_days = max(1, (today - c["firstPurchase"]).days)
        vel = units / velocity_days
        stock = int(c.get("stock", 0))
        cover = stock / vel if vel > 0 else None
        predicted = float(pred[key]) if key in pred else vel * 28
        purchased = c.get("purchasedOn")
        product_ids = sorted(set((c.get("productIds") or []) + (s.get("productIds") if s else [])))
        if units == 0 and stock == 0:
            continue
        names = [name for name in (c.get("name"), s.get("name") if s else None) if name]
        name = max(names) if names else "Unknown"
        margin = round(profit / revenue * 100, 1) if revenue > 0 else 0.0
        recs.append({
            "productId": product_ids[0], "productIds": product_ids, "name": name, "unitCost": unit_cost,
            "unitsSold": units, "revenue": revenue, "cost": cost, "profit": profit,
            "marginPct": margin, "flag": "BLUE" if units > 0 and margin >= 10 else "RED",
            "avgSellingPrice": revenue / units if units else 0.0,
            "velocityPerDay": round(vel, 3), "stock": stock,
            "stockValueAtCost": float(c.get("stockValueAtCost") or 0),
            "coverDays": round(cover, 1) if cover is not None else None,
            "lastSale": s["lastSale"] if s else None, "daysSinceLastSale": (today - s["lastSale"]).days if s else None,
            "stockAgeDays": (today - purchased).days if purchased else None,
            "predictedNextMonthUnits": math.ceil(predicted),
        })

    ranked = sorted(recs, key=lambda r: (-r["profit"], r["name"].strip().lower()))
    for rank, row in enumerate(ranked, 1):
        row["rank"] = rank
    sold = [r for r in recs if r["unitsSold"] > 0]
    margins = sorted(r["marginPct"] for r in sold)
    median_margin = margins[len(margins) // 2] if margins else 15.0
    target_margin = min(30.0, max(10.0, median_margin))
    tot_rev, tot_profit = sum(r["revenue"] for r in recs), sum(r["profit"] for r in recs)

    top = []
    for r in ranked:
        if r["flag"] != "BLUE":
            continue
        low = r["stock"] <= 0 or (r["coverDays"] is not None and r["coverDays"] < 14)
        qty = max(0, math.ceil(r["predictedNextMonthUnits"] * 1.1 - r["stock"]))
        action = "RESTOCK" if low and qty > 0 else "PUSH"
        top.append({**r, "action": action, "reorderQty": qty if action == "RESTOCK" else 0,
                    "reorderCost": qty * r["unitCost"] if action == "RESTOCK" else 0.0,
                    "stockStatus": "LOW" if low else "OVERSTOCK" if (r["coverDays"] or 0) > 90 else "OK",
                    "reason": (t(f"High-margin seller ({r['marginPct']}% margin, {r['unitsSold']} sold); stock covers only {r['coverDays']} days - reorder about {qty} units for next month.",
                                 f"বেশি মার্জিনের বিক্রি ({r['marginPct']}% মার্জিন, {r['unitsSold']}টি বিক্রি); স্টক মাত্র {r['coverDays']} দিনের - আগামী মাসের জন্য প্রায় {qty}টি আবার কিনুন।")
                               if action == "RESTOCK" else
                               t(f"High-margin seller ({r['marginPct']}% margin, {fmt(r['profit'])} profit); stock is healthy - feature it and keep it available.",
                                 f"বেশি মার্জিনের বিক্রি ({r['marginPct']}% মার্জিন, {fmt(r['profit'])} লাভ); স্টক ঠিক আছে - সামনে সাজিয়ে প্রচার করুন।"))})

    weak = []
    for r in recs:
        issues = []
        if r["unitsSold"] > 0 and r["profit"] < 0:
            issues.append("LOSS_MAKING")
        if r["stock"] > 0 and r["unitsSold"] == 0 and (r["stockAgeDays"] is None or r["stockAgeDays"] >= 30):
            issues.append("DEAD_STOCK")
        if r["stock"] > 0 and r["unitsSold"] > 0 and r["coverDays"] and r["coverDays"] > 90:
            issues.append("SLOW_MOVING")
        if r["unitsSold"] > 0 and 0 <= r["marginPct"] < 10:
            issues.append("LOW_MARGIN")
        if not issues:
            continue
        issue, tied, uc = issues[0], r["stockValueAtCost"], r["unitCost"]
        reprice = round(uc / (1 - target_margin / 100), 2) if uc else None
        clearance = round(max(uc * 1.02, (r["avgSellingPrice"] or uc * (1 + target_margin / 200)) * (0.9 if r["avgSellingPrice"] else 1)), 2) if uc else None
        item = {**r, "issue": issue, "issues": issues, "valueTiedUp": tied}
        if issue == "LOSS_MAKING":
            item.update(action="REPRICE", actions=["REPRICE", "STOP_REORDER"], suggestedMinPrice=reprice,
                        reason=t(f"Selling below cost ({r['marginPct']}% margin). Raise the price to at least {fmt(reprice or 0)} or stop reordering.",
                                 f"কেনা দামের নিচে বিক্রি হচ্ছে ({r['marginPct']}% মার্জিন)। দাম কমপক্ষে {fmt(reprice or 0)} করুন অথবা আর কিনবেন না।"))
        elif issue == "DEAD_STOCK":
            ret = r["stockAgeDays"] is not None and r["stockAgeDays"] <= 45
            item.update(action="RETURN_TO_SUPPLIER" if ret else "DISCOUNT_CLEARANCE", actions=(["RETURN_TO_SUPPLIER"] if ret else []) + ["DISCOUNT_CLEARANCE", "STOP_REORDER"],
                        suggestedClearancePrice=clearance,
                        reason=(t(f"No sales in the last {days_eff} days and {fmt(tied)} tied up in stock bought only {r['stockAgeDays']} days ago - try returning/exchanging with the supplier first, otherwise clear at about {fmt(clearance or 0)}.",
                                  f"গত {days_eff} দিনে বিক্রি নেই, {fmt(tied)} টাকা স্টকে আটকে আছে (মাত্র {r['stockAgeDays']} দিন আগে কেনা) - আগে সরবরাহকারীকে ফেরত/বদলের চেষ্টা করুন, না হলে প্রায় {fmt(clearance or 0)} দামে ছাড়ুন।") if ret else
                                t(f"No sales in the last {days_eff} days and {fmt(tied)} tied up in stock. Discount to clear (around {fmt(clearance or 0)}) and stop reordering.",
                                  f"গত {days_eff} দিনে বিক্রি নেই, {fmt(tied)} টাকা স্টকে আটকে আছে। ছাড় দিয়ে (প্রায় {fmt(clearance or 0)}) বিক্রি করুন, আর কিনবেন না।")))
        elif issue == "SLOW_MOVING":
            item.update(action="DISCOUNT_CLEARANCE", actions=["STOP_REORDER", "DISCOUNT_CLEARANCE"], suggestedClearancePrice=clearance,
                        reason=t(f"Stock covers {r['coverDays']} days of sales ({fmt(tied)} tied up). Stop reordering and run a discount near {fmt(clearance or 0)}.",
                                 f"স্টক {r['coverDays']} দিনের বিক্রির সমান ({fmt(tied)} আটকে আছে)। আর কিনবেন না এবং প্রায় {fmt(clearance or 0)} দামে ছাড় দিন।"))
        else:
            item.update(action="REPRICE", actions=["REPRICE", "RENEGOTIATE_COST"], suggestedMinPrice=reprice,
                        reason=t(f"Margin is only {r['marginPct']}% - raise the price toward {fmt(reprice or 0)} or negotiate a lower supplier cost.",
                                 f"মার্জিন মাত্র {r['marginPct']}% - দাম প্রায় {fmt(reprice or 0)} পর্যন্ত বাড়ান বা সরবরাহকারীর সাথে কম দামে কেনার দরকষাকষি করুন।"))
        weak.append(item)
    order = {"LOSS_MAKING": 0, "DEAD_STOCK": 1, "SLOW_MOVING": 2, "LOW_MARGIN": 3}
    weak.sort(key=lambda r: (order[r["issue"]], -r["valueTiedUp"], r["profit"]))

    inv_value = sum(r["stockValueAtCost"] for r in recs)
    dead_val = sum(r["valueTiedUp"] for r in weak if r["issue"] == "DEAD_STOCK")
    slow_val = sum(r["valueTiedUp"] for r in weak if r["issue"] == "SLOW_MOVING")
    summary = {
        "windowDays": days_eff, "productsAnalyzed": len(recs), "productsSold": len(sold),
        "revenue": tot_rev, "profit": tot_profit, "avgMarginPct": round(tot_profit / tot_rev * 100, 1) if tot_rev else 0.0,
        "medianProductMarginPct": round(median_margin, 1), "targetMarginPct": round(target_margin, 1),
        "inventoryValueAtCost": inv_value, "deadStockValue": dead_val, "slowStockValue": slow_val,
        "deadStockPctOfInventory": round(dead_val / inv_value * 100, 1) if inv_value else 0.0,
        "cashReleasePotential": dead_val + slow_val,
        "assumptions": "Stock = purchased quantity - active invoice-item quantity sold. Product revenue is allocated to match Node.js: scale item amounts to the invoice total, otherwise allocate by cost and then quantity.",
    }
    return {"top": top, "weak": weak, "summary": summary, "recs": recs, "target_margin": target_margin, "today": today}


# =============================================================================================== ENDPOINT 2
async def product_insights_report(user_id: ObjectId, p: Pagination, days: Optional[int], lang: str) -> dict:
    t = _tr(lang)
    a = await analyze_products(user_id, days, lang)
    top, weak, summary, today = a["top"], a["weak"], a["summary"], a["today"]

    actions = []
    restock = [r for r in top if r["action"] == "RESTOCK"][:3]
    for r in restock:
        actions.append({"type": "RESTOCK", "title": t(f"Restock {r['name']}: ~{r['reorderQty']} units", f"{r['name']} আবার কিনুন: প্রায় {r['reorderQty']}টি"),
                        "detail": r["reason"], "estimatedValue": r["reorderCost"]})
    for r in [w for w in weak if w["issue"] in ("DEAD_STOCK", "SLOW_MOVING")][:3]:
        actions.append({"type": r["action"], "title": t(f"Free up cash from {r['name']}", f"{r['name']} থেকে নগদ টাকা মুক্ত করুন"),
                        "detail": r["reason"], "estimatedValue": r["valueTiedUp"]})
    for r in [w for w in weak if w["issue"] in ("LOSS_MAKING", "LOW_MARGIN")][:2]:
        actions.append({"type": "REPRICE", "title": t(f"Fix the price of {r['name']}", f"{r['name']}-এর দাম ঠিক করুন"),
                        "detail": r["reason"], "estimatedValue": None})
    nxt = festivals.events_between(today, today + timedelta(days=45))
    if nxt:
        e = nxt[0]
        actions.append({"type": "FESTIVAL_PREP", "title": t(f"Plan stock for {e['name']} ({e['start']})", f"{e['name']}-এর জন্য স্টকের পরিকল্পনা ({e['start']})"),
                        "detail": t(f"Shopping starts ~{e['pre']} days before. Put the restock list above in place before {e['start'] - timedelta(days=e['pre'])}.",
                                    f"কেনাকাটা শুরু হয় প্রায় {e['pre']} দিন আগে থেকে। {e['start'] - timedelta(days=e['pre'])}-এর আগেই উপরের রিস্টক তালিকা প্রস্তুত রাখুন।"),
                        "estimatedValue": None})
    if summary["cashReleasePotential"] > 0:
        actions.append({"type": "CASH_RELEASE", "title": t("Total cash that clearance could release", "ছাড়ে বিক্রি করলে মোট যত নগদ টাকা মুক্ত হতে পারে"),
                        "detail": t("Dead + slow-moving stock at cost - use it to buy the fast sellers instead of borrowing.",
                                    "অচল + ধীরগতির স্টকের কেনা দাম - ঋণ নেওয়ার বদলে এটা দিয়ে দ্রুত বিক্রি হওয়া পণ্য কিনুন।"),
                        "estimatedValue": summary["cashReleasePotential"]})
    for i, x in enumerate(actions, 1):
        x["priority"] = i

    return clean({
        "success": True, "generatedAt": datetime.now(TZ), "summary": summary,
        "topProducts": {"data": slice_page(top, p), "pagination": pagination_meta(len(top), p)},
        "weakProducts": {"data": slice_page(weak, p), "pagination": pagination_meta(len(weak), p)},
        "nextMonthActions": actions,
    })


# =============================================================================================== ENDPOINT 3
def principal_for_emi(emi: float, annual_rate_pct: float, months: int) -> float:
    r = annual_rate_pct / 100 / 12
    return emi * (1 - (1 + r) ** -months) / r if r > 0 else emi * months


def _nice(v: float) -> float:
    return float(int(max(v, 0) // 5000) * 5000)


def _weekly_cv(dates: list, rev: list) -> Optional[float]:
    weekly: dict[date, float] = {}
    for day, amount in zip(dates, rev):
        day = day.date() if isinstance(day, datetime) else day
        sunday = day + timedelta(days=6 - day.weekday())
        weekly[sunday] = weekly.get(sunday, 0.0) + amount
    totals = [weekly[sunday] for sunday in sorted(weekly)]
    totals = totals[1:-1] if len(totals) > 2 else totals
    average = mean(totals) if totals else 0.0
    return stdev(totals) / average if len(totals) >= 6 and average > 0 else None


async def advisory_report(user_id: ObjectId, cash: Optional[float], lang: str) -> dict:
    t = _tr(lang)
    dr = await resolve_outlook_range(user_id, None, None)
    out = await compute_outlook(user_id, dr, 12, None, 0.0, "auto")
    rep, rows, ctx = out["report"], out["rows"], out["ctx"]
    fc, hist = rep["forecast"], rep["history"]
    summ = await summarize(user_id, dr)
    pos = await position_stats(user_id)
    prod = await analyze_products(user_id, 90, lang)
    losing = await loss_invoices(user_id, dr)

    f_months = ((ctx["f_end"] - ctx["f_start"]).days + 1) / 30.44
    avg_rev, avg_net = fc["revenue"] / f_months, fc["netProfit"] / f_months
    n_days = ctx["n"]
    net_margin = fc["netProfit"] / fc["revenue"] * 100 if fc["revenue"] > 0 else 0.0
    dues_ratio = summ["outstandingDue"] / summ["revenue"] * 100 if summ["revenue"] else 0.0
    cv = _weekly_cv(ctx["dates"], ctx["revenue"])
    dead_pct = prod["summary"]["deadStockPctOfInventory"]
    pay_ratio = pos["supplierPayables"] / avg_rev if avg_rev > 0 else 0.0
    gross_margin = hist["grossMarginPct"]
    loss_months = fc["lossMonths"]

    def chk(key, name, value, unit, passed, warned, note):
        return {"key": key, "name": name, "value": None if value is None else round(value, 2), "unit": unit,
                "status": "info" if value is None else "pass" if passed else "warn" if warned else "fail", "note": note}

    checks = [
        chk("history", t("Track record (days of sales data)", "ট্র্যাক রেকর্ড (বিক্রির ডেটার দিন)"), n_days, "days", n_days >= 180, n_days >= 60,
            t("Banks usually want 6-12 months of records; forecasts are weaker with less.", "ব্যাংক সাধারণত ৬-১২ মাসের রেকর্ড চায়; কম ডেটায় পূর্বাভাস দুর্বল।")),
        chk("projected_profit", t("Projected 12-month net margin", "আগামী ১২ মাসের প্রক্ষেপিত নিট মার্জিন"), net_margin, "%", net_margin >= 5, net_margin >= -2,
            t("Loan instalments must come from profit; a loss means borrowing to pay the loan.", "কিস্তি লাভ থেকেই দিতে হয়; লোকসান মানে ঋণ শোধ করতে আবার ঋণ।")),
        chk("loss_months", t("Projected loss-making months (of 12)", "প্রক্ষেপিত লোকসানের মাস (১২-র মধ্যে)"), float(loss_months), "months", loss_months == 0, loss_months <= 3,
            t("Instalments fall due even in loss months.", "লোকসানের মাসেও কিস্তি দিতে হয়।")),
        chk("gross_margin", t("Gross margin", "মোট মার্জিন"), gross_margin, "%", gross_margin >= 15, gross_margin >= 8,
            t("A thin margin leaves little room to repay debt.", "কম মার্জিনে ঋণ শোধের জায়গা কম।")),
        chk("dues", t("Customer dues as % of sales", "বিক্রির তুলনায় গ্রাহকের বকেয়া %"), dues_ratio, "%", dues_ratio <= 15, dues_ratio <= 30,
            t("Money stuck with customers is cash you cannot use to repay.", "গ্রাহকের কাছে আটকে থাকা টাকা দিয়ে ঋণ শোধ করা যায় না।")),
        chk("volatility", t("Weekly sales volatility (CV)", "সাপ্তাহিক বিক্রির ওঠানামা (CV)"), cv, "ratio", cv is not None and cv <= 0.4, cv is not None and cv <= 0.8,
            t("Very uneven sales make fixed instalments risky.", "খুব অনিয়মিত বিক্রিতে নির্দিষ্ট কিস্তি ঝুঁকিপূর্ণ।")),
        chk("dead_stock", t("Dead stock as % of inventory value", "মজুদের মূল্যে অচল স্টকের %"), dead_pct, "%", dead_pct <= 10, dead_pct <= 25,
            t("Unsold stock locks up cash - clear it before borrowing.", "অবিক্রীত স্টক নগদ আটকে রাখে - ঋণ নেওয়ার আগে তা ছাড়ুন।")),
        chk("supplier_payables", t("Supplier payables vs monthly sales", "মাসিক বিক্রির তুলনায় সরবরাহকারীর পাওনা"), pay_ratio, "x monthly sales", pay_ratio <= 1.0, pay_ratio <= 2.0,
            t("Large unpaid supplier balances already act as debt.", "সরবরাহকারীর বড় বকেয়া ইতিমধ্যেই ঋণের মতো।")),
    ]
    by = {c["key"]: c for c in checks}
    hard_fail = (by["projected_profit"]["status"] == "fail" or by["loss_months"]["status"] == "fail" or avg_net <= 0
                 or by["history"]["status"] == "fail")  # under 60 days: no track record for a lender or for the model
    fails = [c for c in checks if c["status"] == "fail"]
    warns = [c for c in checks if c["status"] == "warn"]
    if hard_fail:
        code = "not_recommended"
    elif fails or len(warns) >= 2 or by["history"]["status"] != "pass":
        code = "cautious"
    else:
        code = "advisable"

    reasons = [c["note"] + f" ({c['name']}: {c['value']}{'' if c['unit'] in ('ratio', 'days', 'months') else c['unit']})" for c in fails + warns if c["value"] is not None]
    if by["history"]["status"] == "fail" and avg_net > 0:
        reasons.insert(0, t(f"Only {n_days} days of records: lenders need a track record (typically 6-12 months) and the forecast is not yet reliable.",
                            f"মাত্র {n_days} দিনের রেকর্ড: ঋণদাতার ট্র্যাক রেকর্ড (সাধারণত ৬-১২ মাস) লাগে এবং পূর্বাভাস এখনো নির্ভরযোগ্য নয়।"))
    if avg_net <= 0:
        reasons.insert(0, t(f"Projected average monthly net profit is {fmt(avg_net)} - there is no surplus to pay instalments.",
                            f"প্রক্ষেপিত গড় মাসিক নিট লাভ {fmt(avg_net)} - কিস্তি দেওয়ার মতো উদ্বৃত্ত নেই।"))
    headline = {
        "not_recommended": t("Taking a loan now is NOT recommended: projected sustained loss / no repayment surplus. Fix the items below first.",
                             "এখন ঋণ নেওয়া উচিত নয়: টানা লোকসান বা কিস্তির উদ্বৃত্ত নেই বলে প্রক্ষেপণ। আগে নিচের বিষয়গুলো ঠিক করুন।"),
        "cautious": t("A loan is possible but be CAUTIOUS: borrow only a small amount for productive use and fix the warnings first.",
                      "ঋণ সম্ভব, তবে সতর্ক থাকুন: উৎপাদনশীল কাজে অল্প নিন এবং আগে সতর্কতাগুলো ঠিক করুন।"),
        "advisable": t("A loan is ADVISABLE: projected profit comfortably supports repayment. Borrow for growth, not for losses.",
                       "ঋণ নেওয়া যুক্তিসংগত: প্রক্ষেপিত লাভে স্বচ্ছন্দে কিস্তি মিটবে। প্রবৃদ্ধির জন্য নিন, লোকসান ঢাকতে নয়।"),
    }[code]

    # ---- fix-first list (ordered by impact)
    fix = []
    if avg_net <= 0 or by["projected_profit"]["status"] == "fail":
        top_exp = ctx["expenses"]["categories"][0] if ctx["expenses"]["categories"] else None
        fix.append(t(f"Stop the projected loss: cut monthly expenses (largest: {top_exp['category']} {fmt(top_exp['total'])})" if top_exp else "Stop the projected loss: cut monthly expenses and raise margins",
                     f"প্রক্ষেপিত লোকসান থামান: মাসিক খরচ কমান (সবচেয়ে বড়: {top_exp['category']} {fmt(top_exp['total'])})" if top_exp else "প্রক্ষেপিত লোকসান থামান: খরচ কমান ও মার্জিন বাড়ান"))
    if losing["count"] > 0:
        fix.append(t(f"Stop {losing['count']} below-cost sales (lost {fmt(-losing['loss'])}); set minimum selling prices.", f"কেনা দামের নিচে {losing['count']}টি বিক্রি বন্ধ করুন (ক্ষতি {fmt(-losing['loss'])}); ন্যূনতম বিক্রয়মূল্য ঠিক করুন।"))
    if by["dues"]["status"] != "pass":
        fix.append(t(f"Collect customer dues ({fmt(summ['outstandingDue'])}, {dues_ratio:.0f}% of sales) before borrowing.", f"ঋণের আগে গ্রাহকের বকেয়া ({fmt(summ['outstandingDue'])}, বিক্রির {dues_ratio:.0f}%) আদায় করুন।"))
    if by["dead_stock"]["status"] != "pass":
        fix.append(t(f"Clear dead/slow stock to free about {fmt(prod['summary']['cashReleasePotential'])} instead of borrowing.", f"ঋণের বদলে অচল/ধীর স্টক ছেড়ে প্রায় {fmt(prod['summary']['cashReleasePotential'])} নগদ মুক্ত করুন।"))
    if by["gross_margin"]["status"] != "pass":
        fix.append(t(f"Lift gross margin from {gross_margin:.1f}% toward {prod['target_margin']:.0f}% (reprice weak products).", f"মোট মার্জিন {gross_margin:.1f}% থেকে {prod['target_margin']:.0f}%-এর দিকে তুলুন (দুর্বল পণ্যের দাম ঠিক করুন)।"))
    if by["history"]["status"] != "pass":
        fix.append(t("Keep recording every sale and deposit sales into a bank/mobile-wallet account - banks lend on statement history.", "প্রতিটি বিক্রি রেকর্ড করুন এবং বিক্রির টাকা ব্যাংক/মোবাইল ওয়ালেটে জমা দিন - ব্যাংক স্টেটমেন্ট ইতিহাসের উপর ঋণ দেয়।"))
    if by["supplier_payables"]["status"] != "pass":
        fix.append(t(f"Reduce supplier payables ({fmt(pos['supplierPayables'])}) - agree a payment schedule.", f"সরবরাহকারীর পাওনা ({fmt(pos['supplierPayables'])}) কমান - পরিশোধের সময়সূচি ঠিক করুন।"))

    # ---- eligibility (indicative): min(affordable by repayment capacity, ~2 months of average sales)
    surplus = max(0.0, avg_net)
    emi_cap = 0.5 * surplus  # keep half of the surplus as buffer (DSCR ~2.0)
    turnover_cap = 2.0 * avg_rev
    options, best_max = [], 0.0
    for o in LOAN_OPTIONS:
        if code == "not_recommended" or (code == "cautious" and o["minVerdict"] == "advisable"):
            continue
        cap = min(principal_for_emi(emi_cap, o["estimateRatePct"], o["estimateTenureMonths"]), turnover_cap, o["maxPrincipalHint"] or float("inf"))
        mx = _nice(cap if code == "advisable" else cap * 0.5)
        if mx <= 0:
            continue
        best_max = max(best_max, mx)
        tx = o["text"]["bn" if lang == "bn" else "en"]
        options.append({
            "id": o["id"], **tx, "ratePctRange": [o["ratePctMin"], o["ratePctMax"]],
            "indicativeEligibleRange": {"min": _nice(mx * 0.25), "max": mx, "currency": "BDT"},
            "sizingAssumptions": {"ratePct": o["estimateRatePct"], "tenureMonths": o["estimateTenureMonths"], "maxMonthlyInstalment": round(emi_cap, 0)},
            "estimatedMonthlyInstalmentAtMax": round(mx * (o["estimateRatePct"] / 1200) / (1 - (1 + o["estimateRatePct"] / 1200) ** -o["estimateTenureMonths"]), 0),
        })
    options.sort(key=lambda x: x["ratePctRange"][1])

    use_of_funds = []
    if code != "not_recommended":
        restock = sum(r["reorderCost"] for r in prod["top"] if r["action"] == "RESTOCK")
        if restock > 0:
            use_of_funds.append({"title": t("Restock fast, high-margin products", "দ্রুত বিক্রি ও বেশি মার্জিনের পণ্য আবার কিনুন"), "amountHint": _nice(min(restock, best_max or restock)),
                                 "why": t("Directly turns into sales you can already see in your data.", "আপনার ডেটাতেই দেখা যাওয়া বিক্রিতে সরাসরি রূপ নেয়।")})
        nxt = festivals.events_between(prod["today"], prod["today"] + timedelta(days=120))
        if nxt:
            e = nxt[0]
            use_of_funds.append({"title": t(f"Festival stock for {e['name']} ({e['start']})", f"{e['name']}-এর উৎসব স্টক ({e['start']})"), "amountHint": None,
                                 "why": t("Size it from your own last-festival uplift (see forecast) - borrow only what the extra sales will repay within the festival window.",
                                          "আপনার আগের উৎসবের বিক্রি বৃদ্ধি দেখে অঙ্ক ঠিক করুন - যতটা উৎসবের বাড়তি বিক্রি থেকেই শোধ হবে ততটাই নিন।")})
        use_of_funds.append({"title": t("Do NOT use the loan to cover operating losses, old supplier dues or dead stock", "ঋণ দিয়ে চলমান লোকসান, পুরনো সরবরাহকারীর বকেয়া বা অচল স্টক ঢাকবেন না"), "amountHint": None,
                             "why": t("That adds debt without adding sales.", "এতে বিক্রি না বেড়ে শুধু ঋণ বাড়ে।")})

    roadmap = [
        {"phase": t("Next 30 days", "আগামী ৩০ দিন"), "steps": [
            *( [t(f"Collect dues: target below 15% of sales (now {dues_ratio:.0f}%).", f"বকেয়া আদায়: লক্ষ্য বিক্রির ১৫%-এর নিচে (এখন {dues_ratio:.0f}%)।")] if dues_ratio > 15 else [] ),
            *( [t(f"Clear dead/slow stock to release ~{fmt(prod['summary']['cashReleasePotential'])}.", f"অচল/ধীর স্টক ছেড়ে ~{fmt(prod['summary']['cashReleasePotential'])} নগদ মুক্ত করুন।")] if prod["summary"]["cashReleasePotential"] > 0 else [] ),
            *( [t(f"Fix pricing on {losing['count']} below-cost invoices' products.", f"{losing['count']}টি কেনা-দামের-নিচের ইনভয়েসের পণ্যের দাম ঠিক করুন।")] if losing["count"] else [] ),
            t("Record every sale and expense daily - forecasts sharpen with each week of data.", "প্রতিদিন প্রতিটি বিক্রি ও খরচ রেকর্ড করুন - প্রতি সপ্তাহের ডেটায় পূর্বাভাস আরও ভালো হয়।"),
        ]},
        {"phase": t("30-90 days", "৩০-৯০ দিন"), "steps": [
            t(f"Raise gross margin from {gross_margin:.1f}% toward {prod['target_margin']:.0f}%: reprice weak items, negotiate supplier prices.", f"মোট মার্জিন {gross_margin:.1f}% থেকে {prod['target_margin']:.0f}%-এ তুলুন: দুর্বল পণ্যের দাম ঠিক করুন, সরবরাহকারীর সাথে দরকষাকষি করুন।"),
            t("Restock and display the top high-margin products; stop reordering weak ones (see product-insights).", "বেশি মার্জিনের সেরা পণ্য কিনুন ও সামনে সাজান; দুর্বল পণ্য আর কিনবেন না (product-insights দেখুন)।"),
            t("Plan stock and promotions ahead of the next festival's shopping window.", "পরবর্তী উৎসবের কেনাকাটার সময়ের আগে স্টক ও প্রচারের পরিকল্পনা করুন।"),
            *( [t("Run offers on your weakest weekday to lift volume.", "বিক্রি বাড়াতে সবচেয়ে দুর্বল বারে অফার দিন।")] if (cv or 0) > 0.4 else [] ),
        ]},
        {"phase": t("3-12 months", "৩-১২ মাস"), "steps": [
            t("Build 6-12 months of clean sales records and bank/mobile-wallet deposits to qualify for cheaper CMSME refinance loans.", "সস্তা সিএমএসএমই রিফাইন্যান্স ঋণের যোগ্য হতে ৬-১২ মাসের পরিষ্কার বিক্রির রেকর্ড ও ব্যাংক/মোবাইল ওয়ালেট জমা তৈরি করুন।"),
            t("Expand the product lines that already show high margin and fast turnover.", "যে পণ্যে ইতিমধ্যে বেশি মার্জিন ও দ্রুত বিক্রি দেখা যাচ্ছে তার লাইন বাড়ান।"),
            t("Review expenses monthly; keep total expenses below ~60% of gross profit.", "প্রতি মাসে খরচ পর্যালোচনা করুন; মোট খরচ মোট লাভের ~৬০%-এর নিচে রাখুন।"),
            t("Re-check this advisory every month - the verdict updates as your data grows.", "প্রতি মাসে এই পরামর্শ আবার দেখুন - ডেটা বাড়লে সিদ্ধান্ত বদলায়।"),
        ]},
    ]

    return clean({
        "success": True, "generatedAt": datetime.now(TZ),
        "loanSuitability": {
            "verdict": code, "headline": headline, "reasons": reasons, "fixFirst": fix,
            "suggestedBorrowCeiling": best_max if code != "not_recommended" else 0.0,
            "confidence": rep["model"]["confidence"],
            "confidenceNote": t("Based on a projection; with little history treat it as indicative.", "এটি প্রক্ষেপণভিত্তিক; ইতিহাস কম হলে আনুমানিক ধরুন।"),
        },
        "health": {
            "projectedMonthlyRevenue": avg_rev, "projectedMonthlyNetProfit": avg_net, "projected12MonthNetProfit": fc["netProfit"],
            "verdict12Months": fc["verdict"], "lossMonths": loss_months, "grossMarginPct": gross_margin,
            "monthlyRepaymentCapacity": emi_cap, "customerDues": summ["outstandingDue"], "supplierPayables": pos["supplierPayables"],
            "inventoryAtCost": pos["inventoryAtCost"], "weeklySalesVolatilityCV": None if cv is None else round(cv, 2),
            "statementVolume": {"avgMonthlySalesLast12Months": hist["avgMonthlyRevenue"], "daysOfRecords": n_days},
            "cashFlowRunway": compute_runway(avg_net, summ["outstandingDue"], pos, cash, lang),
        },
        "checks": checks,
        "loanOptions": {
            "data": options,
            "note": (t("Options are listed only when a loan is advisable or cautious.", "ঋণ নেওয়া যুক্তিসংগত বা সতর্কভাবে সম্ভব হলেই বিকল্প দেখানো হয়।") if options else
                     t("No loan options listed: a loan is not recommended right now. Fix the items above; options appear once the verdict improves.",
                       "কোনো ঋণের বিকল্প দেখানো হচ্ছে না: এখন ঋণ নেওয়া উচিত নয়। উপরের বিষয়গুলো ঠিক করুন; সিদ্ধান্ত ভালো হলে বিকল্প দেখাবে।")),
            "eligibilityMethod": t("Indicative size = min(affordable principal when instalments use at most 50% of projected monthly surplus, ~2 months of average sales); halved when verdict is cautious. It is NOT a bank's decision.",
                                   "আনুমানিক অঙ্ক = min(প্রক্ষেপিত মাসিক উদ্বৃত্তের সর্বোচ্চ ৫০% কিস্তিতে শোধযোগ্য মূল ঋণ, গড় বিক্রির ~২ মাস); সতর্ক সিদ্ধান্তে অর্ধেক। এটা ব্যাংকের সিদ্ধান্ত নয়।"),
            "documentsTypicallyNeeded": DOCUMENTS["bn" if lang == "bn" else "en"],
            "marketDataAsOf": AS_OF, "sources": SOURCES, "disclaimer": DISCLAIMER["bn" if lang == "bn" else "en"],
        },
        "suggestedUseOfFunds": use_of_funds,
        "growthRoadmap": roadmap,
    })
