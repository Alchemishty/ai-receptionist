import pytest

from receptionist.core.orgs import (
    AliasRejectedError,
    AliasRejection,
    Org,
    OrgId,
    build_org_index,
    code_alias_suggestions,
    match_org,
    near_miss,
    normalise_org_name,
    validate_alias,
)
from tests.core.factories import CONFIG


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("HDFC Bank Pvt. Ltd.", "hdfc bank"),
        ("Acme India Limited", "acme"),
        ("Acme India", "acme"),
        ("State Bank of India", "state bank of india"),
        ("\uff28\uff24\uff26\uff23  Bank", "hdfc bank"),  # full-width HDFC
        ("Tata & Sons", "tata sons"),
    ],
)
def test_normalise_org_names(name: str, key: str) -> None:
    """Fails if two spellings of one company get different keys (a legal suffix, punctuation,
    full-width letters), so the company is seen as changed or unknown, or if "of India" is
    stripped from a name it belongs to."""
    assert normalise_org_name(name) == key


def test_match_org_exact() -> None:
    """Fails if a claimed company isn't matched to its org by name or by a saved alias, or if
    a different company is matched by a looser rule than the exact key."""
    index = build_org_index(
        [
            Org(OrgId("o-hdfc"), "HDFC Bank Ltd.", ("HDFC",), (), True),
            Org(OrgId("o-acme"), "Acme Finance", (), (), True),
        ]
    )
    assert match_org("HDFC Bank", index) == OrgId("o-hdfc")
    assert match_org("hdfc", index) == OrgId("o-hdfc")
    assert match_org("Acme Finance Pvt Ltd", index) == OrgId("o-acme")
    assert match_org("Acme", index) is None
    assert match_org(None, index) is None
    assert index.orgs[OrgId("o-hdfc")].name == "HDFC Bank Ltd."


def test_empty_org_name_has_empty_key() -> None:
    """Fails if a name that's only punctuation or a legal suffix yields a non-empty key that
    could match a real company."""
    assert normalise_org_name(" Pvt. Ltd. ") == ""
    assert match_org("Ltd", build_org_index([Org(OrgId("o"), "Ltd Co", (), (), True)])) is None


HDFC = Org(OrgId("o-hdfc"), "HDFC Bank", (), (), True)
SBI = Org(OrgId("o-sbi"), "State Bank of India", (), ("state bank",), True)
ACME = Org(OrgId("o-acme"), "Acme Finance", (), (), True)
ALL = frozenset({HDFC.org_id, SBI.org_id, ACME.org_id})


def test_match_is_exact_on_confirmed_alias() -> None:
    """Fails if a variant matches a company before the owner confirms it as an alias (spec
    §7.8: until confirmed, the variant matches nothing), or doesn't once confirmed."""
    without = build_org_index([HDFC])
    with_alias = build_org_index([Org(HDFC.org_id, HDFC.name, ("HDFC",), (), True)])
    assert match_org("HDFC", without) is None
    assert match_org("HDFC", with_alias) == HDFC.org_id
    assert with_alias.orgs[HDFC.org_id].name == "HDFC Bank"


def test_code_suggestions() -> None:
    """Fails if the code-made alias suggestions miss the acronym or the name without its
    generic words, which the owner would otherwise have to type."""
    assert "sbi" in code_alias_suggestions("State Bank of India")
    assert "bde" in code_alias_suggestions("Blue Dart Express")
    assert "hdfc" in code_alias_suggestions("HDFC Bank Ltd")
    assert code_alias_suggestions("Swiggy") == ()


@pytest.mark.parametrize(
    ("alias", "org_id", "expected"),
    [
        ("HD", HDFC.org_id, AliasRejection.TOO_SHORT),
        ("Bank", HDFC.org_id, AliasRejection.GENERIC),
        ("India Services", HDFC.org_id, AliasRejection.GENERIC),
        ("Acme Finance Ltd", HDFC.org_id, AliasRejection.TAKEN),
        ("State Bank", SBI.org_id, AliasRejection.PREVIOUSLY_REJECTED),
        ("HDFC", HDFC.org_id, None),
    ],
)
def test_alias_validation(alias: str, org_id: OrgId, expected: AliasRejection | None) -> None:
    """Fails if an unsafe alias is accepted (spec §7.8 safety: minimum length, not generic
    alone, unique across companies, rejected ones remembered), or a good one is refused."""
    index = build_org_index([HDFC, SBI, ACME])
    assert validate_alias(alias, org_id, index, CONFIG) is expected


def test_alias_rejected_error_is_plain_language() -> None:
    """Fails if the rejection the owner sees doesn't name the alias and the reason plainly."""
    error = AliasRejectedError("bank", AliasRejection.GENERIC)
    assert isinstance(error, ValueError)
    assert (error.alias, error.reason) == ("bank", AliasRejection.GENERIC)
    assert str(error) == "'bank' is too generic to be a company alias"


@pytest.mark.parametrize(
    ("claimed", "candidates", "expected"),
    [
        ("HDFC", ALL, HDFC.org_id),
        ("ICICI", ALL, None),
        ("Acme Finanse", ALL, ACME.org_id),
        ("Bank", ALL, None),
        ("HDFC", frozenset({ACME.org_id}), None),
        ("SBI", ALL, SBI.org_id),
        ("HDFC Bank", ALL, None),  # already exact
    ],
)
def test_near_miss_cases(
    claimed: str, candidates: frozenset[OrgId], expected: OrgId | None
) -> None:
    """Fails if a near miss to a company with an active rule isn't found (so no alias question
    is ever asked), or a generic word, an unrelated name, an exact match or a company outside
    the candidates is reported as one."""
    assert near_miss(claimed, build_org_index([HDFC, SBI, ACME]), candidates) == expected


def test_near_miss_tie_is_none() -> None:
    """Fails if a claim close to two companies picks one of them, so the owner is asked about
    the wrong company."""
    first = Org(OrgId("o-1"), "Acme Finance", (), (), True)
    second = Org(OrgId("o-2"), "Acme Logistics", (), (), True)
    index = build_org_index([first, second])
    assert near_miss("Acme", index, frozenset({first.org_id, second.org_id})) is None


def test_near_miss_skips_rejected_variant() -> None:
    """Fails if a variant the owner answered "no" to is suggested for that company again
    (spec §7.8: rejected aliases are remembered and not suggested again)."""
    rejected = Org(HDFC.org_id, HDFC.name, HDFC.aliases, ("HDFC",), True)
    index = build_org_index([rejected])
    assert near_miss("HDFC", index, frozenset({HDFC.org_id})) is None
    assert near_miss("HDFC", build_org_index([HDFC]), frozenset({HDFC.org_id})) == HDFC.org_id
