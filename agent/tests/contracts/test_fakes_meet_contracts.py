import pytest

from receptionist.adapters.fakes.directory import InMemoryDirectorySource
from receptionist.adapters.fakes.storage import in_memory_stores
from receptionist.brain.ports.storage import EntryPoint
from tests.contracts.storage_contract import ALL_CONTRACTS
from tests.contracts.stores import Stores


async def make_fake_stores() -> Stores:
    bundle = in_memory_stores()
    return Stores(
        bundle.contacts,
        bundle.contacts,
        bundle.contacts,
        bundle.owner,
        bundle.rules,
        bundle.memory,
        bundle.calls,
        bundle.reviews,
        bundle.jobs,
        bundle.labels,
        bundle.orgs,
        bundle.notices,
        InMemoryDirectorySource(bundle),
        bundle.learning,
        bundle.blocks,
    )


@pytest.mark.parametrize("contract", ALL_CONTRACTS, ids=lambda c: c.__name__)
async def test_fake_storage_meets_contract(contract) -> None:  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
    """Fails if a fake drifts from the storage contract, making pipeline tests untrustworthy."""
    await contract(make_fake_stores)


async def test_fake_fail_mode_raises_transient() -> None:
    """Fails if the fake call store in fail mode raises an untyped error (or nothing), so
    tests of the write queue's retries and outage breaker can't simulate a database outage."""
    from receptionist.adapters.fakes.storage import InMemoryCallStore
    from receptionist.brain.ports.storage import NewCall, TransientStorageError
    from receptionist.core.call.events import CallerHungUp
    from receptionist.core.ids import CallId
    from tests.contracts.storage_contract import T0

    calls = InMemoryCallStore()
    call_id = CallId("call-a")
    await calls.create(NewCall(call_id, None, "anon", None, "v1", T0, entry_point=EntryPoint.TEXT))
    calls.is_failing = True
    with pytest.raises(TransientStorageError, match="fail mode"):
        await calls.append_event(call_id, CallerHungUp(event_id="e1", occurred_at=T0))
    with pytest.raises(TransientStorageError, match="fail mode"):
        await calls.create(
            NewCall(CallId("call-b"), None, "anon", None, "v1", T0, entry_point=EntryPoint.TEXT)
        )
    calls.is_failing = False
    assert (await calls.load_for_post_call(call_id)).events == ()


async def test_fake_eval_scores_meet_contract() -> None:
    """Fails if the fake eval score store differs from Postgres on order or re-scoring (the
    review: the two were tested separately and could drift)."""
    from receptionist.adapters.fakes.storage import InMemoryEvalScores
    from tests.contracts.eval_scores_contract import contract_eval_scores

    await contract_eval_scores(InMemoryEvalScores())
