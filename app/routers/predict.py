from enum import Enum
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, Query

from .. import advisor
from ..auth import current_user_id
from ..utils import Pagination

router = APIRouter(prefix="/predict", tags=["Predict"])


class Lang(str, Enum):
    en = "en"
    bn = "bn"


@router.get("/sales-forecast", summary="Tomorrow / next 30 days / next 12 months forecast, profit-or-loss trend, survival runway, chart data")
async def sales_forecast(
    user_id: ObjectId = Depends(current_user_id),
    cash: Optional[float] = Query(None, ge=0, description="Optional: your current cash on hand. Used for the survival runway; otherwise it is estimated from inventory + dues - payables"),
    lang: Lang = Query(Lang.en, description="en | bn - language of the messages"),
):
    return await advisor.sales_forecast_report(user_id, cash, lang.value)


@router.get("/product-insights", summary="Top / high-margin products, weak & dead stock, next-month actions")
async def product_insights(
    user_id: ObjectId = Depends(current_user_id),
    p: Pagination = Depends(Pagination),
    days: Optional[int] = Query(None, ge=7, le=365, description="Optional look-back window; omitted means all available history"),
    lang: Lang = Query(Lang.en),
):
    return await advisor.product_insights_report(user_id, p, days, lang.value)


@router.get("/growth-and-loan-advisory", summary="Loan suitability verdict, Bangladesh SME loan options, growth roadmap")
async def growth_and_loan_advisory(
    user_id: ObjectId = Depends(current_user_id),
    cash: Optional[float] = Query(None, ge=0, description="Optional: your current cash on hand (for runway)"),
    lang: Lang = Query(Lang.en),
):
    return await advisor.advisory_report(user_id, cash, lang.value)
