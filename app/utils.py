from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from math import ceil
from typing import Any, Optional
from zoneinfo import ZoneInfo

from bson import ObjectId
from fastapi import HTTPException, Query

from .config import settings

TZ = ZoneInfo(settings.timezone)
UTC = timezone.utc
MAX_RANGE_DAYS = 3660


class Interval(str, Enum):
    day = "day"
    week = "week"
    month = "month"
    year = "year"


class Order(str, Enum):
    asc = "asc"
    desc = "desc"


@dataclass(frozen=True)
class DateRange:
    start_date: date
    end_date: date  # inclusive
    start_utc: datetime
    end_utc: datetime  # exclusive


def make_range(start: date, end: date) -> DateRange:
    def local_midnight(d: date) -> datetime:
        return datetime.combine(d, time.min, tzinfo=TZ).astimezone(UTC)

    return DateRange(start, end, local_midnight(start), local_midnight(end + timedelta(days=1)))


def date_range(
    startDate: Optional[date] = Query(None, description="YYYY-MM-DD, inclusive. Default: endDate - 180 days"),
    endDate: Optional[date] = Query(None, description="YYYY-MM-DD, inclusive. Default: today"),
) -> DateRange:
    end = endDate or datetime.now(TZ).date()
    start = startDate or end - timedelta(days=180)
    if start > end:
        raise HTTPException(422, "startDate must be on or before endDate")
    if (end - start).days > MAX_RANGE_DAYS:
        raise HTTPException(422, f"Date range too large (max {MAX_RANGE_DAYS} days)")
    return make_range(start, end)


class Pagination:
    def __init__(
        self,
        page: int = Query(1, ge=1, description="Page number, starts at 1"),
        limit: int = Query(10, ge=1, le=100, description="Items per page (max 100)"),
    ):
        self.page, self.limit = page, limit
        self.skip = (page - 1) * limit


def pagination_meta(total: int, p: Pagination) -> dict:
    pages = ceil(total / p.limit) if total else 0
    return {
        "page": p.page,
        "limit": p.limit,
        "total": total,
        "totalPages": pages,
        "hasNext": p.page < pages,
        "hasPrev": p.page > 1,
    }


def slice_page(items: list, p: Pagination) -> list:
    return items[p.skip : p.skip + p.limit]


def clean(v: Any) -> Any:
    """Make Mongo output JSON friendly (ObjectId -> str, datetime -> local ISO)."""
    if isinstance(v, ObjectId):
        return str(v)
    if isinstance(v, datetime):
        return (v if v.tzinfo else v.replace(tzinfo=UTC)).astimezone(TZ).isoformat()
    if isinstance(v, dict):
        return {k: clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [clean(x) for x in v]
    if isinstance(v, float):
        return round(v, 2)
    return v


def envelope(data: list, total: int, p: Pagination, **extra: Any) -> dict:
    return clean({"success": True, **extra, "data": data, "pagination": pagination_meta(total, p)})


def pct_change(cur: float, prev: float) -> Optional[float]:
    return None if not prev else round((cur - prev) / abs(prev) * 100, 2)


def parse_object_id(value: str, name: str = "id") -> ObjectId:
    if not ObjectId.is_valid(value):
        raise HTTPException(422, f"Invalid {name}")
    return ObjectId(value)
