from dataclasses import replace

from receptionist.core.models import IdentityStatus, Verification
from receptionist.core.scoring import score_candidates
from tests.core.factories import (
    CONFIG,
    RAHUL_GUPTA,
    RAHUL_SHARMA,
    RAHUL_VERMA,
    SURESH_UNCLE,
    claims,
    contact,
    index_for,
)


def test_three_rahuls_first_name_only_is_ambiguous() -> None:
    """Fails if a bare first name is resolved to one of several same-named contacts."""
    record = score_candidates(
        claims(name="Rahul"),
        [RAHUL_SHARMA, RAHUL_VERMA, RAHUL_GUPTA],
        index_for([RAHUL_SHARMA, RAHUL_VERMA, RAHUL_GUPTA]),
        CONFIG,
    )
    assert record.status is IdentityStatus.AMBIGUOUS


def test_surname_resolves_to_single_strong() -> None:
    """Fails if a surname doesn't disambiguate."""
    record = score_candidates(
        claims(name="Rahul", surname="Verma"),
        [RAHUL_SHARMA, RAHUL_VERMA],
        index_for([RAHUL_SHARMA, RAHUL_VERMA]),
        CONFIG,
    )
    assert record.status is IdentityStatus.SINGLE_STRONG
    assert record.candidates[0].contact.contact_id == RAHUL_VERMA.contact_id


def test_full_name_in_name_field_resolves() -> None:
    """Fails if 'Rahul Verma' said as one name isn't split into first name and surname."""
    record = score_candidates(
        claims(name="Rahul Verma"),
        [RAHUL_SHARMA, RAHUL_VERMA],
        index_for([RAHUL_SHARMA, RAHUL_VERMA]),
        CONFIG,
    )
    assert record.status is IdentityStatus.SINGLE_STRONG


def test_relationship_contradicting_tags_is_contradicted() -> None:
    """Fails if a claimed 'college friend' matching a contact tagged 'uncle' is accepted."""
    record = score_candidates(
        claims(name="Suresh", relationship="college friend"),
        [SURESH_UNCLE],
        index_for([SURESH_UNCLE]),
        CONFIG,
    )
    assert record.status is IdentityStatus.CONTRADICTED


def test_no_candidates_is_none() -> None:
    """Fails if a name with no contact match is treated as unresolved forever."""
    assert (
        score_candidates(claims(name="Arjun"), [], index_for([]), CONFIG).status
        is IdentityStatus.NONE
    )


def test_claimed_name_is_unverified() -> None:
    """Fails if a spoken name is ever treated as verified identity."""
    record = score_candidates(
        claims(name="Rahul", surname="Verma"), [RAHUL_VERMA], index_for([RAHUL_VERMA]), CONFIG
    )
    assert record.verification is Verification.CLAIMED_UNVERIFIED


def test_no_name_is_anonymous() -> None:
    """Fails if a caller who gave no name is marked as having claimed an identity."""
    assert (
        score_candidates(claims(), [RAHUL_VERMA], index_for([RAHUL_VERMA]), CONFIG).verification
        is Verification.ANONYMOUS
    )


def test_surname_mismatch_penalised() -> None:
    """Fails if a surname that contradicts the contact's ("Rahul Kapoor" vs Rahul Sharma) still
    scores like a first-name match, so the wrong Rahul is treated as found."""
    names = index_for([RAHUL_SHARMA])
    record = score_candidates(claims(name="Rahul", surname="Kapoor"), [RAHUL_SHARMA], names, CONFIG)
    assert record.candidates[0].evidence == ("first name", "surname mismatch")
    assert record.status is IdentityStatus.NONE


def test_alias_counts_as_first_name() -> None:
    """Fails if a caller giving the contact's saved nickname gets no first-name evidence."""
    bunty = contact("c-b", "Vikram Singh")
    bunty = replace(bunty, aliases=("Bunty",))
    record = score_candidates(claims(name="Bunty"), [bunty], index_for([bunty]), CONFIG)
    assert record.candidates[0].evidence == ("first name",)


def test_surname_said_as_first_name_is_not_first_name() -> None:
    """Fails if a caller's first name is matched against a contact's surname ("Sharma" said
    as the name), so first-name evidence is given for the wrong part of the name."""
    record = score_candidates(
        claims(name="Sharma"), [RAHUL_SHARMA], index_for([RAHUL_SHARMA]), CONFIG
    )
    assert record.candidates == ()


def test_surname_matches_alias_tokens() -> None:
    """Fails if a claimed surname is checked only against the display name's later tokens,
    so a contact saved by nickname ("Pappu", alias "Rahul Sharma") is screened as a stranger
    when the caller gives their full name (id-3 review I1)."""
    pappu = replace(contact("c-p", "Pappu"), aliases=("Rahul Sharma",))
    record = score_candidates(
        claims(name="Rahul", surname="Sharma"), [pappu], index_for([pappu]), CONFIG
    )
    assert record.candidates[0].evidence == ("first name", "surname")
    assert record.status is IdentityStatus.SINGLE_STRONG


def test_saved_name_label_is_inferred_context() -> None:
    """Fails if a label word in the saved name ("Rahul Office") doesn't count as context
    when the caller says it, or is reported as an owner-provided fact (owner, 2026-11-18:
    saved names carry real context; inferred labels are kept apart from owner facts)."""
    office = contact("c-ro", "Rahul Office", None, ())
    gym = contact("c-rg2", "Rahul Gym", None, ())
    record = score_candidates(
        claims(name="Rahul", context_details=("calling from the office",)),
        [office, gym],
        index_for([office, gym]),
        CONFIG,
    )
    top = record.candidates[0]
    assert top.contact.contact_id == office.contact_id
    assert "context inferred from saved name: office" in top.evidence
    assert not any(e.startswith("context:") for e in top.evidence)


def test_inferred_label_never_contradicts() -> None:
    """Fails if a kinship word in the saved name ("Suresh Mama") contradicts a claimed
    relationship and raises a red flag: only owner-provided relationships can contradict."""
    mama = contact("c-sm", "Suresh Mama", None, ())
    record = score_candidates(
        claims(name="Suresh", relationship="college friend"),
        [mama],
        index_for([mama]),
        CONFIG,
    )
    assert record.status is not IdentityStatus.CONTRADICTED
