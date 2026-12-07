"""Shared builders for the triage stage tests."""

from dataclasses import replace

from receptionist.core.ids import ContactId
from receptionist.core.models import (
    CallerFile,
    Contact,
    IdentityRecord,
    IdentityStatus,
    RiskAssessment,
    Rule,
    RuleAction,
    RuleScope,
    Verification,
)
from tests.core.factories import RAHUL_SHARMA, caller_file, rule

NO_RISK = RiskAssessment(0.0, ())
HIGH_RISK = RiskAssessment(0.6, ("requests_restricted_info",))
FLAGGED_LOW = RiskAssessment(0.3, ("poses_as_institution",))
NONE_ID = IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0)
STRONG_ID = IdentityRecord(IdentityStatus.SINGLE_STRONG, Verification.CLAIMED_UNVERIFIED, (), 0)
VIP = Contact(ContactId("c-vip"), "Priya Nair", (), "Priya Nair", "sister", (), True, None)


def stranger() -> CallerFile:
    return caller_file()


def saved() -> CallerFile:
    return caller_file(RAHUL_SHARMA)


def with_rules(file: CallerFile, **rules: tuple[Rule, ...]) -> CallerFile:
    return replace(file, **rules)  # type: ignore[arg-type]  # rule tuples by caller-file field


def word_rule(action: RuleAction, word: str = "acme finance", rule_id: str = "w1") -> Rule:
    return rule(RuleScope.WORD, action, word, rule_id)
