import ast
from pathlib import Path

from receptionist.core.identity.canonical import (
    NameConfirmation,
    canonicalise,
    find_candidates,
)
from receptionist.core.identity.keys import name_key
from receptionist.core.identity.name_index import (
    ContactTokenRow,
    NameTokenRow,
    TokenId,
    build_name_index,
)
from receptionist.core.models import IdentityStatus, PurposeCategory, RestrictedRequest
from receptionist.core.orgs import Org, OrgId, build_org_index
from receptionist.core.scoring import score_candidates
from tests.core.factories import (
    CONFIG,
    EMPTY_NAMES,
    EMPTY_ORGS,
    RAHUL_GUPTA,
    RAHUL_SHARMA,
    RAHUL_VERMA,
    SURESH_UNCLE,
    claims,
    index_for,
    raw_claims,
)

SOURCE = Path(__file__).resolve().parents[3] / "src" / "receptionist"


def test_devanagari_claim_matches_romanised_contact() -> None:
    """Fails if a caller who says "राहुल" isn't matched to the contact saved as "Rahul Sharma"
    with first-name evidence, so a known caller is screened as a stranger because our STT
    chose Devanagari (Review Focus 1)."""
    rows = (
        ContactTokenRow(RAHUL_SHARMA.contact_id, 0, TokenId("rahul")),
        ContactTokenRow(RAHUL_SHARMA.contact_id, 1, TokenId("sharma")),
    )
    names = build_name_index([NameTokenRow(TokenId("rahul"), None, "Rahul")], rows, [RAHUL_SHARMA])
    claim = claims(name="राहुल", names=names)

    found = find_candidates(claim.name, claim.surname, names, CONFIG.candidate_limit)
    record = score_candidates(claim, [RAHUL_SHARMA], names, CONFIG)

    assert found == (RAHUL_SHARMA.contact_id,)
    assert record.candidates[0].contact == RAHUL_SHARMA
    assert "first name" in record.candidates[0].evidence


def test_mixed_script_full_name() -> None:
    """Fails if a name said half in Devanagari ("राहुल Sharma") isn't split into first name and
    surname across scripts, so the surname can't pick Rahul Sharma out of the Rahuls."""
    contacts = [RAHUL_SHARMA, RAHUL_VERMA, RAHUL_GUPTA]
    names = index_for(contacts)
    claim = claims(name="राहुल Sharma", names=names)
    ids = find_candidates(claim.name, claim.surname, names, CONFIG.candidate_limit)
    record = score_candidates(claim, [c for c in contacts if c.contact_id in ids], names, CONFIG)
    assert ids[0] == RAHUL_SHARMA.contact_id
    assert record.status is IdentityStatus.SINGLE_STRONG
    assert record.candidates[0].contact == RAHUL_SHARMA


def test_find_candidates_ranks_by_overlap_then_id() -> None:
    """Fails if candidates aren't ranked by how many claimed tokens they share (then by id),
    or the limit isn't applied, so the scorer sees the wrong few contacts."""
    contacts = [RAHUL_VERMA, RAHUL_SHARMA, RAHUL_GUPTA, SURESH_UNCLE]
    names = index_for(contacts)
    claim = claims(name="Rahul", surname="Sharma", names=names)
    assert find_candidates(claim.name, claim.surname, names, 10) == (
        RAHUL_SHARMA.contact_id,
        RAHUL_GUPTA.contact_id,
        RAHUL_VERMA.contact_id,
    )
    assert find_candidates(claim.name, claim.surname, names, 1) == (RAHUL_SHARMA.contact_id,)
    assert find_candidates(None, None, names, 10) == ()


def test_canonicalise_fields() -> None:
    """Fails if step ①½ loses or misreads a claim field: labels in the name, the relationship
    group, context words, the company key and match, the intent, or the raw claims kept for
    display."""
    orgs = build_org_index([Org(OrgId("o-hdfc"), "HDFC Bank", (), (), True)])
    raw = raw_claims(
        name="Rahul bhaiya",
        relationship="college friend",
        org_name="HDFC Bank Ltd.",
        context_details=("we met in Pune",),
        requests=frozenset({RestrictedRequest.ADDRESS}),
        purpose=PurposeCategory.PERSONAL,
    )
    claim = canonicalise(raw, EMPTY_NAMES, orgs)
    assert claim.name is not None
    assert [t.surface for t in claim.name.tokens] == ["Rahul"]
    assert claim.name.tokens[0].key == name_key("Rahul")
    assert claim.surname is None
    assert claim.relationship_group == "friend"
    assert claim.context_words == frozenset({"college", "friend", "met", "pune"})
    assert claim.org is not None
    assert (claim.org.org_id, claim.org.key) == (OrgId("o-hdfc"), "hdfc bank")
    assert claim.intent.requests == frozenset({RestrictedRequest.ADDRESS})
    assert claim.intent.purpose is PurposeCategory.PERSONAL
    assert claim.name_confirmation is NameConfirmation.NONE
    assert claim.raw == raw


def test_label_only_name_is_no_name() -> None:
    """Fails if a name made only of labels ("Bhaiya") becomes a name, so a stranger saying
    "it's bhaiya" is matched to whoever has that word in their contact name."""
    assert canonicalise(raw_claims(name="Bhaiya ji"), EMPTY_NAMES, EMPTY_ORGS).name is None


def _python_files(*parts: str) -> list[Path]:
    paths: list[Path] = []
    for part in parts:
        target = SOURCE / part
        paths.extend([target] if target.is_file() else sorted(target.rglob("*.py")))
    return paths


def test_identity_code_takes_no_raw_claims() -> None:
    """Fails if scoring, risk, identity or the policy takes raw `Claims` or reads `.raw`,
    so perception noise (script, spelling) reaches a decision again (design §3.3). The one
    exemption is `canonicalise`, whose job is turning raw claims into canonical ones."""
    offenders: list[str] = []
    for path in _python_files("core/scoring.py", "core/risk.py", "core/identity", "core/policy.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            is_function = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            if is_function and node.name != "canonicalise":
                for argument in (*node.args.args, *node.args.kwonlyargs):
                    annotation = ast.unparse(argument.annotation) if argument.annotation else ""
                    if "Claims" in annotation.replace("CanonicalClaim", ""):
                        offenders.append(f"{path.name}:{node.lineno} {argument.arg}")
            if isinstance(node, ast.Attribute) and node.attr == "raw":
                offenders.append(f"{path.name}:{node.lineno} .raw")
    assert offenders == []


def test_only_name_key_calls_phonetic_key() -> None:
    """Fails if anything outside `core/names.py` and `core/identity/keys.py` calls
    `phonetic_key`, so some name comparison skips transliteration and the shared fold."""
    allowed = {SOURCE / "core" / "names.py", SOURCE / "core" / "identity" / "keys.py"}
    offenders: list[str] = []
    for path in _python_files("core", "brain", "adapters"):
        if path in allowed:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                called = node.func
                name = (
                    called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")
                )
                if name == "phonetic_key":
                    offenders.append(f"{path.relative_to(SOURCE)}:{node.lineno}")
    assert offenders == []


def test_org_surface_is_as_said_even_when_matched() -> None:
    """Fails if a company matched to a saved one is said by its saved name rather than as the
    caller said it (owner, 2026-11-15), or if the as-said text keeps stray whitespace."""
    orgs = build_org_index([Org(OrgId("o-hdfc"), "HDFC Bank", ("HDFC",), (), True)])
    matched = canonicalise(raw_claims(org_name="hdfc  bank ltd"), EMPTY_NAMES, orgs).org
    unknown = canonicalise(raw_claims(org_name="Zeta Loans"), EMPTY_NAMES, orgs).org
    assert matched is not None and (matched.org_id, matched.surface) == (
        OrgId("o-hdfc"),
        "hdfc bank ltd",
    )
    assert unknown is not None and (unknown.org_id, unknown.surface) == (None, "Zeta Loans")


def test_devanagari_claim_finds_contact_without_token_row() -> None:
    """Fails if a contact whose transliteration job hasn't run (no `name_tokens` row) isn't
    found and scored for a caller speaking Devanagari, end to end through `find_candidates`
    and scoring (Review Focus 2; whole-branch review M4)."""
    rows = (
        ContactTokenRow(RAHUL_SHARMA.contact_id, 0, TokenId("rahul")),
        ContactTokenRow(RAHUL_SHARMA.contact_id, 1, TokenId("sharma")),
    )
    names = build_name_index([], rows, [RAHUL_SHARMA])
    claim = claims(name="राहुल", surname="शर्मा", names=names)
    found = find_candidates(claim.name, claim.surname, names, CONFIG.candidate_limit)
    record = score_candidates(claim, [RAHUL_SHARMA], names, CONFIG)
    assert found == (RAHUL_SHARMA.contact_id,)
    assert record.status is IdentityStatus.SINGLE_STRONG
    assert record.candidates[0].evidence == ("first name", "surname")
