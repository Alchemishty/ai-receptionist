"""Which owner rule applies to a call. Rules are permissions, never score deductions. Pure.

Precedence (owner, 2026-11-18): a rule on the saved contact, then one on the number, then
the most specific matching word rule (more words, then more letters). Word rules match,
exactly and as whole words, what the caller said, the company they claimed, and the saved
contact's name, aliases and notes. Rules of one precedence level that disagree are a
conflict: the call takes a message and the owner is asked to resolve it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from receptionist.core.models import CallerFile, Rule, RuleAction, RuleScope, RuleStatus
from receptionist.core.rule_words import contains_phrase, word_text


@dataclass(frozen=True)
class RuleMatch:
    """The rule that decides the call, or the disagreeing rules when there is no single one.

    `from_caller_file` is true when the match needs nothing the caller said: a contact or
    number rule, or a word found in the saved contact's details. Such an Always ring acts
    at the greeting."""

    rule: Rule | None = None
    conflicts: tuple[Rule, ...] = ()
    from_caller_file: bool = False

    def __post_init__(self) -> None:
        if self.rule is not None and self.conflicts:
            raise ValueError("a rule match is either one rule or a conflict, not both")
        if len(self.conflicts) == 1:
            raise ValueError("a rule conflict needs at least two disagreeing rules")

    @property
    def action(self) -> RuleAction | None:
        """The action to take; None for no rule or a conflict."""
        return self.rule.action if self.rule is not None else None

    @property
    def rule_ids(self) -> tuple[str, ...]:
        if self.conflicts:
            return tuple(r.rule_id for r in self.conflicts)
        return (self.rule.rule_id,) if self.rule is not None else ()


NO_RULE = RuleMatch()


def _specificity(rule: Rule) -> tuple[int, int]:
    text = word_text(rule.target)
    return len(text.split()), len(text)


def _decide(rules: tuple[Rule, ...], from_caller_file: bool) -> RuleMatch:
    if len({r.action for r in rules}) > 1:
        return RuleMatch(conflicts=rules, from_caller_file=from_caller_file)
    return RuleMatch(rule=rules[0], from_caller_file=from_caller_file)


def contact_texts(caller_file: CallerFile) -> tuple[str, ...]:
    """The saved contact's name, aliases and notes, as owner-written text."""
    contact = caller_file.contact
    if contact is None:
        return ()
    return (contact.display_name, *contact.aliases, *([contact.notes] if contact.notes else ()))


def resolve_rules(
    caller_file: CallerFile,
    caller_texts: Iterable[str] = (),
    company_name: str | None = None,
) -> RuleMatch:
    """The rule for this call so far: contact, then number, then the most specific word."""
    for scoped in (caller_file.contact_rules, caller_file.number_rules):
        active = tuple(r for r in scoped if r.status is RuleStatus.ACTIVE)
        if active:
            return _decide(active, from_caller_file=True)
    saved = contact_texts(caller_file)
    spoken = (*caller_texts, *([company_name] if company_name else ()))
    matched: list[tuple[Rule, bool]] = []
    for rule in caller_file.word_rules:
        if rule.status is not RuleStatus.ACTIVE or rule.scope is not RuleScope.WORD:
            continue
        in_saved = any(contains_phrase(text, rule.target) for text in saved)
        if in_saved or any(contains_phrase(text, rule.target) for text in spoken):
            matched.append((rule, in_saved))
    if not matched:
        return NO_RULE
    best = max(_specificity(rule) for rule, _ in matched)
    winners = tuple(
        (rule, saved_match) for rule, saved_match in matched if _specificity(rule) == best
    )
    return _decide(
        tuple(rule for rule, _ in winners),
        from_caller_file=all(saved_match for _, saved_match in winners),
    )
