"""create_app: the FastAPI app over its ports, with JSON errors and CORS for the web app."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException as StarletteHTTPException

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import (
    ApiError,
    api_error,
    http_error,
    invalid_request,
    rate_limited,
    unhandled_error,
)
from receptionist.api.routes import (
    calls,
    events,
    health,
    memory,
    notices,
    onboarding,
    owner,
    reviews,
    rings,
    rules,
    simulator,
    speech,
    traces,
)

__all__ = ["ApiError", "create_app"]


def create_app(
    deps: ApiDeps,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
) -> FastAPI:
    app = FastAPI(title="AI Call Screener Brain API", lifespan=lifespan)
    app.state.deps = deps
    # Middleware added later wraps earlier middleware: CORS stays outermost, so even the
    # crash handler's 500 carries the CORS header.
    app.middleware("http")(unhandled_error)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[deps.web_origin],
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["content-type"],
        expose_headers=["Retry-After"],  # the browser shows how long a refused start waits
    )
    app.exception_handler(ApiError)(api_error)
    app.exception_handler(RateLimitExceeded)(rate_limited)
    app.exception_handler(RequestValidationError)(invalid_request)
    app.exception_handler(StarletteHTTPException)(http_error)
    app.include_router(rings.router, prefix="/api")
    app.include_router(notices.router, prefix="/api")
    app.include_router(owner.router, prefix="/api")
    app.include_router(simulator.router, prefix="/api")
    app.include_router(events.router, prefix="/api")
    app.include_router(health.router, prefix="/api")
    app.include_router(traces.router, prefix="/api")
    app.include_router(calls.router, prefix="/api")
    app.include_router(reviews.router, prefix="/api")
    app.include_router(rules.router, prefix="/api")
    app.include_router(memory.router, prefix="/api")
    app.include_router(speech.router, prefix="/api")
    app.include_router(onboarding.router, prefix="/api")
    return app
