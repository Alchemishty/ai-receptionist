"""Request limits on paid entry points (Plan 3d): SlowAPI shared limits, one per group.

`RequestLimits` holds one SlowAPI `Limiter`, built by the composition root and kept on
`ApiDeps` (never a module singleton). Each group's shared limit is registered on a small probe
function with the standard `shared_limit` decorator, and each paid route declares
`Depends(rate_group(...))`, which runs that probe before the route body: a refusal happens
before any model call, ticket signing, call creation or job queueing. Every request counts
against one aggregate key (the public demo shares one owner), independent of client IP
headers. Windows live in this process's memory: the API must run as exactly one process, and a
restart resets them (they are request limits, not a durable budget).
"""

from __future__ import annotations

import math
import time
from collections.abc import Awaitable, Callable, Mapping
from enum import StrEnum

from fastapi import Request
from limits import parse_many
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

DEMO_KEY = "public-demo"  # every caller shares one budget per group


class RateGroup(StrEnum):
    CALL_STARTS = "call_starts"  # typed and voice starts
    TYPED_TURNS = "typed_turns"  # typed lines (each can be a paid model turn)
    RULE_PARSING = "rule_parsing"  # plain rules, rule edits, review answers, alias suggestions
    SPEECH_PREVIEWS = "speech_previews"  # name/greeting previews (paid TTS)
    CONTACT_WORK = "contact_work"  # contact import and edits, Reset to demo (transliteration)


type Probe = Callable[[Request], Awaitable[None]]


def _demo_key(request: Request) -> str:
    return DEMO_KEY


def validate_rate_limits(values: Mapping[RateGroup, str]) -> None:
    """Raise ValueError naming the group for a missing or malformed limit string (SlowAPI
    itself only logs a bad string and leaves the route unlimited)."""
    for group in RateGroup:
        value = values.get(group)
        if value is None:
            raise ValueError(f"rate limit {group.value}: missing")
        try:
            parsed = parse_many(value)
        except ValueError as error:
            raise ValueError(
                f"rate limit {group.value}: {value!r} is not valid ({error})"
            ) from None
        if not parsed:
            raise ValueError(f"rate limit {group.value}: {value!r} sets no limit")


class RequestLimits:
    @classmethod
    def from_names(cls, values: Mapping[str, str]) -> RequestLimits:
        """From configuration keyed by group name; an unknown name is refused."""
        unknown = sorted(set(values) - {group.value for group in RateGroup})
        if unknown:
            raise ValueError(f"rate limits: unknown groups {unknown}")
        return cls({RateGroup(name): value for name, value in values.items()})

    def __init__(self, values: Mapping[RateGroup, str]) -> None:
        validate_rate_limits(values)
        self.limiter = Limiter(key_func=_demo_key, storage_uri="memory://")
        # SlowAPI also reads RATELIMIT_* from the environment and a .env file; one that turns
        # limiting off or swallows its errors would leave every paid route unlimited.
        if not self.limiter.enabled or self.limiter._swallow_errors:
            raise ValueError(
                "RATELIMIT_ENABLED / RATELIMIT_SWALLOW_ERRORS: SlowAPI settings found that would"
                " disable request limits; remove them (configure RATE_LIMIT_<GROUP> instead)"
            )
        self._probes = {group: self._probe(group, values[group]) for group in RateGroup}

    def _probe(self, group: RateGroup, value: str) -> Probe:
        async def probe(request: Request) -> None:
            return None

        # SlowAPI keys a limit by the function's module and name: one name per group.
        probe.__name__ = probe.__qualname__ = f"rate_group_{group.value}"
        limited: Probe = self.limiter.shared_limit(value, scope=group.value)(probe)
        return limited

    async def check(self, group: RateGroup, request: Request) -> None:
        """Count one request against `group`; raises SlowAPI's RateLimitExceeded."""
        await self._probes[group](request)

    def retry_after_seconds(self, request: Request) -> int:
        """Whole seconds until the exceeded window resets (at least 1)."""
        current = getattr(request.state, "view_rate_limit", None)
        if current is None:
            return 60
        limit, arguments = current
        stats = self.limiter.limiter.get_window_stats(limit, *arguments)
        return max(1, math.ceil(stats.reset_time - time.time()))


def rate_group(group: RateGroup) -> Callable[[Request], Awaitable[None]]:
    """A route dependency counting the request against `group` (no-op when limits are off)."""

    async def limited(request: Request) -> None:
        limits: RequestLimits | None = request.app.state.deps.rate_limits
        if limits is not None:
            await limits.check(group, request)

    return limited


def rate_limit_group(error: RateLimitExceeded) -> str:
    """The exceeded group's name, from the limit's scope."""
    scope = getattr(error.limit, "scope", None)
    return scope if isinstance(scope, str) and scope else "a request group"
