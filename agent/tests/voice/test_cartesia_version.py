"""The speech preview's Cartesia API version stays the call plugin's."""

from livekit.plugins.cartesia.constants import API_VERSION

from receptionist.adapters.cartesia_speech import CARTESIA_API_VERSION


def test_cartesia_version_matches_livekit_plugin() -> None:
    """Fails if a LiveKit plugin upgrade changes the Cartesia API version the call uses while
    the name preview keeps the old one, so the preview could sound different from the call."""
    assert CARTESIA_API_VERSION == API_VERSION
