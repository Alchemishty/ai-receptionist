"""Rule edits as proposed replacements, confirm and delete (Plan 3c Task 4), run against the
fake and Postgres rule stores through `ALL_CONTRACTS`."""

from __future__ import annotations

import pytest

from receptionist.core.ids import CallId, NumberE164, RuleId
from receptionist.core.lifecycles import Actor, IllegalLifecycleTransition, RuleLifecycleAction
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus
from tests.contracts.stores import MakeStores, Stores


def _rule(rule_id: str, status: RuleStatus = RuleStatus.ACTIVE, text: str = "") -> Rule:
    return Rule(
        RuleId(rule_id),
        RuleScope.NUMBER,
        "+919990000101",
        RuleAction.TAKE_MESSAGE if text != "block" else RuleAction.DECLINE,
        text or f"rule {rule_id}",
        status,
        "owner",
        CallId("call-a") if rule_id == "old" else None,
    )


async def _active_ids(stores: Stores) -> list[str]:
    rule_set = await stores.rules.for_caller(NumberE164("+919990000101"), None)
    return [r.rule_id for r in rule_set.number_rules]


async def contract_edit_leaves_active_rule_untouched(make: MakeStores) -> None:
    """Fails if saving an edit changes the rule in force before the owner confirms (A7):
    calls arriving meanwhile must still be governed by the old rule."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    await stores.rules.save_replacement(_rule("new", RuleStatus.PROPOSED, "block"), RuleId("old"))
    assert await _active_ids(stores) == ["old"]
    old = await stores.rules.get(RuleId("old"))
    assert (old.status, old.action) == (RuleStatus.ACTIVE, RuleAction.TAKE_MESSAGE)
    assert (await stores.rules.get(RuleId("new"))).status is RuleStatus.PROPOSED


async def contract_second_edit_discards_first_pending_replacement(make: MakeStores) -> None:
    """Fails if two edits leave two pending replacements (Confirm could pick either), or the
    first is deleted rather than disabled."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    await stores.rules.save_replacement(_rule("draft-1", RuleStatus.PROPOSED), RuleId("old"))
    await stores.rules.save_replacement(_rule("draft-2", RuleStatus.PROPOSED), RuleId("old"))
    assert (await stores.rules.get(RuleId("draft-1"))).status is RuleStatus.DISABLED
    assert (await stores.rules.get(RuleId("draft-2"))).status is RuleStatus.PROPOSED
    with pytest.raises(IllegalLifecycleTransition):
        await stores.rules.confirm_replacement(RuleId("draft-1"))


async def contract_confirm_replacement_swaps(make: MakeStores) -> None:
    """Fails if Confirm leaves both rules active, neither active, or loses the link from the
    old rule to the new one."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    await stores.rules.save_replacement(_rule("new", RuleStatus.PROPOSED, "block"), RuleId("old"))
    new, old = await stores.rules.confirm_replacement(RuleId("new"))
    assert (new.rule_id, new.status, old.rule_id, old.status) == (
        "new",
        RuleStatus.ACTIVE,
        "old",
        RuleStatus.DISABLED,
    )
    assert await _active_ids(stores) == ["new"]
    with pytest.raises(IllegalLifecycleTransition):  # a second click: already active
        await stores.rules.confirm_replacement(RuleId("new"))


async def contract_confirm_keeps_a_disabled_old_rule_disabled(make: MakeStores) -> None:
    """Fails if confirming an edit of a disabled rule is refused or re-enables it."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    await stores.rules.change_status(RuleId("old"), RuleLifecycleAction.DISABLE, Actor.OWNER)
    await stores.rules.save_replacement(_rule("new", RuleStatus.PROPOSED), RuleId("old"))
    new, old = await stores.rules.confirm_replacement(RuleId("new"))
    assert (new.status, old.status) == (RuleStatus.ACTIVE, RuleStatus.DISABLED)


async def contract_replacement_needs_an_existing_proposed_rule(make: MakeStores) -> None:
    """Fails if an edit of a missing rule, an edit saved as active (skipping A7's click), or a
    confirm of a rule that isn't a replacement is accepted."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    with pytest.raises(KeyError, match="ghost"):
        await stores.rules.save_replacement(_rule("new", RuleStatus.PROPOSED), RuleId("ghost"))
    with pytest.raises(ValueError, match="proposed"):
        await stores.rules.save_replacement(_rule("new", RuleStatus.ACTIVE), RuleId("old"))
    await stores.rules.save(_rule("plain", RuleStatus.PROPOSED))
    with pytest.raises(KeyError, match="plain"):
        await stores.rules.confirm_replacement(RuleId("plain"))
    with pytest.raises(KeyError, match="ghost"):
        await stores.rules.confirm_replacement(RuleId("ghost"))
    assert await _active_ids(stores) == ["old"]


async def contract_delete_returns_snapshot_and_removes_pending_replacement(
    make: MakeStores,
) -> None:
    """Fails if delete returns no snapshot for the trace, leaves the rule in force, or leaves
    its pending replacement waiting for a Confirm that can't apply."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    await stores.rules.save_replacement(_rule("new", RuleStatus.PROPOSED), RuleId("old"))
    deleted = await stores.rules.delete(RuleId("old"))
    assert deleted == _rule("old")
    assert await _active_ids(stores) == []
    for gone in ("old", "new"):
        with pytest.raises(KeyError, match=gone):
            await stores.rules.get(RuleId(gone))
    with pytest.raises(KeyError, match="old"):
        await stores.rules.delete(RuleId("old"))


async def contract_deleting_a_replaced_rule_keeps_its_successor(make: MakeStores) -> None:
    """Fails if deleting the old, replaced rule also deletes the confirmed rule now in force."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    await stores.rules.save_replacement(_rule("new", RuleStatus.PROPOSED), RuleId("old"))
    await stores.rules.confirm_replacement(RuleId("new"))
    await stores.rules.delete(RuleId("old"))
    assert await _active_ids(stores) == ["new"]


async def contract_replacement_activates_only_through_confirm(make: MakeStores) -> None:
    """Fails if a pending or discarded replacement can be activated or re-enabled through the
    plain lifecycle, leaving it and the rule it replaces both active."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    await stores.rules.save_replacement(_rule("draft-1", RuleStatus.PROPOSED), RuleId("old"))
    await stores.rules.save_replacement(_rule("draft-2", RuleStatus.PROPOSED), RuleId("old"))
    with pytest.raises(IllegalLifecycleTransition, match="confirm"):
        await stores.rules.change_status(
            RuleId("draft-2"), RuleLifecycleAction.ACTIVATE, Actor.OWNER
        )
    with pytest.raises(IllegalLifecycleTransition, match="confirm"):
        await stores.rules.change_status(
            RuleId("draft-1"), RuleLifecycleAction.REENABLE, Actor.OWNER
        )
    discarded = await stores.rules.change_status(
        RuleId("draft-2"), RuleLifecycleAction.DISABLE, Actor.OWNER
    )
    assert discarded.status is RuleStatus.DISABLED  # Discard still works
    assert await _active_ids(stores) == ["old"]


async def contract_replaced_rule_cannot_be_reenabled(make: MakeStores) -> None:
    """Fails if a stale tab reactivates an ancestor alongside its confirmed successor."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    await stores.rules.save_replacement(_rule("new", RuleStatus.PROPOSED), RuleId("old"))
    await stores.rules.confirm_replacement(RuleId("new"))
    with pytest.raises(IllegalLifecycleTransition, match="replaced"):
        await stores.rules.change_status(RuleId("old"), RuleLifecycleAction.REENABLE, Actor.OWNER)
    assert await _active_ids(stores) == ["new"]


async def contract_replaced_rule_cannot_be_edited(make: MakeStores) -> None:
    """Fails if editing an already replaced ancestor creates a second successor branch."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    await stores.rules.save_replacement(_rule("new", RuleStatus.PROPOSED), RuleId("old"))
    await stores.rules.confirm_replacement(RuleId("new"))
    with pytest.raises(IllegalLifecycleTransition, match="replaced"):
        await stores.rules.save_replacement(_rule("late", RuleStatus.PROPOSED), RuleId("old"))
    with pytest.raises(KeyError, match="late"):
        await stores.rules.get(RuleId("late"))
    assert await _active_ids(stores) == ["new"]


async def contract_pending_replacement_cannot_be_an_edit_target(make: MakeStores) -> None:
    """Fails if editing a pending replacement can activate its child alongside the original."""
    stores = await make()
    await stores.rules.save(_rule("old"))
    await stores.rules.save_replacement(_rule("draft", RuleStatus.PROPOSED), RuleId("old"))
    with pytest.raises(IllegalLifecycleTransition, match="replacement"):
        await stores.rules.save_replacement(_rule("nested", RuleStatus.PROPOSED), RuleId("draft"))
    assert await _active_ids(stores) == ["old"]


async def contract_confirm_refuses_a_superseded_edit_target(make: MakeStores) -> None:
    """Fails if a pending edit can overwrite a newer review answer and leave both active."""
    from receptionist.core.learning_plan import CreateRule, DisableRule, RuleActive
    from tests.contracts.learning_contract import open_review, plan

    stores = await make()
    review_id = await open_review(stores)
    await stores.rules.save(_rule("old"))
    await stores.rules.save_replacement(_rule("draft", RuleStatus.PROPOSED), RuleId("old"))
    await stores.learning.apply(
        plan(
            review_id,
            preconditions=(RuleActive(RuleId("old")),),
            effects=(CreateRule(_rule("learned")), DisableRule(RuleId("old"), RuleId("learned"))),
        )
    )
    with pytest.raises(IllegalLifecycleTransition, match="replaced"):
        await stores.rules.confirm_replacement(RuleId("draft"))
    assert (await stores.rules.get(RuleId("draft"))).status is RuleStatus.PROPOSED
    assert await _active_ids(stores) == ["learned"]


async def contract_repeated_proposal_reuses_existing_rule(make: MakeStores) -> None:
    """Fails if checking the same instruction creates duplicate proposed or active rules."""
    stores = await make()
    first = _rule("first", RuleStatus.PROPOSED)
    assert await stores.rules.save_proposal(first) == first
    assert await stores.rules.save_proposal(_rule("second", RuleStatus.PROPOSED)) == first
    active = await stores.rules.change_status(
        first.rule_id, RuleLifecycleAction.ACTIVATE, Actor.OWNER
    )
    assert await stores.rules.save_proposal(_rule("third", RuleStatus.PROPOSED)) == active
    # A different action is a real proposal; a disabled rule must not be silently re-enabled.
    different = _rule("different", RuleStatus.PROPOSED, "block")
    assert await stores.rules.save_proposal(different) == different
    await stores.rules.change_status(first.rule_id, RuleLifecycleAction.DISABLE, Actor.OWNER)
    fresh = _rule("fresh", RuleStatus.PROPOSED)
    assert await stores.rules.save_proposal(fresh) == fresh
