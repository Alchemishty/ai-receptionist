"""Owner responses to mode notices, with durable replies explaining stale responses."""

from receptionist.brain.ports.storage import NoticeStore, OwnerStore
from receptionist.core.models import OwnerMode
from receptionist.core.triage.types import ModeSource, NoticeChoice, NoticeKind


class NoticeService:
    def __init__(self, notices: NoticeStore, owner: OwnerStore) -> None:
        self._notices = notices
        self._owner = owner

    async def respond(self, notice_id: str, choice: NoticeChoice) -> None:
        notice = await self._notices.get(notice_id)
        if notice.kind is NoticeKind.MODE_CHANGED and choice in {
            NoticeChoice.KEEP,
            NoticeChoice.REVERT,
        }:
            mode = OwnerMode.BUSY if choice is NoticeChoice.KEEP else OwnerMode.NORMAL
            changed = await self._owner.set_mode(mode, ModeSource.OWNER, None, ModeSource.AUTO)
            reply = f"mode set to {mode.value}" if changed else "mode already changed"
        elif notice.kind is NoticeKind.MODE_SUGGESTION and choice is NoticeChoice.SWITCH_TO_DND:
            await self._owner.set_mode(OwnerMode.DND, ModeSource.OWNER, None, None)
            reply = "mode set to dnd"
        elif notice.kind is NoticeKind.MODE_SUGGESTION and choice is NoticeChoice.DISMISS:
            reply = "dismissed"
        else:
            raise ValueError(f"notice kind {notice.kind} does not support choice {choice}")
        await self._notices.record_response(notice_id, choice, reply=reply)
