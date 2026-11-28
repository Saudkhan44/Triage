from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI

from app.config import Settings, get_settings
from app.llm import GroqClient, RetryingClient
from app.logging_config import setup_logging
from app.middleware import RequestContextMiddleware
from fastapi.middleware.cors import CORSMiddleware
from app.routes.triage import router as triage_router
from app.security import BodySizeLimitMiddleware, build_security


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    setup_logging(settings.log_level)
    security = build_security(settings)   # may refuse to start (prod without keys)

    # Built ONCE here, shared by every request (it reuses network connections).
    # Creating it does not call the network, so it is safe even in tests.
    groq = GroqClient(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await groq.aclose()          # closed cleanly when the server stops

    app = FastAPI(title=settings.app_name, version=settings.app_version, lifespan=lifespan)
    app.state.llm_client = RetryingClient(groq, max_retries=settings.llm_max_retries)
    app.state.security = security                  # keys, limits, deadline: read by the checks
    # Added first = innermost. The last one added runs first on the way in.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(RequestContextMiddleware)   # request id + one log line per request
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ],
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "X-API-Key",
        ],
        expose_headers=["X-Request-ID", "Retry-After"],
    )
    
    @app.get("/health", tags=["system"])
    async def health() -> dict:
        return {
            "status": "ok",
            "service": settings.app_name,
            "version": settings.app_version,
            "environment": settings.environment,
        }

    # All business endpoints live under /v1 so we can add /v2 without breaking clients.
    v1 = APIRouter(prefix="/v1")
    v1.include_router(triage_router)
    app.include_router(v1)
    return app


app = create_app()