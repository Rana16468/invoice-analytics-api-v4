import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from bson import ObjectId

from app import advisor, festivals, services
from app.utils import make_range


class FakeAggregate:
    def __init__(self, rows):
        self.rows = rows

    async def to_list(self, length=None):
        return self.rows if length is None else self.rows[:length]


class FakeCollection:
    def __init__(self, rows):
        self.rows = rows
        self.pipeline = None

    def aggregate(self, pipeline):
        self.pipeline = pipeline
        return FakeAggregate(self.rows)


class FakeDatabase:
    def __init__(self, invoices=None, products=None):
        self.invoices = FakeCollection(invoices or [])
        self.products = FakeCollection(products or [])

    def __getitem__(self, collection_name):
        if collection_name == "supplier_products":
            return self.products
        raise AssertionError(f"Unexpected collection: {collection_name}")


class ProductAggregationTests(unittest.IsolatedAsyncioTestCase):
    async def test_sales_pipeline_matches_node_revenue_and_grouping_rules(self):
        sale_date = datetime(2026, 3, 22, tzinfo=timezone.utc)
        db = FakeDatabase(
            invoices=[
                {
                    "_id": "cola",
                    "name": "Cola",
                    "productIds": ["a", "b"],
                    "units": 12,
                    "revenue": 120,
                    "cost": 72,
                    "lastSale": sale_date,
                    "unitCost": 6,
                }
            ]
        )
        with patch("app.services.get_db", return_value=db):
            result = await services.product_sales_stats(
                ObjectId(), make_range(date(2026, 1, 1), date(2026, 12, 31))
            )

        self.assertIn("cola", result)
        self.assertEqual(result["cola"]["productIds"], ["a", "b"])
        self.assertEqual(result["cola"]["unitCost"], 6)

        item_pipeline = db.invoices.pipeline[1]["$lookup"]["pipeline"]
        self.assertEqual(item_pipeline[0]["$match"]["isDeleted"], False)
        self.assertIn({"$match": {"p": {"$ne": None}}}, item_pipeline)

        sales_group = next(stage["$group"] for stage in db.invoices.pipeline if "$group" in stage)
        self.assertIn("$toLower", sales_group["_id"])
        revenue_switch = next(
            stage["$addFields"]["lineRevenue"]["$switch"]
            for stage in db.invoices.pipeline
            if "$addFields" in stage and "lineRevenue" in stage["$addFields"]
        )
        conditions = [branch["case"] for branch in revenue_switch["branches"]]
        self.assertEqual(
            conditions,
            [
                {"$gt": ["$itemsAmount", 0]},
                {"$gt": ["$invoiceCost", 0]},
                {"$gt": ["$invoiceQty", 0]},
            ],
        )

    async def test_catalog_stock_uses_active_invoice_items_and_groups_name_variants(self):
        db = FakeDatabase(
            products=[
                {
                    "name": "Tea",
                    "nameKey": "tea",
                    "productId": "a",
                    "bought": 10,
                    "purchaseValue": 100,
                    "stock": 6,
                    "stockValue": 60,
                    "date": datetime(2025, 1, 1, tzinfo=timezone.utc),
                },
                {
                    "name": " tea ",
                    "nameKey": "tea",
                    "productId": "b",
                    "bought": 20,
                    "purchaseValue": 240,
                    "stock": 16,
                    "stockValue": 192,
                    "date": datetime(2025, 2, 1, tzinfo=timezone.utc),
                },
            ]
        )
        with patch("app.services.get_db", return_value=db):
            result = await services.product_catalog(ObjectId())

        tea = result["tea"]
        self.assertEqual(tea["productIds"], ["a", "b"])
        self.assertEqual(tea["stock"], 22)
        self.assertEqual(tea["stockValueAtCost"], 252)
        self.assertEqual(tea["unitCost"], 340 / 30)
        self.assertEqual(tea["purchasedOn"], date(2025, 1, 1))
        self.assertEqual(tea["firstPurchase"], date(2025, 1, 1))

        lookup = db.products.pipeline[1]["$lookup"]
        self.assertEqual(lookup["from"], "invoice_items")
        self.assertEqual(lookup["pipeline"][0]["$match"]["isDeleted"], False)
        self.assertNotIn("sellingProducts", str(db.products.pipeline))


class ProductInsightTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_history_grouping_and_node_blue_threshold_are_applied(self):
        sales = {
            "cola": {
                "productIds": ["a", "b"],
                "name": "Cola",
                "units": 100,
                "revenue": 2000.0,
                "cost": 1500.0,
                "unitCost": 15.0,
                "lastSale": date(2025, 12, 31),
            },
            "soap": {
                "productIds": ["c"],
                "name": "Soap",
                "units": 100,
                "revenue": 1000.0,
                "cost": 920.0,
                "unitCost": 9.2,
                "lastSale": date(2025, 12, 31),
            },
        }
        catalog = {
            "cola": {
                "productIds": ["a", "b"],
                "name": "Cola",
                "stock": 10,
                "stockValueAtCost": 150.0,
                "unitCost": 15.0,
                "purchasedOn": date(2025, 11, 1),
            },
            "soap": {
                "productIds": ["c"],
                "name": "Soap",
                "stock": 20,
                "stockValueAtCost": 184.0,
                "unitCost": 9.2,
                "purchasedOn": date(2025, 11, 1),
            },
        }
        forecast_rows = [
            {"productId": "a", "name": "Cola", "predictedUnits": 5},
            {"productId": "b", "name": "Cola", "predictedUnits": 7},
            {"productId": "c", "name": "Soap", "predictedUnits": 3},
        ]
        today = datetime.now(advisor.TZ).date()
        history_start = today - timedelta(days=365)
        forecast_range = make_range(history_start, today - timedelta(days=1))
        with (
            patch("app.advisor.resolve_outlook_range", new=AsyncMock(return_value=forecast_range)),
            patch("app.advisor.product_sales_stats", new=AsyncMock(return_value=sales)) as sales_mock,
            patch("app.advisor.product_catalog", new=AsyncMock(return_value=catalog)),
            patch(
                "app.advisor.product_forecast",
                new=AsyncMock(return_value=({}, forecast_rows, len(forecast_rows))),
            ),
        ):
            result = await advisor.analyze_products(ObjectId(), None, "en")

        sales_mock.assert_awaited_once()
        self.assertIsNone(sales_mock.await_args.args[1])
        self.assertEqual(result["summary"]["windowDays"], 366)
        self.assertEqual([row["name"] for row in result["top"]], ["Cola"])
        self.assertEqual(result["top"][0]["productIds"], ["a", "b"])
        self.assertEqual(result["top"][0]["predictedNextMonthUnits"], 12)
        self.assertEqual(result["weak"][0]["issue"], "LOW_MARGIN")


class WeeklyVolatilityTests(unittest.TestCase):
    def test_weekly_cv_uses_completed_interior_sunday_buckets(self):
        start = date(2026, 1, 5)
        dates = [start + timedelta(days=7 * i) for i in range(8)]
        revenue = [100, 10, 20, 30, 40, 50, 60, 100]

        self.assertAlmostEqual(advisor._weekly_cv(dates, revenue), (350**0.5) / 35)


class FestivalCalendarTests(unittest.TestCase):
    def test_in_progress_event_is_included_and_cached_events_are_isolated(self):
        events = festivals.events_for_year(2026)
        eid = next(event for event in events if event["name"] == "Eid ul-Fitr")
        eid["name"] = "mutated"

        visible = festivals.events_between(date(2026, 3, 22), date(2026, 3, 22))
        self.assertIn("Eid ul-Fitr", [event["name"] for event in visible])

    def test_cached_feature_matrix_is_not_exposed_and_bad_ranges_fail(self):
        start, end = date(2026, 3, 20), date(2026, 3, 24)
        first = festivals.daily_matrix(start, end)
        first[0, :] = 999
        second = festivals.daily_matrix(start, end)
        self.assertFalse((second == 999).any())

        with self.assertRaises(ValueError):
            festivals.daily_matrix(end, start)
        with self.assertRaises(ValueError):
            festivals.events_between(end, start)
        with self.assertRaises(ValueError):
            festivals.bucket_matrix([start], "quarter")


if __name__ == "__main__":
    unittest.main()
