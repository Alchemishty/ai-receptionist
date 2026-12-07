import pytest

from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.identity.consistency import (
    Changed,
    ConfirmField,
    Consistent,
    NameConfirmations,
    NeedsConfirmation,
    PairResolution,
    check_consistency,
    confusable,
    same_name,
    same_org,
)
from receptionist.core.identity.keys import name_key
from receptionist.core.orgs import OrgId
from tests.core.factories import CONFIG, claims

NONE_YET = NameConfirmations()


def _name(text: str) -> CanonicalClaim:
    return claims(name=text)


def _first_names(result: Consistent) -> list[str]:
    assert result.accepted_name is not None
    return [t.surface for t in result.accepted_name.tokens]


def test_spelling_and_script_are_not_changes() -> None:
    """Fails if a different spelling or script of the same name (our STT and extractor's
    choice, never the caller's) reads as a changed story (design §1)."""
    result = check_consistency([_name("Rahul"), _name("Raahul"), _name("राहुल")], NONE_YET, CONFIG)
    assert result == Consistent(_name("Rahul").name, None, unconfirmed=False)


def test_surname_added_is_same() -> None:
    """Fails if a caller who adds their surname ("Rahul" → "Rahul Sharma") is flagged, or if
    the fuller name isn't the one kept."""
    result = check_consistency(
        [_name("Rahul"), claims(name="Rahul", surname="Sharma")], NONE_YET, CONFIG
    )
    assert isinstance(result, Consistent)
    assert _first_names(result) == ["Rahul", "Sharma"]
    assert same_name(_name("Rahul").name, _name("Rahul Sharma").name)  # type: ignore[arg-type]  # both set


def test_org_suffix_is_same() -> None:
    """Fails if "HDFC" then "HDFC Bank" reads as a changed company."""
    result = check_consistency(
        [claims(org_name="HDFC"), claims(org_name="HDFC Bank")], NONE_YET, CONFIG
    )
    assert isinstance(result, Consistent)
    assert result.accepted_org is not None and result.accepted_org.key == "hdfc bank"


def test_generic_org_key_never_same() -> None:
    """Fails if a key of generic words alone ("Bank") counts as the same company as any bank,
    so "the bank" then "HDFC Bank" passes as one story."""
    bank, hdfc = claims(org_name="Bank").org, claims(org_name="HDFC Bank").org
    assert bank is not None and hdfc is not None
    assert not same_org(bank, hdfc)
    assert check_consistency(
        [claims(org_name="Bank"), claims(org_name="HDFC Bank")], NONE_YET, CONFIG
    ) == Changed(ConfirmField.ORG)


def test_same_saved_company_is_same() -> None:
    """Fails if two names matched to one saved company (by alias) read as a change."""
    a = claims(org_name="SBI")
    b = claims(org_name="State Bank of India")
    assert a.org is not None and b.org is not None
    org_id = OrgId("o-sbi")
    from dataclasses import replace

    assert same_org(replace(a.org, org_id=org_id), replace(b.org, org_id=org_id))


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("Rahul", "Rohit", True),
        ("Sanjay", "Sanjiv", True),
        ("Amit", "Anil", True),
        ("Rahul", "Ravi", False),
        ("Rahul", "Rajesh", False),
        ("Sunita", "Suresh", False),
        ("Priya", "Pooja", False),
        ("Rahul", "Vikram", False),
    ],
)
def test_confusable_table(a: str, b: str, expected: bool) -> None:
    """Fails if the mishearing rule (design §3.6 table) drifts: a pair our STT could confuse
    is flagged instead of confirmed, or a real change is waved through as a mishearing."""
    name_a, name_b = _name(a).name, _name(b).name
    assert name_a is not None and name_b is not None
    assert confusable(name_a, name_b, CONFIG) is expected


def test_confusable_change_needs_confirmation() -> None:
    """Fails if "Rahul" then "Rohit" is flagged (perception noise counted against the caller)
    instead of confirmed back once."""
    result = check_consistency([_name("Rahul"), _name("Rohit")], NONE_YET, CONFIG)
    assert result == NeedsConfirmation(ConfirmField.NAME, _name("Rohit").name, _name("Rahul").name)  # type: ignore[arg-type]  # both set
    assert isinstance(result, NeedsConfirmation)
    assert result.pair == (name_key("Rahul"), name_key("Rohit"))


def test_unconfusable_change_is_red_flag() -> None:
    """Fails if "Rahul" then "Vikram", which no mishearing explains, isn't a changed story, or
    is confirmed instead (Review Focus 4)."""
    history = [_name("Rahul"), _name("Vikram")]
    assert check_consistency(history, NONE_YET, CONFIG) == Changed(ConfirmField.NAME)


@pytest.mark.parametrize(
    ("resolution", "accepted_key", "expected"),
    [
        (PairResolution.HEARD, "rohit", ["Rohit"]),
        (PairResolution.EARLIER, "rahul", ["Rahul"]),
        (PairResolution.OTHER, "rahul", ["Rahul"]),
    ],
)
def test_resolved_pair_consistent(
    resolution: PairResolution, accepted_key: str, expected: list[str]
) -> None:
    """Fails if a confirmed pair is asked about again or flagged, or if the accepted name isn't
    the one the caller confirmed."""
    confirmations = NameConfirmations(
        {(name_key("Rahul"), name_key("Rohit")): (resolution, name_key(accepted_key))}, asked=1
    )
    result = check_consistency([_name("Rahul"), _name("Rohit")], confirmations, CONFIG)
    assert isinstance(result, Consistent)
    assert _first_names(result) == expected
    assert result.unconfirmed is False


def test_unanswered_pair_keeps_newest_unconfirmed() -> None:
    """Fails if a confirmation the caller didn't answer is asked again or flagged, instead of
    keeping the newest name as unconfirmed (owner: a weak signal)."""
    confirmations = NameConfirmations(
        {(name_key("Rahul"), name_key("Rohit")): (PairResolution.UNANSWERED, name_key("Rohit"))},
        asked=1,
    )
    result = check_consistency([_name("Rahul"), _name("Rohit")], confirmations, CONFIG)
    assert isinstance(result, Consistent)
    assert (_first_names(result), result.unconfirmed) == (["Rohit"], True)


def test_cap_reached_keeps_accepted_unconfirmed() -> None:
    """Fails if a third confusable variant is confirmed past the per-call cap of two (owner),
    or flagged, instead of keeping the accepted name as unconfirmed."""
    result = check_consistency(
        [_name("Rahul"), _name("Rohit")], NameConfirmations({}, asked=2), CONFIG
    )
    assert isinstance(result, Consistent)
    assert (_first_names(result), result.unconfirmed) == (["Rahul"], True)


def test_nameless_turns_skipped() -> None:
    """Fails if a turn with no name (or company) breaks the fold, or counts as a change."""
    history = [claims(), _name("Rahul"), claims(), _name("Rahul")]
    result = check_consistency(history, NONE_YET, CONFIG)
    assert result == Consistent(_name("Rahul").name, None, unconfirmed=False)
    assert check_consistency([], NONE_YET, CONFIG) == Consistent(None, None, unconfirmed=False)


def test_third_name_given_with_no_is_accepted() -> None:
    """Fails if "No, it's Vikram" after "Rahul / Rohit" is flagged as a change (D2: the name
    given with "no" is accepted without a consistency check)."""
    confirmations = NameConfirmations(
        {(name_key("Rahul"), name_key("Rohit")): (PairResolution.OTHER, name_key("Vikram"))},
        asked=1,
    )
    history = [_name("Rahul"), _name("Rohit"), _name("Vikram")]
    result = check_consistency(history, confirmations, CONFIG)
    assert isinstance(result, Consistent)
    assert _first_names(result) == ["Vikram"]


def test_change_outranks_confirmation() -> None:
    """Fails if a confusable name hides a company the caller changed outright: the change is
    the red flag, whatever else is pending."""
    history = [
        claims(name="Rahul", org_name="Acme Finance"),
        claims(name="Rohit", org_name="Zeta Loans"),
    ]
    assert check_consistency(history, NONE_YET, CONFIG) == Changed(ConfirmField.ORG)


def test_surname_only_pair_heard_keeps_new_surname() -> None:
    """Fails if a caller who confirms "Rahul Kumar" after "Rahul Sharma" keeps "Rahul Sharma":
    both share the first-name key, so a key lookup picks the earlier mention (id-4 review
    M3)."""
    sharma, kumar = claims(name="Rahul", surname="Sharma"), claims(name="Rahul", surname="Kumar")
    pair = (name_key("Rahul"), name_key("Rahul"))
    confirmations = NameConfirmations({pair: (PairResolution.HEARD, name_key("Rahul"))}, asked=1)
    result = check_consistency([sharma, kumar], confirmations, CONFIG)
    assert isinstance(result, Consistent)
    assert _first_names(result) == ["Rahul", "Kumar"]
