import pytest

from receptionist.core.config import (
    load_policy_config,
    load_timeout_config,
)


def test_config_rejects_unknown_key() -> None:
    """Fails if a typo in config silently falls back to a default."""
    with pytest.raises(ValueError, match="silence_prompt_secs"):
        load_policy_config({"silence_prompt_secs": 4, "config_version": "v1"})


def test_config_requires_version() -> None:
    """Fails if a call could run with no recorded config_version."""
    with pytest.raises(ValueError, match="config_version"):
        load_policy_config({})


def test_config_rejects_wrong_type() -> None:
    """Fails if a string threshold is accepted and compared as text later."""
    with pytest.raises(ValueError, match="strong_match_min"):
        load_policy_config({"config_version": "v1", "strong_match_min": "0.8"})


def test_timeout_defaults_match_conventions_table() -> None:
    """Fails if starting timeout values drift from docs/conventions.md."""
    timeouts = load_timeout_config({})
    assert (timeouts.responder_filler_ms, timeouts.responder_first_token_deadline_ms) == (900, 2500)
    assert (timeouts.silence_prompt_seconds, timeouts.silence_end_seconds) == (5, 12)
    assert (timeouts.handoff_timeout_seconds, timeouts.hold_reminder_seconds) == (20, 8)
    assert timeouts.post_call_backoff_seconds == (1, 4, 16, 64)


def test_timeout_rejects_unknown_key() -> None:
    """Fails if a misspelt timeout key is ignored."""
    with pytest.raises(ValueError, match="screener_secs"):
        load_timeout_config({"screener_secs": 3})


def test_alias_suggestion_config_defaults() -> None:
    """Fails if alias suggestion count or model timeout drifts from the task's configured bounds."""
    policy = load_policy_config({"config_version": "test"})
    assert policy.alias_suggestions_max == 5
    assert load_timeout_config({}).alias_suggester_seconds == 10


def test_write_and_join_defaults_match_design() -> None:
    """Fails if the write-queue retry, probe and drain bounds, or the task join bound, drift
    from runtime design §11, so an outage holds the call longer than designed."""
    timeouts = load_timeout_config({})
    assert (timeouts.write_attempts, timeouts.write_retry_backoff_ms) == (3, (100, 400))
    assert (timeouts.write_probe_ms, timeouts.write_drain_seconds) == (500, 10)
    assert timeouts.task_join_ms == 500


def test_policy_config_is_hashable() -> None:
    """Fails if the frozen config stops being hashable (tr-1 review Minor 1), so it can't be
    a cache key or a set member."""
    config = load_policy_config({"config_version": "v1"})
    assert hash(config) == hash(load_policy_config({"config_version": "v1"}))


def test_fixed_line_deadline_defaults_match_measured_rates() -> None:
    """Fails if the fixed-line deadline settings drift from the documented values measured on
    the pinned Cartesia voice (owner ruling D4, vfix3): 70 ms per Latin character, 95 ms per
    Devanagari character, a 1.5 safety factor and a 10 s minimum."""
    timeouts = load_timeout_config({})
    assert timeouts.fixed_line_latin_ms_per_character == 70
    assert timeouts.fixed_line_devanagari_ms_per_character == 95
    assert timeouts.fixed_line_deadline_safety_factor == 1.5
    assert timeouts.fixed_line_min_deadline_seconds == 10


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("fixed_line_latin_ms_per_character", 0),
        ("fixed_line_devanagari_ms_per_character", -5),
        ("fixed_line_deadline_safety_factor", 0.9),
        ("fixed_line_deadline_safety_factor", float("nan")),
        ("fixed_line_min_deadline_seconds", 0),
        ("fixed_line_min_deadline_seconds", float("inf")),
    ],
)
def test_bad_fixed_line_deadline_config_fails_loudly(key: str, value: float) -> None:
    """Fails if a fixed-line deadline setting that could cut every line at once (zero, a
    negative or sub-1 factor) or never catch a hung line (infinite, NaN) is accepted instead
    of failing with the setting's name."""
    with pytest.raises(ValueError, match=key):
        load_timeout_config({key: value})


def test_old_fixed_line_deadline_key_is_rejected() -> None:
    """Fails if the replaced single `fixed_line_deadline_seconds` is still accepted and
    silently ignored, so an operator thinks they set the fixed-line deadline (vfix3)."""
    with pytest.raises(ValueError, match="fixed_line_deadline_seconds"):
        load_timeout_config({"fixed_line_deadline_seconds": 10})


def test_timeout_loader_accepts_an_optional_call_limit() -> None:
    """Fails if a loaded TimeoutConfig can't set (or explicitly disable) the call limit, or
    accepts a non-number for it (Plan 3d)."""
    from receptionist.core.config import load_timeout_config

    assert load_timeout_config({"max_call_seconds": 600}).max_call_seconds == 600
    assert load_timeout_config({"max_call_seconds": None}).max_call_seconds is None
    with pytest.raises(ValueError, match=r"max_call_seconds must be float \| None"):
        load_timeout_config({"max_call_seconds": "600"})


@pytest.mark.parametrize(
    "name", ["importance_table", "priority_min_normal", "priority_min_busy", "priority_min_dnd"]
)
def test_superseded_scoring_settings_fail_loudly(name: str) -> None:
    """Fails if a retired table/priority setting is accepted but silently ignored."""
    with pytest.raises(ValueError, match=name):
        load_policy_config({"config_version": "scoring-2", name: {}})


@pytest.mark.parametrize("name", ["approved_start", "act_now_points", "message_min", "handle_min"])
@pytest.mark.parametrize("value", [-0.1, 1.1, float("nan"), float("inf")])
def test_scoring_weights_reject_invalid_values(name: str, value: float) -> None:
    """Fails if invalid weights can silently change a call's score or threshold comparison."""
    with pytest.raises(ValueError, match=name):
        load_policy_config({"config_version": "scoring-2", name: value})


def test_additive_score_settings_are_tunable() -> None:
    """Fails if reviewed tuning cannot change the baseline or per-mode threshold."""
    config = load_policy_config(
        {"config_version": "scoring-2-tuned", "approved_start": 0.65, "ring_min_busy": 0.80}
    )
    assert config.approved_start == 0.65 and config.ring_min_busy == 0.80
