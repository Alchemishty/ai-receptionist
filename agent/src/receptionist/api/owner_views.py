"""Pure translation of owner-facing records into their HTTP views (notices, reviews, the
call log)."""

from __future__ import annotations

from receptionist.api.schemas import (
    NoticeResponse,
    OwnerCallDetailResponse,
    OwnerCallRowResponse,
    ReviewCallerResponse,
    ReviewResponse,
    RuleResponse,
    TranscriptTurn,
)
from receptionist.brain.ports.call_log import OwnerCallDetail, OwnerCallRow
from receptionist.brain.ports.memory_read import RuleView
from receptionist.brain.ports.read_model import ReviewCaller
from receptionist.brain.ports.storage import ReviewItem, StoredNotice, TurnRecord
from receptionist.core.ids import RuleId
from receptionist.core.models import Rule


def notice_response(notice: StoredNotice) -> NoticeResponse:
    return NoticeResponse(
        notice_id=notice.notice_id,
        call_id=notice.call_id,
        kind=notice.kind,
        text=notice.text,
        flags=list(notice.flags),
        options=list(notice.options),
        created_at=notice.created_at,
        seen_at=notice.seen_at,
        response=notice.response,
        response_reply=notice.response_reply,
    )


def review_response(review: ReviewItem, caller: ReviewCaller | None = None) -> ReviewResponse:
    return ReviewResponse(
        caller=ReviewCallerResponse(
            number_e164=caller.number_e164,
            name_given=review.context.get("caller_name"),
            said=caller.said,
            outcome=caller.resolution,
            call_count=caller.call_count,
            called_at=caller.called_at,
        )
        if caller is not None
        else None,
        review_id=review.review_id,
        call_id=review.call_id,
        question=review.question,
        options=list(review.options),
        context=dict(review.context),
        status=review.status,
        answer_choice=review.answer.choice if review.answer else None,
    )


def transcript_turn(turn: TurnRecord) -> TranscriptTurn:
    return TranscriptTurn(
        turn_seq=turn.turn_seq,
        turn_index=turn.turn_index,
        speaker=turn.speaker,
        text=turn.text,
        language=turn.language,
        was_interrupted=turn.was_interrupted,
    )


def owner_row_response(row: OwnerCallRow) -> OwnerCallRowResponse:
    return OwnerCallRowResponse(
        call_id=row.call_id,
        started_at=row.started_at,
        ended_at=row.ended_at,
        number_e164=row.number_e164,
        raw_number=row.raw_number,
        contact_name=row.contact_name,
        resolution=row.resolution,
        ended_by=row.ended_by,
        category=row.category,
        summary_line=row.summary_line,
        importance_score=row.importance_score,
        has_saved_message=row.has_saved_message,
        open_review_count=row.open_review_count,
        is_aborted=row.is_aborted,
        was_answered=row.was_answered,
    )


def owner_detail_response(detail: OwnerCallDetail) -> OwnerCallDetailResponse:
    return OwnerCallDetailResponse(
        row=owner_row_response(detail.row),
        summary=detail.summary,
        saved_message=dict(detail.saved_message) if detail.saved_message is not None else None,
        turns=[transcript_turn(turn) for turn in detail.turns],
        notices=[notice_response(notice) for notice in detail.notices],
        cost_usd=detail.cost_usd,
        reviews=[review_response(review) for review in detail.reviews],
    )


def rule_response(
    rule: Rule, *, replaces: RuleId | None = None, replaced_by: RuleId | None = None
) -> RuleResponse:
    """A store `Rule` as the owner pages show it. It doesn't carry the replacement links, so
    the caller passes the ones it knows (the rules list reads them through `RuleView`)."""
    return RuleResponse(
        rule_id=rule.rule_id,
        scope=rule.scope,
        target=rule.target,
        action=rule.action,
        instruction=rule.instruction,
        status=rule.status,
        source=rule.source,
        origin_call_id=rule.origin_call_id,
        replaces=replaces,
        replaced_by=replaced_by,
    )


def rule_view_response(view: RuleView) -> RuleResponse:
    return RuleResponse(
        rule_id=view.rule_id,
        scope=view.scope,
        target=view.target,
        action=view.action,
        instruction=view.instruction,
        status=view.status,
        source=view.source,
        origin_call_id=view.origin_call_id,
        replaces=view.replaces,
        replaced_by=view.replaced_by,
    )
