"""Versioned policy and timeout configuration, loaded strictly from mappings."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class PolicyConfig:
    config_version: str
    strong_match_min: float = 0.75
    strong_margin_min: float = 0.20
    candidate_min: float = 0.50
    high_risk_min: float = 0.50
    purpose_confidence_min: float = 0.60
    max_identity_clarifications: int = 2
    max_purpose_asks: int = 2  # made purpose asks (ask ledger, runtime design §6.7)
    max_unheard_reasks: int = 2  # undelivered asks repeated without counting
    # Heard offers to take a message before a purpose still below `purpose_confidence_min`
    # means there is no message worth giving (owner, 2026-11-19).
    max_message_offers: int = 1
    candidate_limit: int = 10  # contacts scored per claim (identity design §3.4)
    name_confusion_max_distance: int = 1  # consonant-skeleton edits a mishearing may make
    max_confirmations_per_call: int = 2  # "Sorry, was that Rohit?" at most this often (owner)
    ring_min_normal: float = 0.50
    ring_min_busy: float = 0.75
    ring_min_dnd: float = 0.90
    alias_min_chars: int = 3  # a company alias's minimum length after normalising (spec §7.8)
    # End-of-call outcomes (spec §7.5): callback grants, decline holds, the automatic mode step
    forward_grant_minutes: int = 30
    decline_hold_minutes: int = 30
    decline_window_minutes: int = 10
    declines_to_step_mode: int = 2
    auto_mode_hours: int = 2
    alias_suggestions_max: int = 5
    # Additive scoring uses [0, 1] internally (100 points in owner-facing docs).
    vip_start: float = 0.80
    approved_start: float = 0.60
    named_unknown_start: float = 0.30
    anonymous_reason_start: float = 0.20
    act_now_points: float = 0.45
    concrete_emergency_points: float = 0.95
    unsolicited_sales_penalty: float = 0.80
    abusive_message_penalty: float = 0.80
    sensitive_request_penalty: float = 0.80
    non_concrete_emergency_cap: float = 0.89
    message_min: float = 0.20
    handle_min: float = 0.90

    def __post_init__(self) -> None:
        names = (
            "vip_start",
            "approved_start",
            "named_unknown_start",
            "anonymous_reason_start",
            "act_now_points",
            "concrete_emergency_points",
            "unsolicited_sales_penalty",
            "abusive_message_penalty",
            "sensitive_request_penalty",
            "non_concrete_emergency_cap",
            "message_min",
            "handle_min",
            "ring_min_normal",
            "ring_min_busy",
            "ring_min_dnd",
        )
        for name in names:
            value = getattr(self, name)
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError(f"PolicyConfig.{name} must be finite and in [0, 1]")
        if not self.message_min <= self.ring_min_normal <= self.ring_min_busy <= self.ring_min_dnd:
            raise ValueError("PolicyConfig: message and ring thresholds must increase by mode")


@dataclass(frozen=True)
class TimeoutConfig:
    db_query_ms: int = 500
    db_background_write_ms: int = 5000
    play_waiting_fillers: bool = True
    responder_filler_ms: int = 900
    responder_first_token_deadline_ms: int = 2500
    responder_stream_seconds: float = 8
    screening_ack_delay_ms: int = 400
    screener_call_seconds: float = 4
    screener_failures_before_take_message: int = 2
    post_call_seconds: float = 60
    post_call_backoff_seconds: tuple[int, ...] = (1, 4, 16, 64)
    job_lease_seconds: float = 120  # about twice post_call_seconds; no heartbeat
    rule_parser_seconds: float = 20
    eval_judge_seconds: float = 20  # judges run together after post-call, inside the job lease
    simulated_caller_seconds: float = 30
    transliteration_batch_seconds: float = 60
    handoff_timeout_seconds: float = 20
    hold_reminder_seconds: float = 8
    silence_prompt_seconds: float = 5
    silence_end_seconds: float = 12
    # A greeting cut off before its question was heard is said again (from the sentence
    # that was cut) when the caller's turn brings nothing to answer: no words, a filler or a
    # hello. At most this many times per call; after that the silence prompt takes over.
    greeting_resumes_max: int = 2
    # Speech (runtime design §11)
    speech_stop_ms: int = 300
    utterance_deadline_margin_seconds: float = 5
    # A fixed line's deadline scales with its text (owner ruling D4, vfix3): the speech rate
    # measured on the pinned Cartesia voice (Latin ~58-69 ms, Devanagari ~70-116 ms per
    # character), times a safety factor for rate variance and sentence gaps, never below the
    # minimum that catches a hung line. Responder lines keep their own deadline.
    fixed_line_latin_ms_per_character: int = 70
    fixed_line_devanagari_ms_per_character: int = 95
    fixed_line_deadline_safety_factor: float = 1.5
    fixed_line_min_deadline_seconds: float = 10
    responder_failures_before_templates: int = 2
    tts_failures_before_voice_gone: int = 2
    # Ring and abort (runtime design §7.3, §11)
    ring_attempts: int = 3
    ring_attempt_window_ms: int = 2000  # no new try once this has passed since the first
    ring_attempt_gap_ms: int = 300  # between a failed try and the next
    owner_channel_call_ms: int = 800  # bounds each owner-channel call (ring, cancel, notify)
    notify_attempts: int = 3
    notify_attempt_gap_ms: int = 300  # between a failed notify try and the next (owner, R9)
    ring_retry_seconds: float = 3
    abort_deadline_seconds: float = 5
    task_join_ms: int = 500
    # Writes (runtime design §7.4, §11)
    write_attempts: int = 3
    write_retry_backoff_ms: tuple[int, ...] = (100, 400)  # waits before attempts 2, 3, ...
    write_probe_ms: int = 500
    write_drain_seconds: float = 10
    # Ring path (runtime design §8, §11)
    number_facts_ms: int = 150  # number memory read before the greeting
    snapshot_refresh_seconds: float = 60  # full directory reload; also bounds each load
    snapshot_coalesce_ms: int = 500  # at most one change-driven reload per this
    snapshot_stale_alert_seconds: float = 300  # no successful reload for this → directory_stale
    notify_drain_seconds: float = 3  # close() waits this long for mode-notice pushes (Task 9)
    alias_suggester_seconds: float = 10
    # Call admission (Plan 3d): a capacity store slower than this refuses the start (503)
    # before any call or vendor work begins.
    admission_ms: int = 1000
    # Call duration limit (Plan 3d): None disables it (local consoles, scripts, text mode).
    # When set, an answered call begins the fixed goodbye `call_limit_goodbye_seconds`
    # before the limit and is finished at the limit, whatever is happening.
    max_call_seconds: float | None = None
    call_limit_goodbye_seconds: float = 10

    def __post_init__(self) -> None:
        """Fixed-line deadline settings that would cut every line or never catch a hung one,
        and an admission budget that bounds nothing, fail here, naming the setting."""
        limit, goodbye = self.max_call_seconds, self.call_limit_goodbye_seconds
        if limit is not None and not (math.isfinite(limit) and limit > 0):
            raise ValueError(
                f"TimeoutConfig.max_call_seconds must be finite and positive, got {limit!r}"
            )
        if not (math.isfinite(goodbye) and goodbye > 0) or (limit is not None and goodbye >= limit):
            raise ValueError(
                "TimeoutConfig.call_limit_goodbye_seconds must be positive and less than"
                f" max_call_seconds, got {goodbye!r} (limit {limit!r})"
            )
        if self.greeting_resumes_max < 0:
            raise ValueError(
                "TimeoutConfig.greeting_resumes_max must be zero or more, got "
                f"{self.greeting_resumes_max!r}"
            )
        if self.screening_ack_delay_ms <= 0:
            raise ValueError("TimeoutConfig.screening_ack_delay_ms must be positive")
        if self.admission_ms <= 0:
            raise ValueError(
                f"TimeoutConfig.admission_ms must be positive, got {self.admission_ms!r}"
            )
        for name in ("fixed_line_latin_ms_per_character", "fixed_line_devanagari_ms_per_character"):
            if getattr(self, name) <= 0:
                raise ValueError(
                    f"TimeoutConfig.{name} must be positive, got {getattr(self, name)!r}"
                )
        factor = self.fixed_line_deadline_safety_factor
        if not (math.isfinite(factor) and factor >= 1):
            raise ValueError(
                f"TimeoutConfig.fixed_line_deadline_safety_factor must be finite and at least 1, "
                f"got {factor!r}"
            )
        minimum = self.fixed_line_min_deadline_seconds
        if not (math.isfinite(minimum) and minimum > 0):
            raise ValueError(
                f"TimeoutConfig.fixed_line_min_deadline_seconds must be finite and positive, "
                f"got {minimum!r}"
            )


def _validated_values(
    config_type: type[PolicyConfig] | type[TimeoutConfig], mapping: Mapping[str, object]
) -> dict[str, object]:
    known = {field.name: field for field in fields(config_type)}
    unknown = sorted(set(mapping) - set(known))
    if unknown:
        raise ValueError(f"unknown {config_type.__name__} keys: {unknown}")
    for key, value in mapping.items():
        expected = known[key].type
        valid = (
            (expected == "str" and isinstance(value, str))
            or (expected == "int" and isinstance(value, int) and not isinstance(value, bool))
            or (
                expected == "float"
                and isinstance(value, int | float)
                and not isinstance(value, bool)
            )
            or (expected.startswith("tuple") and isinstance(value, tuple))
            or (
                expected == "float | None"
                and (
                    value is None
                    or (isinstance(value, int | float) and not isinstance(value, bool))
                )
            )
        )
        if not valid:
            raise ValueError(f"{config_type.__name__}.{key} must be {expected}, got {value!r}")
    return dict(mapping)


def load_policy_config(mapping: Mapping[str, object]) -> PolicyConfig:
    if "config_version" not in mapping:
        raise ValueError("PolicyConfig requires config_version")
    validated = _validated_values(PolicyConfig, mapping)
    return PolicyConfig(**validated)  # type: ignore[arg-type]  # values validated against field types


def load_timeout_config(mapping: Mapping[str, object]) -> TimeoutConfig:
    return TimeoutConfig(**_validated_values(TimeoutConfig, mapping))  # type: ignore[arg-type]  # values type-checked above against field types
