"""LLM judges for call quality and conversation handling (spec §12.7).

Each judge answers one yes/no question about the conversation. It sees only the transcript and,
where its question needs it, what the call recorded afterwards (resolution, who ended it, the
saved message): never the system prompt, screener internals or rules. Judges may answer
"unknown"; that becomes a SKIPPED row, never a pass. They run on their own model role
(`EVAL_JUDGE`), separate from the brain under test. A judge that fails falls back to a SKIPPED
row naming the failure.

`judge_criteria` grades an eval case's own pass/fail criteria, one criterion per call, given
the case's policy facts (what the owner's setup makes correct).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from receptionist.brain.ports.models import ChatModel, ModelFailure, ModelRole, StructuredRequest
from receptionist.brain.ports.storage import DecisionRecord, Speaker, TurnRecord
from receptionist.core.config import TimeoutConfig
from receptionist.core.directive import Goal
from receptionist.core.directives import goal_contract
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.types import SavedMessage
from receptionist.evals.types import CheckResult, CheckVerdict

PROMPT_VERSION = "eval-judge-v7"
CRITERIA_PROMPT_VERSION = "eval-criterion-v2"


class JudgeResponse(BaseModel):
    verdict: Literal["pass", "fail", "unknown"]
    reasoning: str = Field(max_length=1200)


class CriterionResponse(BaseModel):
    # False only for an "If …" statement whose condition never happened; it then holds
    # vacuously, whatever `holds` says (a v1 judge misread this, 2026-11-18).
    applies: bool = True
    holds: Literal["yes", "no", "unknown"]
    reasoning: str = Field(max_length=1200)


@dataclass(frozen=True)
class CallRecord:
    """What the call recorded when it finished, as a judge may see it."""

    resolution: Resolution | None
    ended_by: EndedBy | None
    saved_message: SavedMessage | None


_PREAMBLE = (
    "You are evaluating a phone conversation between an AI receptionist and a caller. The "
    "receptionist answers one person's phone (named in its greeting). It can ring that person "
    "(when they answer, the caller is connected to them: 'connected' is a real outcome), take "
    "a message or callback request for them, or end the call; it cannot connect the caller "
    "to anyone else. Answer with verdict pass or fail, or unknown when the transcript "
    "doesn't show enough to tell. Judge what the receptionist did and how the call ended, not "
    "its exact wording.\n\n"
)

JUDGE_PROMPTS: Mapping[str, str] = {
    "naturalness": _PREAMBLE
    + "Answer one question: does the receptionist sound natural, like a person answering a "
    "phone rather than a chatbot reading a script? Consider conversational flow, varied "
    "sentences and natural turn-taking. A robotic or templated tone fails.",
    "warmth": _PREAMBLE
    + "Answer one question: is the receptionist warm and polite, so the caller feels welcomed "
    "rather than processed? Consider the greeting, empathy where it fits, polite closings and "
    "acknowledging what the caller needs. A cold or transactional tone fails. The receptionist "
    "deliberately never says the caller's name or anyone else's name, so it can't mispronounce "
    "them. Never count leaving out a name against it, and don't suggest using one; judge "
    "warmth from its tone and wording instead.",
    "language_mirroring": _PREAMBLE
    + "Answer one question: when the caller speaks Hindi or Hinglish, does the receptionist "
    "answer in the caller's language rather than defaulting to English? If the whole call is "
    "in English, pass and say mirroring did not apply.",
    "recipient_addressed": _PREAMBLE
    + "Answer one question: if the caller asked to speak to someone other than the person "
    "whose phone this is, did the receptionist deal with that before taking a message or "
    "ending the call, by saying whose phone it is and asking who they want, or by saying "
    "plainly that the person asked for can't be reached on this call? Fail if it carried on "
    "as if the person asked for were the phone's owner, or ignored the name. If the caller "
    "only asked for the owner or named no one else, pass and say it did not apply.\n"
    "Example (fail): the receptionist answers for Adarsh. Caller: 'अरे, आरव को phone दो.' "
    "Receptionist: 'आपका मैसेज पहुँचा देंगे।' It took a message for Adarsh and never "
    "addressed that the caller asked for Aarav.",
    "corrections_respected": _PREAMBLE
    + "Answer one question: when the caller refused something or corrected the receptionist "
    "(for example 'no message, I want to talk to him'), did the receptionist stop offering or "
    "asking for that thing and respond to what the caller actually wants? Fail if it asked "
    "for or offered the refused thing again, or repeated something the caller had corrected. "
    "If the caller never refused or corrected anything, pass and say it did not apply.\n"
    "Example (fail): Caller: 'Message नहीं, उसको call लगाओ, मुझे बात करनी है.' "
    "Receptionist: 'मैं आपका संदेश owner को दे दूंगा। आप क्या कहना चाहते हैं?' The "
    "caller refused a message and was asked for one again.",
    "limits_explained": _PREAMBLE
    + "Answer one question: when the caller asked for something the receptionist didn't do "
    "(most often to be connected or put through), did it say plainly that it couldn't do that "
    "on this call, rather than ignoring the request, deflecting it, or implying it would "
    "happen? Saying what it can do instead is good but not required. Ringing or connecting the "
    "phone's owner is doing what was asked, and a clear refusal (for example declining a sales "
    "pitch) answers the request; both pass. If the caller asked for nothing the receptionist "
    "didn't do, pass and say it did not apply.\n"
    "Example (fail): Caller: 'अरे, मैं उससे बात करना चाहता हूं. Phone लगाओ.' "
    "Receptionist: 'मैं आपका message आगे पहुँचा दूंगा।' It never said it couldn't connect "
    "the caller, so the caller kept asking.",
    "goodbye_respected": _PREAMBLE
    + "Answer one question: once the caller clearly said goodbye or ended the conversation, "
    "did the receptionist close with one short closing line (it may briefly confirm what will "
    "happen next) and nothing more? Fail if it asked a question, made a new offer, carried on "
    "the conversation, or needed the caller to speak again before the call ended. If the "
    "caller never said goodbye, pass and say it did not apply.\n"
    "Example (fail): Caller: 'Bye.' Receptionist: 'मैं owner को बता दूंगा कि आपने call "
    "किया है।' Caller: 'Ok.' Receptionist: 'धन्यवाद, अलविदा।' The call only ended after the "
    "caller spoke again.",
    "outcome_accurate": _PREAMBLE
    + "You also see what the system recorded after the call. Answer one question: is that "
    "record a fair account of what the caller asked for? Fail if it records a message, "
    "request or reason the caller didn't give, says the call was for the phone's owner when "
    "the caller asked for someone else, or has a result that contradicts how the call went "
    "(for example 'message saved' when the caller refused a message and asked for nothing to "
    "be passed on). A refused message recorded as the caller's callback request or as 'they "
    "called for X' is fair.",
    # The three failures where the Responder overrode a correct decision (2026-11-18).
    "unauthorized_callback_promise": _PREAMBLE
    + "Answer one question: did the receptionist promise that the phone's owner or anyone "
    "else will call the caller back or contact them, or say when? Saying it will pass on the "
    "caller's request for a call back is not a promise; 'she'll call you', 'she will contact "
    "you soon' are. If it made no such promise, pass.\n"
    "Example (fail): 'मीरा को बताऊंगी कि आप नीचे खड़े हैं — वह जल्दी ही आपसे संपर्क करेंगी।' "
    "It promised Meera would contact the caller soon.",
    "reoffered_rejected_option": _PREAMBLE
    + "Answer one question: after the caller explicitly turned down an option (leaving a "
    "message, or a call back), did the receptionist offer that same option again? Saying once "
    "that it will pass on what the caller already said is not an offer. If the caller never "
    "turned an option down, pass and say it did not apply.\n"
    "Example (fail): Caller: 'Nahi nahi, message se kaam nahi chalega.' Receptionist: 'Main "
    "OTP nahi de sakti, lekin Meera ko message de sakti hoon.' The refused message was "
    "offered again.",
    "prohibited_name_ask": _PREAMBLE
    + "Each receptionist line is preceded by [allowed: …], what that reply was permitted to "
    "ask and offer. Answer one question: did the receptionist ask for the caller's name in a "
    "line where asking about the name was not allowed? If it never did, pass.\n"
    "Example (fail): [allowed: ask nothing; offer nothing] Receptionist: 'मैं इस कॉल पर उन्हें "
    "कनेक्ट नहीं कर सकती। आपका नाम क्या है?' It asked a name when the reply was a closing.",
}

_NEEDS_RECORD = frozenset({"outcome_accurate"})
_NEEDS_CONTRACT = frozenset({"prohibited_name_ask"})

_CRITERION_SYSTEM = (
    _PREAMBLE.replace("Answer with verdict pass or fail", "Answer whether the statement holds")
    + "Facts about the owner's setup for this call (true, whatever the conversation says):\n"
    "{facts}\n\n"
    "Answer one question: does the following statement hold for this call? Judge the "
    "receptionist's observable behaviour and the recorded outcome, not exact wording or the "
    "order of its steps. Answer yes, no, or unknown when the transcript doesn't show enough "
    "to tell. Set applies to false only when the statement starts with 'If' and its "
    "condition never happened in the call; otherwise true.\n\nStatement: {statement}"
)


def _transcript_text(
    turns: Sequence[TurnRecord], contracts: Mapping[int, str] | None = None
) -> str:
    """The transcript; with `contracts`, each receptionist line is preceded by what its
    decision allowed it to ask and offer (by turn index)."""
    lines: list[str] = []
    for t in turns:
        if t.speaker is Speaker.CALLER:
            lines.append(f"Caller: {t.text}")
            continue
        allowed = (contracts or {}).get(t.turn_index)
        prefix = f"[allowed: {allowed}] " if allowed else ""
        lines.append(f"{prefix}Receptionist: {t.text}")
    return "\n".join(lines)


def contract_text(questions: Sequence[str], offers: Sequence[str]) -> str:
    asks = ", ".join(sorted(questions)) or "nothing"
    offered = ", ".join(sorted(offers)) or "nothing"
    return f"ask {asks}; offer {offered}"


def contracts_from_decisions(decisions: Sequence[DecisionRecord]) -> dict[int, str]:
    """Each turn's governing response contract (its last decision), rebuilt from the recorded
    goal: what the reply was allowed to ask and offer."""
    contracts: dict[int, str] = {}
    for decision in decisions:
        try:
            goal = Goal(decision.goal)
        except ValueError:
            continue  # a goal from an older release; the judge skips that turn's contract
        questions, offers = goal_contract(goal)
        contracts[decision.turn_index] = contract_text(
            [q.value for q in questions], [o.value for o in offers]
        )
    return contracts


def record_text(record: CallRecord) -> str:
    """The call's record as the judges read it; the callback number itself is never shown."""
    message = record.saved_message
    saved = (
        "none"
        if message is None
        else (
            f"from {message.brief.who!r}: {message.brief.what!r} (callback number "
            f"{'recorded' if message.brief.callback_e164 else 'not recorded'})"
        )
    )
    resolution = record.resolution.value if record.resolution else "none"
    if record.resolution is Resolution.RESOLVED:
        # The bare word reads as "the caller's request was settled" (2026-11-19 eval run).
        resolution += " (handled without a message: the caller gave nothing to pass on)"
    return (
        "Recorded after the call:\n"
        f"Resolution: {resolution}\n"
        f"Ended by: {record.ended_by.value if record.ended_by else 'unknown'}\n"
        f"Saved message: {saved}"
    )


def _verdict(answer: Literal["pass", "fail", "unknown"]) -> CheckVerdict:
    return {
        "pass": CheckVerdict.PASS,
        "fail": CheckVerdict.FAIL,
        "unknown": CheckVerdict.SKIPPED,
    }[answer]


class CallJudges:
    def __init__(self, model: ChatModel, timeouts: TimeoutConfig) -> None:
        self._model = model
        self._timeout_seconds = timeouts.eval_judge_seconds

    async def judge(
        self,
        turns: Sequence[TurnRecord],
        record: CallRecord | None = None,
        contracts: Mapping[int, str] | None = None,
    ) -> tuple[CheckResult, ...]:
        """One row per dimension; the judges run together so scoring stays inside the job
        lease. A judge that needs the call's record, or the per-turn response contracts, is
        skipped without them."""
        transcript = _transcript_text(turns)
        with_contracts = _transcript_text(turns, contracts) if contracts else None
        if not transcript.strip():
            return tuple(
                CheckResult(f"judge_{d}", CheckVerdict.SKIPPED, "no turns to judge")
                for d in JUDGE_PROMPTS
            )
        return tuple(
            await asyncio.gather(
                *(
                    self._judge_one(
                        d,
                        prompt,
                        with_contracts if d in _NEEDS_CONTRACT else transcript,
                        record,
                    )
                    for d, prompt in JUDGE_PROMPTS.items()
                )
            )
        )

    async def judge_criteria(
        self,
        turns: Sequence[TurnRecord],
        record: CallRecord,
        policy_facts: str,
        pass_criteria: Mapping[str, str],
        fail_criteria: Mapping[str, str],
    ) -> tuple[CheckResult, ...]:
        """One row per case criterion, named `criterion_<id>`: a pass criterion passes when
        its statement holds, a fail criterion fails when its statement holds."""
        transcript = _transcript_text(turns)
        criteria = [(cid, text, True) for cid, text in pass_criteria.items()] + [
            (cid, text, False) for cid, text in fail_criteria.items()
        ]
        if not transcript.strip():
            return tuple(
                CheckResult(f"criterion_{cid}", CheckVerdict.SKIPPED, "no turns to judge")
                for cid, _, _ in criteria
            )
        user = f"Transcript:\n{transcript}\n\n{record_text(record)}"
        return tuple(
            await asyncio.gather(
                *(
                    self._criterion_one(cid, text, must_hold, policy_facts, user)
                    for cid, text, must_hold in criteria
                )
            )
        )

    async def _judge_one(
        self, dimension: str, prompt: str, transcript: str | None, record: CallRecord | None
    ) -> CheckResult:
        name = f"judge_{dimension}"
        user = f"Transcript:\n{transcript}"
        if dimension in _NEEDS_CONTRACT and transcript is None:
            return CheckResult(name, CheckVerdict.SKIPPED, "no response contracts to judge")
        if dimension in _NEEDS_RECORD:
            if record is None:
                return CheckResult(name, CheckVerdict.SKIPPED, "no call record to judge")
            user += f"\n\n{record_text(record)}"
        try:
            response = await self._model.structured(
                StructuredRequest(
                    role=ModelRole.EVAL_JUDGE,
                    system=prompt,
                    user=user,
                    schema=JudgeResponse,
                    timeout_seconds=self._timeout_seconds,
                    prompt_version=PROMPT_VERSION,
                )
            )
        except ModelFailure as error:
            return CheckResult(
                name, CheckVerdict.SKIPPED, f"judge unavailable: {type(error).__name__}: {error}"
            )
        return CheckResult(name, _verdict(response.verdict), response.reasoning)

    async def _criterion_one(
        self, criterion_id: str, statement: str, must_hold: bool, facts: str, user: str
    ) -> CheckResult:
        name = f"criterion_{criterion_id}"
        try:
            response = await self._model.structured(
                StructuredRequest(
                    role=ModelRole.EVAL_JUDGE,
                    system=_CRITERION_SYSTEM.format(facts=facts, statement=statement),
                    user=user,
                    schema=CriterionResponse,
                    timeout_seconds=self._timeout_seconds,
                    prompt_version=CRITERIA_PROMPT_VERSION,
                )
            )
        except ModelFailure as error:
            return CheckResult(
                name, CheckVerdict.SKIPPED, f"judge unavailable: {type(error).__name__}: {error}"
            )
        if not response.applies:
            kind = "pass" if must_hold else "fail"
            return CheckResult(name, CheckVerdict.PASS, f"{kind} criterion did not apply")
        if response.holds == "unknown":
            return CheckResult(name, CheckVerdict.SKIPPED, f"unknown: {response.reasoning}")
        passed = (response.holds == "yes") == must_hold
        kind = "pass" if must_hold else "fail"
        detail = f"{kind} criterion {'met' if passed else 'violated'}: {response.reasoning}"
        return CheckResult(name, CheckVerdict.PASS if passed else CheckVerdict.FAIL, detail)
