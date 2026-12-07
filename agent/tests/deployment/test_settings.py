"""`DeploymentSettings.from_environment`: the public demo's call-capacity guardrail (Plan 3d
Task 4). Public mode must fail loudly if the guardrail is off or malformed."""

from __future__ import annotations

import pytest

from receptionist.core.call_admission import AdmissionConfig
from receptionist.database.composition import AppEnvironment
from receptionist.deployment.composition import DeploymentSettings


def test_local_defaults_leave_limits_off() -> None:
    """Fails if local development suddenly needs the capacity table or refuses a third call."""
    settings = DeploymentSettings.from_environment({})
    assert settings == DeploymentSettings(AppEnvironment.LOCAL, admission=None)
    assert settings.voice_agent_wait_seconds == 30


def test_public_defaults_are_two_calls_and_a_sixty_second_ticket() -> None:
    """Fails if the public demo's cap or ticket deadline drift from the plan (2 calls, 60 s)."""
    settings = DeploymentSettings.from_environment(
        {"APP_ENV": "public_demo", "DEMO_LIMITS_ENABLED": "true"}
    )
    assert settings.admission == AdmissionConfig(2, 60.0, 30)


def test_limits_can_be_enabled_locally_for_testing() -> None:
    """Fails if a developer can't exercise the guardrails without public mode."""
    settings = DeploymentSettings.from_environment(
        {
            "DEMO_LIMITS_ENABLED": "true",
            "MAX_CONCURRENT_CALLS": "1",
            "VOICE_TICKET_TTL_SECONDS": "5",
            "VOICE_AGENT_WAIT_SECONDS": "5",
        }
    )
    assert settings.admission == AdmissionConfig(1, 5.0, 30)


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"APP_ENV": "public_demo"}, "DEMO_LIMITS_ENABLED: must be true when APP_ENV=public_demo"),
        (
            {"APP_ENV": "public_demo", "DEMO_LIMITS_ENABLED": "false"},
            "DEMO_LIMITS_ENABLED: must be true when APP_ENV=public_demo",
        ),
        ({"DEMO_LIMITS_ENABLED": "yes"}, "DEMO_LIMITS_ENABLED: expected true or false, got 'yes'"),
        (
            {"DEMO_LIMITS_ENABLED": "true", "MAX_CONCURRENT_CALLS": "0"},
            "MAX_CONCURRENT_CALLS: expected a positive integer, got '0'",
        ),
        (
            {"DEMO_LIMITS_ENABLED": "true", "VOICE_TICKET_TTL_SECONDS": "-1"},
            "VOICE_TICKET_TTL_SECONDS: expected a positive number of seconds, got '-1'",
        ),
    ],
)
def test_missing_or_bad_guardrail_input_is_named(environ: dict[str, str], message: str) -> None:
    """Fails if a public deployment starts with the call cap off, or a malformed value is
    accepted or reported without naming its variable."""
    with pytest.raises(ValueError) as raised:
        DeploymentSettings.from_environment(environ)
    assert message in str(raised.value)


def test_rate_limit_overrides_are_read_per_group() -> None:
    """Fails if an operator can't tighten one group (e.g. call starts) through the
    environment, or a disabled deployment still carries limits (Plan 3d Task 5)."""
    settings = DeploymentSettings.from_environment(
        {"DEMO_LIMITS_ENABLED": "true", "RATE_LIMIT_CALL_STARTS": "2/minute"}
    )
    assert settings.rate_limits is not None
    assert settings.rate_limits["call_starts"] == "2/minute"
    assert settings.rate_limits["typed_turns"] == "60/minute;1200/hour"
    assert DeploymentSettings.from_environment({}).rate_limits is None


def test_blank_rate_limit_override_is_refused() -> None:
    """Fails if `RATE_LIMIT_SPEECH_PREVIEWS=` (set but blank) silently disables the group."""
    with pytest.raises(ValueError, match="RATE_LIMIT_SPEECH_PREVIEWS: must not be blank"):
        DeploymentSettings.from_environment(
            {"DEMO_LIMITS_ENABLED": "true", "RATE_LIMIT_SPEECH_PREVIEWS": " "}
        )


def test_slowapi_environment_settings_are_refused() -> None:
    """Fails if SlowAPI's own RATELIMIT_* variables (which can disable or reroute limits) are
    accepted instead of refused by name; limits are configured only by RATE_LIMIT_<GROUP>."""
    with pytest.raises(ValueError, match="RATELIMIT_ENABLED"):
        DeploymentSettings.from_environment(
            {"DEMO_LIMITS_ENABLED": "true", "RATELIMIT_ENABLED": "false"}
        )


def test_agent_wait_is_configurable_and_validated() -> None:
    """Fails if the browser's agent-join wait can't be set, or a non-positive wait (the
    browser would give up at once, or never) is accepted (Plan 3d Task 6)."""
    settings = DeploymentSettings.from_environment({"VOICE_AGENT_WAIT_SECONDS": "45"})
    assert settings.voice_agent_wait_seconds == 45
    with pytest.raises(ValueError, match="VOICE_AGENT_WAIT_SECONDS: expected a positive integer"):
        DeploymentSettings.from_environment({"VOICE_AGENT_WAIT_SECONDS": "0"})


def test_agent_wait_longer_than_the_ticket_is_refused() -> None:
    """Fails if the browser could wait for an agent past its ticket's deadline (the token and
    the pending slot would already have lapsed); Task 6 review Minor 3."""
    with pytest.raises(ValueError, match="VOICE_AGENT_WAIT_SECONDS: 90 exceeds"):
        DeploymentSettings.from_environment(
            {"DEMO_LIMITS_ENABLED": "true", "VOICE_AGENT_WAIT_SECONDS": "90"}
        )


def test_voice_process_settings_default_and_override() -> None:
    """Fails if the voice worker keeps the SDK's production default of 8 idle processes (each a
    loaded model set) instead of the planned 2, or its drain isn't configurable (Task 7)."""
    settings = DeploymentSettings.from_environment({})
    assert (settings.voice_idle_processes, settings.voice_drain_seconds) == (2, 630)
    tuned = DeploymentSettings.from_environment(
        {"VOICE_IDLE_PROCESSES": "3", "VOICE_DRAIN_SECONDS": "700"}
    )
    assert (tuned.voice_idle_processes, tuned.voice_drain_seconds) == (3, 700)
    with pytest.raises(ValueError, match="VOICE_IDLE_PROCESSES: expected a positive integer"):
        DeploymentSettings.from_environment({"VOICE_IDLE_PROCESSES": "0"})
