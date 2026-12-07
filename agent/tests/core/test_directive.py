import pytest

from receptionist.core.directive import Directive, Goal


def test_disclosable_only_delivery_instructions() -> None:
    """Fails if a directive can mark anything but delivery instructions as disclosable."""
    with pytest.raises(ValueError, match="disclosable"):
        Directive(Goal.TAKE_MESSAGE, "", frozenset(), frozenset({"owner_location"}))


def test_faq_is_disclosable_item() -> None:
    """Fails if the delivery FAQ can't be marked disclosable (so a rider never hears it), or
    if adding it opened the set to anything else, such as the owner's home address."""
    Directive(Goal.GIVE_DELIVERY_INSTRUCTIONS, "", frozenset(), frozenset({"delivery_faq"}))
    with pytest.raises(ValueError, match="disclosable"):
        Directive(Goal.TAKE_MESSAGE, "", frozenset(), frozenset({"home_address"}))


def test_delivery_directive_discloses_instructions_and_faq() -> None:
    """Fails if the delivery directive stops disclosing either the instructions or the FAQ,
    so the Responder can't answer a rider from them (spec §7.5 Delivery)."""
    from receptionist.core import directives

    assert directives.give_delivery_instructions().disclosable == frozenset(
        {"delivery_instructions", "delivery_faq"}
    )
