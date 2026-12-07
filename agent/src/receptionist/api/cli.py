"""receptionist-api commands: serve the Brain API, or export its OpenAPI schema."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from receptionist.api.app import create_app
from receptionist.api.composition import ApiSettings, build_api, null_deps


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="The AI Call Screener Brain API.")
    commands = result.add_subparsers(dest="command", required=True)
    serve_command = commands.add_parser("serve", help="Serve the API over HTTP.")
    serve_command.add_argument("--host", default="127.0.0.1")
    serve_command.add_argument("--port", type=int, default=8000)
    export_command = commands.add_parser(
        "export-openapi", help="Write the OpenAPI schema as JSON (needs no database)."
    )
    export_command.add_argument("path", type=Path)
    return result


# An open tab's SSE stream ends only when the lifespan stops the change feed, which runs after
# uvicorn's connection drain: without a bound, Ctrl-C with a tab open would wait forever.
GRACEFUL_SHUTDOWN_SECONDS = 5


def server_config(app: FastAPI, host: str, port: int) -> uvicorn.Config:
    """Exactly one process, whatever WEB_CONCURRENCY says (uvicorn reads it): request-limit
    windows and typed calls live in this process's memory (Plan 3d)."""
    return uvicorn.Config(
        app,
        host=host,
        port=port,
        workers=1,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )


async def serve(host: str, port: int) -> None:
    app, close = await build_api(ApiSettings.from_environment())
    try:
        await uvicorn.Server(server_config(app, host, port)).serve()
    finally:
        await close()


def export_openapi(output_path: Path) -> None:
    schema = create_app(null_deps()).openapi()
    output_path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main() -> None:
    args = parser().parse_args()
    if args.command == "serve":
        asyncio.run(serve(args.host, args.port))
    elif args.command == "export-openapi":
        export_openapi(args.path)
    else:
        raise ValueError(f"command: unknown receptionist-api command {args.command!r}")
