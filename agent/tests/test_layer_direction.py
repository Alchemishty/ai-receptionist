"""Import directions from docs/architecture.md, checked on the source tree."""

import ast
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src" / "receptionist"


def _imports(path: Path) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    return [n for n in names if n.startswith("receptionist")]


def test_adapters_import_only_core_ports_and_their_own_package() -> None:
    """Fails if an adapter reaches into brain internals or calls another adapter."""
    offenders = []
    for path in (SOURCE / "adapters").rglob("*.py"):
        package = path.relative_to(SOURCE / "adapters").parts[0]
        own = f"receptionist.adapters.{package.removesuffix('.py')}"
        for name in _imports(path):
            allowed = (
                name.startswith(("receptionist.core", "receptionist.brain.ports", own))
                or name == "receptionist.adapters"
            )
            if not allowed:
                offenders.append(f"{path.relative_to(SOURCE)} imports {name}")
    assert offenders == []


def test_core_imports_only_core() -> None:
    """Fails if pure core logic depends on any other layer."""
    offenders = [
        f"{p.relative_to(SOURCE)} imports {n}"
        for p in (SOURCE / "core").rglob("*.py")
        for n in _imports(p)
        if not n.startswith("receptionist.core")
    ]
    assert offenders == []


def test_brain_never_imports_adapters_or_entry_points() -> None:
    """Fails if orchestration depends on a vendor adapter or an entry point."""
    banned = ("receptionist.adapters", "receptionist.textmode")
    offenders = [
        f"{p.relative_to(SOURCE)} imports {n}"
        for p in (SOURCE / "brain").rglob("*.py")
        for n in _imports(p)
        if n.startswith(banned)
    ]
    assert offenders == []


def test_composition_is_only_place_adapters_are_built() -> None:
    """Fails if any module outside composition.py imports receptionist.adapters."""
    offenders = [
        f"{p.relative_to(SOURCE)} imports {n}"
        for p in SOURCE.rglob("*.py")
        if not p.relative_to(SOURCE).as_posix().startswith("adapters/")
        and p.name != "composition.py"
        for n in _imports(p)
        if n.startswith("receptionist.adapters")
    ]
    assert offenders == []


def test_api_is_not_imported_by_other_layers() -> None:
    """Fails if core/brain/adapters/voice/textmode depend on the API entry point."""
    offenders = [
        f"{p.relative_to(SOURCE)} imports {n}"
        for p in SOURCE.rglob("*.py")
        if p.relative_to(SOURCE).parts[0] != "api"
        for n in _imports(p)
        if n.startswith("receptionist.api")
    ]
    assert offenders == []


def _all_imports(path: Path) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.append(node.module)
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    return names


VOICE_ONLY_PACKAGES = ("livekit", "sounddevice", "deepgram", "cartesia")


LIVEKIT_ROOMS_ADAPTER = ("adapters", "livekit_rooms")  # mints room tokens for the API


def _may_import(relative: Path, package: str) -> bool:
    if relative.parts[0] == "voice":
        return True
    return package == "livekit" and relative.parts[:2] == LIVEKIT_ROOMS_ADAPTER


def test_livekit_imports_allowed_only_in_voice_and_livekit_rooms() -> None:
    """Fails if LiveKit, sounddevice or a Deepgram/Cartesia SDK is imported outside `voice/`,
    except LiveKit itself in `adapters/livekit_rooms/` (the API's room tokens): `brain`,
    `core` and the API routes must stay free of audio vendors (dependency inversion)."""
    offenders = [
        f"{p.relative_to(SOURCE)} imports {n}"
        for p in SOURCE.rglob("*.py")
        for n in _all_imports(p)
        if n.split(".")[0] in VOICE_ONLY_PACKAGES
        and not _may_import(p.relative_to(SOURCE), n.split(".")[0])
    ]
    assert offenders == []


def test_livekit_rooms_rule_rejects_other_vendors_and_places() -> None:
    """Fails if the LiveKit exception widens to other audio vendors or other adapters."""
    assert _may_import(Path("adapters/livekit_rooms/rooms.py"), "livekit")
    assert not _may_import(Path("adapters/livekit_rooms/rooms.py"), "deepgram")
    assert not _may_import(Path("adapters/postgres/rooms.py"), "livekit")
    assert not _may_import(Path("api/routes/simulator.py"), "livekit")


def test_bedrock_client_built_only_in_composition() -> None:
    """Fails if a Bedrock SDK client is created outside a composition root, including benchmark
    code."""
    offenders = []
    for path in SOURCE.rglob("*.py"):
        if path.name == "composition.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "AsyncAnthropicBedrock"
            ):
                offenders.append(str(path.relative_to(SOURCE)))
    assert offenders == []
