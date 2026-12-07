"use client";
// The owner's phone on the Try it screen (redesign spec §7): a device with the owner's name and
// mode, the ringing card (Accept / Decline) and notifications. A banner shows whenever live
// updates are down, because a ring could be missed.
import { useLiveChanges } from "@/live/useLiveChanges";

import { ModeSwitch } from "./ModeSwitch";
import { NoticeList } from "./NoticeList";
import { OwnerPhone } from "./OwnerPhone";

export const NOT_CONNECTED_TEXT = "Not connected: rings may be missed. Reconnecting…";

export function OwnerConsole({ ownerName = "Owner" }: { ownerName?: string }) {
  const live = useLiveChanges(() => undefined, () => undefined);
  return (
    <section className="device" aria-label={`${ownerName}'s phone`}>
      <div className="device__notch" aria-hidden="true" />
      <header className="device__header">
        <p className="device__owner">{ownerName}&apos;s phone</p>
        <ModeSwitch />
      </header>
      {live !== "live" && <div role="alert" className="connection-banner">{NOT_CONNECTED_TEXT}</div>}
      <div className="device__rings">
        <OwnerPhone />
      </div>
      <section aria-labelledby="notices-heading" className="device__notices">
        <h2 id="notices-heading" className="device__label">
          Notifications
        </h2>
        <NoticeList />
      </section>
    </section>
  );
}
