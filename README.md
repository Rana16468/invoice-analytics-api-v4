# AI Business Forecasting & Advisory API (FastAPI + MongoDB)

Exactly **3 GET endpoints** under `/api/v1/predict`. Every request needs a JWT; the `userId` inside the token scopes
**every** database query (invoices, items, products, expenses, supplier transactions) - no data is ever mixed across users.

## Run (Windows 11 / PowerShell)
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env      # then fill DATABASE_URL and JWT_ACCESS_SECRET
uvicorn app.main:app --reload
```
Swagger: http://localhost:8000/docs (click **Authorize**, paste the token). Deploy on **Render** with `render.yaml`
(set `DATABASE_URL` and `JWT_ACCESS_SECRET` in the dashboard; `render.yaml` pins Python 3.12.7 and uses the single-threaded
start command `OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 uvicorn app.main:app --host 0.0.0.0 --port $PORT`).
The forecasting libraries load only when a forecast is first requested, Pandas is not required, and the per-process model
cache is bounded to eight results. Scikit-learn remains required for the existing forecast models (and installs SciPy as
a dependency); NumPy remains required by the forecasting and festival feature calculations.

## Auth
`Authorization: Bearer <access token>` (the `Bearer ` prefix is optional). Signed with `JWT_ACCESS_SECRET` (the same secret your Node app uses).
The user id is read from claim `id` / `userId` / `user_id` / `_id` / `sub` (or `JWT_USER_ID_CLAIM`). Errors: `401` missing/invalid/expired token,
`422` bad query value or no sales yet, `500` unexpected (logged server-side).

## Common query params
| Param | Where | Meaning |
|---|---|---|
| `lang` | all | `en` (default) or `bn` - language of messages/advice |
| `page`, `limit` | product-insights | pagination of potentially large product lists (default 1 / 10, max limit 100) |
| `cash` | sales-forecast, advisory | optional cash on hand (BDT) for an exact survival runway |
| `days` | product-insights | optional look-back window 7-365; omitted means all available history |

## 1. `GET /api/v1/predict/sales-forecast`
- `tomorrow`: expected sales + lower/upper (~90 % interval from back-tested errors; wider heuristic range on sparse data)
- `next30Days`: `total {expected, low, high}` + all 30 fixed daily rows in `data[]` (date, expected, lower, upper, festivals)
- `next12Months`: `verdict` (PROFIT / LOSS / BREAK_EVEN) + message, `totals`, all forecast months in `data[]`
  (revenue, gross profit, expenses, net profit with low/high, cumulative, status, festivals). Net profit = revenue x (1 - product cost ratio) - expenses
- `survivalRunway`: `status` (SUSTAINABLE / WATCH / AT_RISK / CRITICAL), `monthlyBurn`, `months`, `years`, `availableFunds` + basis.
  Funds = `cash` if given, else *estimated* inventory at cost + customer dues - supplier payables
- `charts.daily` (last 60 days actual + today..+30 predicted) and `charts.monthly` (history + 12 months): `labels`, `datasets` (arrays aligned to labels, `null` where not applicable), `festivalMarkers`
- `dataQuality`, `model` (selected model, back-test error, confidence, festival groups learned, cache flag)

## 2. `GET /api/v1/predict/product-insights`
- `summary`: margins, inventory value at cost, dead/slow stock value, `cashReleasePotential`, target margin
- `topProducts` (paginated): high-profit/high-margin sellers with `action` = RESTOCK (+ `reorderQty`, `reorderCost`) or PUSH, `coverDays`, predicted next-month units
- `weakProducts` (paginated): `issue` = LOSS_MAKING / DEAD_STOCK / SLOW_MOVING / LOW_MARGIN, `action`
  (RETURN_TO_SUPPLIER, DISCOUNT_CLEARANCE with `suggestedClearancePrice`, REPRICE with `suggestedMinPrice`, STOP_REORDER...), `valueTiedUp`
- `nextMonthActions`: prioritised, number-backed to-do list
- Product sales, cost, margin, normalized-name grouping, and ranking follow the Node.js analytics rules. Stock is purchased quantity less active invoice-item sales; item revenue is scaled to the invoice total, falling back to cost share and then quantity share.
- `days` limits the analysis window when provided; without it, product sales use all available history. Top products use Node's 10% margin flag and profit ranking.

## 3. `GET /api/v1/predict/growth-and-loan-advisory`
- `loanSuitability.verdict`: `advisable` / `cautious` / `not_recommended` + `headline`, `reasons`, `fixFirst`, `suggestedBorrowCeiling`
- `checks[]`: track record, projected margin, loss months, gross margin, dues, volatility, dead stock, supplier payables (pass / warn / fail / info)
- `loanOptions` (only when a loan is advisable or cautious): Bangladesh Bank CMSME refinance (<= 9 %), concessional 7 % schemes,
  commercial bank SME loans (~12-16 %), MFI micro-loans (<= ~24 %) - each with rate range, tenure notes, **indicative eligible range**,
  est. instalment, documents typically needed, sources and `marketDataAsOf`. **Edit `app/loan_catalog.py` when rates/policies change.**
- Eligible range = min(principal repayable when instalments use <= 50 % of projected monthly surplus, ~2 months of average sales); halved when "cautious". Not a bank decision.
- `health`, `suggestedUseOfFunds`, `growthRoadmap` (30 days / 30-90 days / 3-12 months)

## How the forecasting works
- Daily sales are aggregated in MongoDB (aggregation pipelines) per user, then modelled with NumPy / scikit-learn.
- **Cold start** (< ~86 days): recent level x shrunk weekday pattern with a wide interval (`confidence: low`). From ~3 months: calendar models
  (weekday, festival features, damped trend; month-of-year once >= 1 year) - Ridge, Gradient Boosting, ensemble, weekday-level, moving average - chosen by rolling back-test per account.
- **Festivals** (Bangladesh + global): Eid ul-Fitr, Eid ul-Adha, Pohela Boishakh, Durga Puja, Christmas, public holidays, Valentine's, Pohela Falgun, 11.11, Black Friday, 12.12, New Year's Eve, each with a shopping window.
  A festival's effect is learned **only if it appears in that user's own history** - nothing is invented.
- Retrains automatically whenever the user's data changes (results are cached per user + data fingerprint).
- Prophet / Statsmodels are intentionally not used: scikit-learn calendar models are lighter for a 512 MB free instance.

## Notes
- Collections used: `invoices`, `invoice_items`, `supplier_products` (`PRODUCTS_COLLECTION`), `supplier_transactions`, `expenses`. MongoDB 5.0+ (`$dateTrunc`).
- History is counted up to yesterday; today's partial sales are not used for training.
- Forecasts are statistical estimates, and loan information is indicative - confirm with the bank.
