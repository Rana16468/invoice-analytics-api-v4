import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _split(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


@dataclass(frozen=True)
class Settings:
    database_url: str = os.getenv("DATABASE_URL", "")
    db_name: str = os.getenv("DB_NAME", "")
    jwt_access_secret: str = os.getenv("JWT_ACCESS_SECRET", "")
    jwt_user_claim: str = os.getenv("JWT_USER_ID_CLAIM", "")
    timezone: str = os.getenv("TIMEZONE", "Asia/Dhaka")
    cors_origins: tuple = tuple(_split(os.getenv("CORS_ORIGINS", "*")))
    products_collection: str = os.getenv("PRODUCTS_COLLECTION", "supplier_products")
    product_price_field: str = os.getenv("PRODUCT_PRICE_FIELD", "price")
    product_name_field: str = os.getenv("PRODUCT_NAME_FIELD", "productName")


settings = Settings()
