"""The set of storage ports a contract suite runs against (fakes or Postgres)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from receptionist.brain.ports.directory import DirectorySource
from receptionist.brain.ports.storage import (
    BlockStore,
    CallStore,
    ContactDirectory,
    ContactWriter,
    JobQueue,
    LearningWriter,
    NameTokenStore,
    NoticeStore,
    NumberMemoryStore,
    OrgStore,
    OwnerStore,
    ReviewStore,
    RuleStore,
    TraceLabelStore,
)


@dataclass(frozen=True)
class Stores:
    contacts: ContactDirectory
    writer: ContactWriter
    tokens: NameTokenStore
    owner: OwnerStore
    rules: RuleStore
    memory: NumberMemoryStore
    calls: CallStore
    reviews: ReviewStore
    jobs: JobQueue
    labels: TraceLabelStore
    orgs: OrgStore
    notices: NoticeStore
    directory: DirectorySource  # reads what the stores above wrote
    learning: LearningWriter
    blocks: BlockStore


type MakeStores = Callable[[], Awaitable[Stores]]
