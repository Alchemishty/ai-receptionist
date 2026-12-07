"""The API's error contract: every error body is `{"error": <code>, "detail": <message>}`."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping

import structlog
from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException as StarletteHTTPException

from receptionist.api.rate_limits import rate_limit_group
from receptionist.api.schemas import ErrorResponse

_log = structlog.get_logger()

_HTTP_ERROR_CODES = {404: "not_found", 405: "method_not_allowed"}


class ApiError(Exception):
    """A request the API refuses, rendered as `{"error": error, "detail": detail}`."""

    def __init__(
        self,
        status_code: int,
        error: str,
        detail: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(f"{status_code} {error}: {detail}")
        self.status_code = status_code
        self.error = error
        self.detail = detail
        self.headers = headers  # e.g. Retry-After on a 429


def error_response(
    status_code: int, error: str, detail: str, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=ErrorResponse(error=error, detail=detail).model_dump(),
        headers=headers,
    )


async def api_error(_request: Request, exception: ApiError) -> JSONResponse:
    return error_response(
        exception.status_code, exception.error, exception.detail, exception.headers
    )


async def rate_limited(request: Request, exception: Exception) -> JSONResponse:
    """SlowAPI's refusal as `{"error": "rate_limited", ...}` with a positive Retry-After."""
    if not isinstance(exception, RateLimitExceeded):
        raise exception
    limits = request.app.state.deps.rate_limits
    retry_after = 60 if limits is None else limits.retry_after_seconds(request)
    group = rate_limit_group(exception)
    return error_response(
        429,
        "rate_limited",
        f"too many {group} requests on this demo; try again in {retry_after} seconds",
        {"Retry-After": str(retry_after)},
    )


async def invalid_request(_request: Request, exception: RequestValidationError) -> JSONResponse:
    """Each problem as `query.limit: <message>`, naming the field and what is wrong with it."""
    problems = "; ".join(
        f"{'.'.join(str(part) for part in problem['loc'])}: {problem['msg']}"
        for problem in exception.errors()
    )
    return error_response(422, "invalid_request", problems)


async def http_error(_request: Request, exception: StarletteHTTPException) -> JSONResponse:
    """Routing errors (unknown path, wrong method) and raised HTTPExceptions, keeping their
    headers (e.g. `Allow` on 405)."""
    error = _HTTP_ERROR_CODES.get(exception.status_code, f"http_{exception.status_code}")
    return error_response(exception.status_code, error, str(exception.detail), exception.headers)


async def unhandled_error(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """HTTP middleware: a crash becomes a logged 500 JSON body naming only the exception type
    (no stack trace or row data). It runs inside CORS, so the browser can read the body."""
    try:
        return await call_next(request)
    except Exception as exception:
        error_type = type(exception).__name__
        _log.error(
            "api_unhandled_error",
            method=request.method,
            path=request.url.path,
            error_type=error_type,
            exc_info=exception,
        )
        return error_response(500, "internal_error", f"{error_type}: see server logs")
