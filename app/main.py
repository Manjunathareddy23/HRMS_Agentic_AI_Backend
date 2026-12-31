import logging
import threading
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from . import workers
from .api import auth, operations, projects, real_auth, tickets, views
from .config import get_settings
from .db import SessionLocal, init_db
from .errors import AppError
from .privacy import mask_pii

log = logging.getLogger("hiredesk")
request_id_var: ContextVar[str] = ContextVar("request_id", default="")


class MaskingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = mask_pii(record.getMessage()), ()
        rid = request_id_var.get("")
        if rid:
            record.msg = f"[{rid[:12]}] {record.msg}"
        return True


def configure_telemetry() -> None:
    provider = TracerProvider(resource=Resource.create({"service.name": "hiredesk-api"}))
    if get_settings().otel_exporter_otlp_endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        endpoint = f"{get_settings().otel_exporter_otlp_endpoint.rstrip('/')}/v1/traces"
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(MaskingFilter())
    configure_telemetry()
    init_db()

    # Create the admin user (and base policies) if they don't exist yet.
    from .seed import seed_base
    with SessionLocal() as db:
        seed_base(db)
    log.info("Base seed complete (admin account ensured).")

    stop = threading.Event()
    if not get_settings().redis_url:
        workers.start_local_scheduler(stop)
    yield
    stop.set()
    workers.shutdown()


app = FastAPI(title="HireDesk API", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware, allow_origins=[o.strip() for o in get_settings().cors_origins.split(",") if o.strip()],
    allow_methods=["GET", "POST", "PATCH", "PUT", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    rid = request.headers.get("X-Request-ID", uuid.uuid4().hex[:16])
    request_id_var.set(rid)
    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    return response


@app.exception_handler(AppError)
async def app_error(_request: Request, exc: AppError):
    return JSONResponse({"detail": exc.detail, "next_step": exc.next_step}, status_code=exc.status, headers=exc.headers)


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    log.error("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse({"detail": "Something went wrong on our side.",
                         "next_step": "Try again. If it keeps happening, contact HR support."}, status_code=500)


for module in (auth, real_auth, tickets, views, projects, operations):
    app.include_router(module.router, prefix="/api")
