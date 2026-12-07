"""Public-demo guardrail settings shared by the API and voice worker composition roots
(Plan 3d). Locally the guardrails are off unless DEMO_LIMITS_ENABLED=true; public mode
refuses to start without them."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass

from receptionist.core.call_admission import AdmissionConfig
from receptionist.database.composition import AppEnvironment, app_environment

DEFAULT_MAX_CONCURRENT_CALLS = 2
DEFAULT_VOICE_TICKET_TTL_SECONDS = 60.0
DEFAULT_VOICE_IDLE_PROCESSES = 2  # prewarmed job processes (the SDK's production default is 8)
DEFAULT_VOICE_DRAIN_SECONDS = 630  # longer than a 600 s call plus its goodbye and cleanup
DEFAULT_VOICE_AGENT_WAIT_SECONDS = 30  # the browser gives up on an agent that never joins
CAPACITY_RETRY_AFTER_SECONDS = 30  # Retry-After when only active calls hold the slots
# Aggregate request limits per paid route group (SlowAPI strings); RATE_LIMIT_<GROUP> overrides.
DEFAULT_RATE_LIMITS: Mapping[str, str] = {
    "call_starts": "6/minute;60/hour",
    "typed_turns": "60/minute;1200/hour",
    "rule_parsing": "10/minute;60/hour",
    "speech_previews": "20/minute;120/hour",
    "contact_work": "3/minute;10/hour",
}


@dataclass(frozen=True)
class DeploymentSettings:
    app_environment: AppEnvironment
    admission: AdmissionConfig | None  # None: no call cap (local default only)
    rate_limits: Mapping[str, str] | None = None  # by group name; None: no request limits
    voice_agent_wait_seconds: int = DEFAULT_VOICE_AGENT_WAIT_SECONDS  # in every mode
    voice_idle_processes: int = DEFAULT_VOICE_IDLE_PROCESSES
    voice_drain_seconds: int = DEFAULT_VOICE_DRAIN_SECONDS

    @property
    def voice_ticket_ttl_seconds(self) -> float | None:
        return None if self.admission is None else self.admission.pending_ttl_seconds

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] = os.environ) -> DeploymentSettings:
        environment = app_environment(environ)
        stray = sorted(name for name in environ if name.startswith("RATELIMIT_"))
        if stray:
            # SlowAPI reads these itself and they can disable or reroute every limit.
            raise ValueError(
                f"{', '.join(stray)}: SlowAPI settings are not supported; remove them and"
                " configure RATE_LIMIT_<GROUP> instead"
            )
        enabled = _flag(environ, "DEMO_LIMITS_ENABLED")
        agent_wait = _positive_int(
            environ, "VOICE_AGENT_WAIT_SECONDS", DEFAULT_VOICE_AGENT_WAIT_SECONDS
        )
        idle = _positive_int(environ, "VOICE_IDLE_PROCESSES", DEFAULT_VOICE_IDLE_PROCESSES)
        drain = _positive_int(environ, "VOICE_DRAIN_SECONDS", DEFAULT_VOICE_DRAIN_SECONDS)
        if environment is AppEnvironment.PUBLIC_DEMO and not enabled:
            raise ValueError("DEMO_LIMITS_ENABLED: must be true when APP_ENV=public_demo")
        if not enabled:
            return cls(
                environment,
                None,
                voice_agent_wait_seconds=agent_wait,
                voice_idle_processes=idle,
                voice_drain_seconds=drain,
            )
        ticket_ttl = _positive_seconds(
            environ, "VOICE_TICKET_TTL_SECONDS", DEFAULT_VOICE_TICKET_TTL_SECONDS
        )
        if agent_wait > ticket_ttl:
            raise ValueError(
                f"VOICE_AGENT_WAIT_SECONDS: {agent_wait} exceeds VOICE_TICKET_TTL_SECONDS"
                f" ({ticket_ttl:g}); the browser would wait on a ticket that has lapsed"
            )
        return cls(
            environment,
            AdmissionConfig(
                _positive_int(environ, "MAX_CONCURRENT_CALLS", DEFAULT_MAX_CONCURRENT_CALLS),
                _positive_seconds(
                    environ, "VOICE_TICKET_TTL_SECONDS", DEFAULT_VOICE_TICKET_TTL_SECONDS
                ),
                CAPACITY_RETRY_AFTER_SECONDS,
            ),
            _rate_limits(environ),
            agent_wait,
            idle,
            drain,
        )


def _rate_limits(environ: Mapping[str, str]) -> dict[str, str]:
    """Each group's default, or its RATE_LIMIT_<GROUP> override (validated by the API)."""
    values = dict(DEFAULT_RATE_LIMITS)
    for group in DEFAULT_RATE_LIMITS:
        variable = f"RATE_LIMIT_{group.upper()}"
        if variable in environ:
            raw = environ[variable].strip()
            if not raw:
                raise ValueError(f"{variable}: must not be blank (unset it for the default)")
            values[group] = raw
    return values


def _flag(environ: Mapping[str, str], variable: str) -> bool:
    raw = environ.get(variable, "").strip().casefold()
    if raw in ("", "false"):
        return False
    if raw == "true":
        return True
    raise ValueError(f"{variable}: expected true or false, got {environ[variable]!r}")


def _positive_int(environ: Mapping[str, str], variable: str, default: int) -> int:
    raw = environ.get(variable, "").strip()
    if not raw:
        return default
    if not (raw.isascii() and raw.isdigit()) or int(raw) < 1:
        raise ValueError(f"{variable}: expected a positive integer, got {raw!r}")
    return int(raw)


def _positive_seconds(environ: Mapping[str, str], variable: str, default: float) -> float:
    raw = environ.get(variable, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and value > 0):
        raise ValueError(f"{variable}: expected a positive number of seconds, got {raw!r}")
    return value
