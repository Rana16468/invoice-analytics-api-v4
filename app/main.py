import logging
from contextlib import asynccontextmanager

import helpers.date_helper
import helpers.file_helper
import helpers.string_helper
import helpers.validation_helper

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from .config import settings
from .db import close_db
from .routers import predict

log = logging.getLogger("api")


@asynccontextmanager
async def lifespan(_: FastAPI):
    missing = [k for k, v in (("DATABASE_URL", settings.database_url), ("JWT_ACCESS_SECRET", settings.jwt_access_secret)) if not v]
    if missing:
        raise RuntimeError(f"Missing env vars: {', '.join(missing)}")
    try:
        yield
    finally:
        close_db()


app = FastAPI(
    title="AI Business Forecasting & Advisory API",
    version="2.0.0",
    description="Three GET endpoints under /api/v1/predict. Auth: `Authorization: Bearer <access token>` (the prefix is optional). All data is scoped to the userId inside the token.",
    lifespan=lifespan,
)
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins),
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["*"],
)

api = APIRouter(prefix="/api/v1")

@app.get("/")
def health_check():
    return {"status": "ok"}


api.include_router(predict.router)
app.include_router(api)


@app.exception_handler(HTTPException)
async def http_error(_: Request, exc: HTTPException):
    return JSONResponse({"success": False, "message": exc.detail}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError):
    errors = [{"field": ".".join(str(x) for x in e["loc"][1:]), "message": e["msg"]} for e in exc.errors()]
    return JSONResponse({"success": False, "message": "Validation failed", "errors": errors}, status_code=422)


@app.exception_handler(Exception)
async def unhandled(_: Request, exc: Exception):
    log.exception("Unhandled error", exc_info=exc)
    return JSONResponse({"success": False, "message": "Internal server error"}, status_code=500)
