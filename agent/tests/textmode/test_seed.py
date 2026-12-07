"""Re-seeding keeps the owner's answers unless asked to reset."""

from dataclasses import replace

from receptionist.core.models import OwnerMode
from receptionist.textmode.composition import (
    Settings,
    build_stores,
    demo_owner,
    seed_demo_data,
)


async def test_seed_keeps_owner_choices() -> None:
    """Fails if running the seed again overwrites the owner's mode with the demo defaults,
    or if `reset=True` doesn't restore them."""
    stores = await build_stores(replace(Settings.for_tests(), seed_in_memory=False))
    await seed_demo_data(stores)
    await stores.owner.save_profile(replace(await stores.owner.get_profile(), mode=OwnerMode.BUSY))
    chosen = await stores.owner.get_profile()
    await seed_demo_data(stores)
    assert await stores.owner.get_profile() == chosen
    await seed_demo_data(stores, reset=True)
    assert await stores.owner.get_profile() == demo_owner()


async def test_reseed_skips_contacts_when_present() -> None:
    """Fails if a re-seed imports the demo contacts again over existing ones."""
    stores = await build_stores(replace(Settings.for_tests(), seed_in_memory=False))
    first = await seed_demo_data(stores)
    assert first.imported > 0
    again = await seed_demo_data(stores)
    assert (again.imported, again.new_tokens) == (0, ())


def test_seed_cli_accepts_reset() -> None:
    """Fails if `receptionist-seed --reset` isn't accepted, or reset is on by default."""
    from receptionist.textmode.cli import seed_arguments

    assert seed_arguments([]).reset is False
    assert seed_arguments(["--reset"]).reset is True
