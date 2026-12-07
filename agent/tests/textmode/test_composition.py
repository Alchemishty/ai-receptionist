from typing import cast

import asyncpg
import pytest

from receptionist.brain.ports.models import ModelRole
from receptionist.textmode.composition import CONFIG_VERSION, DEFAULT_MODELS


def test_responder_default_model_is_haiku_45() -> None:
    """Fails if the Responder drifts off Haiku 4.5 (owner ruling 2026-11-16: its first token is
    ~900 ms faster than Haiku 5.5) or the config version stops recording that choice."""
    assert DEFAULT_MODELS[ModelRole.RESPONDER] == "claude-haiku-4-5"
    assert DEFAULT_MODELS[ModelRole.SCREENER] == "claude-haiku-5-5"
    assert CONFIG_VERSION == "four-outcomes-1+responder-haiku-4-5"  # scoring replaced triage


def test_responder_route_defaults_and_environment(monkeypatch):
    """Fails if Bedrock becomes the production default or route/region settings are ignored."""
    from receptionist.textmode.composition import Settings

    monkeypatch.delenv("RESPONDER_ROUTE", raising=False)
    assert Settings.from_environment().responder_route == "anthropic"
    monkeypatch.setenv("RESPONDER_ROUTE", "bedrock")
    monkeypatch.setenv("BEDROCK_REGION", "ap-south-1")
    settings = Settings.from_environment()
    assert settings.responder_route == "bedrock"
    assert settings.bedrock_region == "ap-south-1"
    assert (
        settings.bedrock_models[ModelRole.RESPONDER]
        == "in.anthropic.claude-haiku-4-5-20251001-v1:0"
    )


async def test_bedrock_route_only_changes_responder(monkeypatch):
    """Fails if selecting Bedrock reroutes structured roles or changes the production direct model
    settings."""
    from dataclasses import replace
    from unittest.mock import Mock

    from receptionist.textmode.composition import Settings, build_model, build_stores

    direct, bedrock = Mock(), Mock()
    make_direct = Mock(return_value=direct)
    make_bedrock = Mock(return_value=bedrock)
    monkeypatch.setattr("receptionist.textmode.composition.anthropic.AsyncAnthropic", make_direct)
    monkeypatch.setattr(
        "receptionist.textmode.composition.anthropic.AsyncAnthropicBedrock", make_bedrock
    )
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "test-token")
    settings = replace(Settings.for_tests(), responder_route="bedrock")
    stores = await build_stores(settings)
    model = build_model(settings, stores)
    assert model._client is direct and model._responder_client is bedrock
    assert model._models[ModelRole.RESPONDER] == settings.bedrock_models[ModelRole.RESPONDER]
    assert {role: model._models[role] for role in ModelRole if role is not ModelRole.RESPONDER} == {
        role: settings.models[role] for role in ModelRole if role is not ModelRole.RESPONDER
    }
    make_bedrock.assert_called_once_with(
        api_key="test-token", aws_region="ap-south-1", max_retries=0
    )


def test_missing_bedrock_key_fails_before_creating_clients(monkeypatch):
    """Fails if a missing bearer key opens clients or produces an unnamed credentials error."""
    from dataclasses import replace
    from unittest.mock import Mock

    import pytest

    from receptionist.textmode.composition import Settings, build_model

    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    make = Mock()
    monkeypatch.setattr("receptionist.textmode.composition.anthropic.AsyncAnthropic", make)
    with pytest.raises(ValueError, match="AWS_BEARER_TOKEN_BEDROCK"):
        build_model(replace(Settings.for_tests(), responder_route="bedrock"), Mock())
    make.assert_not_called()


def test_invalid_route_and_region_fail_loudly():
    """Fails if a malformed routing setting is silently treated as direct Anthropic."""
    from dataclasses import replace

    import pytest

    from receptionist.textmode.composition import Settings

    with pytest.raises(ValueError, match="responder_route"):
        replace(Settings.for_tests(), responder_route="typo")
    with pytest.raises(ValueError, match="bedrock_region"):
        replace(Settings.for_tests(), bedrock_region="")


def test_unpriced_model_rejected_before_opening_any_sdk_client(monkeypatch):
    """Fails if a configured model passes startup but every post-call fails on its missing price."""
    from dataclasses import replace
    from unittest.mock import Mock

    import pytest

    from receptionist.textmode.composition import Settings, build_model

    settings = Settings.for_tests()
    unpriced = "claude-haiku-4-5-unpriced"
    settings = replace(settings, models={**settings.models, ModelRole.RESPONDER: unpriced})
    make = Mock()
    monkeypatch.setattr("receptionist.textmode.composition.anthropic.AsyncAnthropic", make)
    with pytest.raises(ValueError, match=f"no price configured for model {unpriced}"):
        build_model(settings, Mock())
    make.assert_not_called()


async def test_build_stores_with_pool_requires_database_url() -> None:
    """Fails if a shared pool is accepted without the database URL the directory listener
    needs, which would leave typed calls without directory change notifications."""
    from receptionist.textmode.composition import Settings, build_stores

    not_a_pool = cast(asyncpg.Pool, object())  # the check runs before the pool is touched
    with pytest.raises(ValueError, match="database: required"):
        await build_stores(Settings.for_tests(), pool=not_a_pool)


def _clear_limit_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("APP_ENV", "MAX_CALL_SECONDS", "CALL_LIMIT_GOODBYE_SECONDS", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)


def test_call_limit_is_off_locally_unless_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if local text, console and scripted calls get a duration limit nobody set, or
    a configured local limit (for testing) is ignored."""
    from receptionist.textmode.composition import Settings

    _clear_limit_environment(monkeypatch)
    assert Settings.from_environment().timeouts.max_call_seconds is None
    monkeypatch.setenv("MAX_CALL_SECONDS", "90")
    monkeypatch.setenv("CALL_LIMIT_GOODBYE_SECONDS", "5")
    timeouts = Settings.from_environment().timeouts
    assert (timeouts.max_call_seconds, timeouts.call_limit_goodbye_seconds) == (90.0, 5.0)


def test_public_mode_requires_the_call_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a public deployment starts with no duration limit (calls and their cost
    would be unbounded)."""
    from receptionist.database.composition import AppEnvironment
    from receptionist.textmode.composition import call_limit_timeouts

    with pytest.raises(ValueError, match="MAX_CALL_SECONDS: required when APP_ENV=public_demo"):
        call_limit_timeouts({}, AppEnvironment.PUBLIC_DEMO)
    timeouts = call_limit_timeouts({"MAX_CALL_SECONDS": "600"}, AppEnvironment.PUBLIC_DEMO)
    assert (timeouts.max_call_seconds, timeouts.call_limit_goodbye_seconds) == (600.0, 10.0)


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"MAX_CALL_SECONDS": "ten"}, "MAX_CALL_SECONDS: expected a positive number of seconds"),
        ({"MAX_CALL_SECONDS": "0"}, "MAX_CALL_SECONDS: expected a positive number of seconds"),
        ({"MAX_CALL_SECONDS": "nan"}, "MAX_CALL_SECONDS: expected a positive number of seconds"),
        (
            {"MAX_CALL_SECONDS": "60", "CALL_LIMIT_GOODBYE_SECONDS": "60"},
            "CALL_LIMIT_GOODBYE_SECONDS: must be positive and less than MAX_CALL_SECONDS",
        ),
    ],
)
def test_bad_call_limit_input_is_named(environ: dict[str, str], message: str) -> None:
    """Fails if a malformed limit starts the service or the error doesn't name the variable."""
    from receptionist.database.composition import AppEnvironment
    from receptionist.textmode.composition import call_limit_timeouts

    with pytest.raises(ValueError) as raised:
        call_limit_timeouts(environ, AppEnvironment.LOCAL)
    assert message in str(raised.value)


def test_job_worker_starts_in_public_mode_without_a_call_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if the job worker (which runs no calls) refuses to start in public mode for want
    of MAX_CALL_SECONDS: the container smoke found it crash-looping (Plan 3d Task 7)."""
    import certifi

    from receptionist.textmode.composition import Settings

    _clear_limit_environment(monkeypatch)
    monkeypatch.setenv("APP_ENV", "public_demo")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user@host/db")
    monkeypatch.setenv("DATABASE_SSL_ROOT_CERT", certifi.where())
    assert Settings.from_environment(runs_calls=False).timeouts.max_call_seconds is None
    with pytest.raises(ValueError, match="MAX_CALL_SECONDS"):
        Settings.from_environment()  # anything that runs calls still requires it
