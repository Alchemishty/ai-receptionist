"""The ports and settings the API routes need, wired by a composition root."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from receptionist.api.learning import Learning
from receptionist.api.orgs import OrgActions
from receptionist.api.rate_limits import RequestLimits
from receptionist.api.text_calls import TextCalls
from receptionist.brain.call_admission import AdmissionGate
from receptionist.brain.notices import NoticeService
from receptionist.brain.ports.call_log import CallLogReader
from receptionist.brain.ports.demo_reset import DemoReset
from receptionist.brain.ports.live import CallRooms, ChangeFeed, RingAnswerStore
from receptionist.brain.ports.memory_read import MemoryReader
from receptionist.brain.ports.read_model import CallReadModel
from receptionist.brain.ports.speech_preview import SpeechPreview
from receptionist.brain.ports.storage import (
    BlockStore,
    ContactDirectory,
    ContactWriter,
    JobQueue,
    NameTokenStore,
    NoticeStore,
    NumberMemoryStore,
    OrgStore,
    OwnerStore,
    ReviewStore,
    RuleStore,
    TraceLabelStore,
)
from receptionist.brain.ports.tracing import Tracer
from receptionist.brain.review_sequences import ReviewSequences


@dataclass(frozen=True)
class ApiDeps:
    owner: OwnerStore  # health's owner-profile probe (L14) and the owner's mode
    notices: NoticeStore  # mark seen and read back a notice after a response
    notice_service: NoticeService  # owner responses, with guarded mode changes
    read_model: CallReadModel
    rings: RingAnswerStore
    changes: ChangeFeed
    labels: TraceLabelStore
    text_calls: TextCalls  # typed browser calls run in this process (web design §5.4a)
    rooms: CallRooms  # browser voice calls: LiveKit room tickets (web design §4.5)
    call_log: CallLogReader  # the owner's call log (web design §5.6)
    reviews: ReviewStore  # review items and the false-emergency rate
    learning: Learning  # review answers and plain-text rules (built on first use)
    rules: RuleStore  # the owner's rule lifecycle actions, edits and deletes
    memory: MemoryReader  # the Rules & Memory page's reads
    tracer: Tracer  # owner actions recorded as spans (rule deletes)
    orgs: OrgActions  # alias suggestions and confirmations (built on first use)
    org_store: OrgStore  # company creation, rejected variants, the alias-question switch
    number_memory: NumberMemoryStore  # "Forget this number"
    blocks: BlockStore  # the owner's manual block list
    contact_writer: ContactWriter  # contact edits
    directory: ContactDirectory  # demo contacts by name (Use the demo owner)
    tokens: NameTokenStore  # name token fixes; known tokens for contact edits
    jobs: JobQueue  # transliteration of a renamed contact's new tokens
    speech: SpeechPreview  # the name preview in the call voice (never stored)
    demo_reset: DemoReset  # Reset to demo, one transaction (refused while a call is live)
    web_origin: str  # the only browser origin CORS allows, e.g. http://localhost:3000
    # Shared call capacity (Plan 3d); None: guardrails off (local default).
    admission: AdmissionGate | None = None
    # Request limits on paid entry points (Plan 3d); None: off (local default).
    rate_limits: RequestLimits | None = None
    # How long the browser waits for the voice agent to join before giving up (L85).
    voice_agent_wait_seconds: int = 30
    # Read-only database/schema probe; absent for schema-export and in-memory apps.
    readiness_check: Callable[[], Awaitable[None]] | None = None
    # Path to the golden dataset file for the promote endpoint; None: 501.
    dataset_path: Path | None = None
    review_sequences: ReviewSequences | None = None
