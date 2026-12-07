"use client";
// Try it after setup (redesign spec §7): who's calling, the conversation, and the owner's phone,
// on one screen. One voice call at a time.
import { useEffect, useState } from "react";

import { getHealth } from "@/api/onboarding";
import { OwnerConsole } from "@/app/owner/OwnerConsole";
import { useRoomCall, type RoomCallState } from "@/live/useRoomCall";

import { CallerList, type Caller } from "./CallerList";
import { Conversation } from "./Conversation";
import { formatIndianNumber } from "./randomNumber";

export const RECEPTIONIST_OFFLINE = "The receptionist is offline right now, so calls won't connect.";
const LIVE_STATES: ReadonlySet<RoomCallState> = new Set(["connecting", "ringing_agent", "in_call"]);
const STATUS: Partial<Record<RoomCallState, string>> = {
  connecting: "Calling…",
  ringing_agent: "Ringing…",
  in_call: "On the call. Speak now.",
  declined: "The call was declined without answering, like a blocked number on a phone.",
  unavailable: "The receptionist can't take calls until setup is finished.",
  ended: "Call ended",
};

function useIsReceptionistOnline(): boolean | null {
  const [isOnline, setIsOnline] = useState<boolean | null>(null);
  useEffect(() => {
    let isCurrent = true;
    getHealth().then(
      (health) => {
        if (isCurrent) setIsOnline(health.voice_worker.is_alive);
      },
      () => {
        if (isCurrent) setIsOnline(null);
      },
    );
    return () => {
      isCurrent = false;
    };
  }, []);
  return isOnline;
}

export function CallScreen({ ownerName }: { ownerName: string }) {
  const { state, callId, error, start, hangUp } = useRoomCall();
  const [caller, setCaller] = useState<Caller | null>(null);
  const isLive = LIVE_STATES.has(state);
  const isOnline = useIsReceptionistOnline();

  function call(next: Caller): void {
    setCaller(next);
    void start(next.numberE164);
  }

  return (
    <div className={`call-screen${isLive ? " call-screen--live" : ""}`}>
      <CallerList ownerName={ownerName} isDisabled={isLive} onCall={call} />
      <section className="call-stage" aria-labelledby="call-stage-heading">
        {caller === null ? (
          <div className="call-stage__empty">
            <h2 id="call-stage-heading" className="call-stage__title">
              Pick someone to call {ownerName} as
            </h2>
            <p className="muted">
              You&apos;ll talk to {ownerName}&apos;s receptionist with your microphone. Watch {ownerName}&apos;s phone to see what reaches
              them.
            </p>
            {isOnline === false && <p role="alert" className="error">{RECEPTIONIST_OFFLINE}</p>}
          </div>
        ) : (
          <>
            <header className="call-stage__header">
              <div>
                <h2 id="call-stage-heading" className="call-stage__title">
                  {caller.label}
                </h2>
                <p className="muted">{formatIndianNumber(caller.numberE164)}</p>
              </div>
              {isLive ? (
                <button type="button" className="button button--danger" onClick={() => void hangUp()}>
                  Hang up
                </button>
              ) : (
                <button type="button" className="button" onClick={() => call(caller)}>
                  Call again
                </button>
              )}
            </header>
            {(state === "failed" || STATUS[state]) && (
              <p role="status" data-testid="call-status" className={state === "failed" || state === "declined" ? "error" : "muted"}>
                {state === "failed" ? error : STATUS[state]}
              </p>
            )}
            {isOnline === false && !isLive && <p role="alert" className="error">{RECEPTIONIST_OFFLINE}</p>}
            {callId !== null && <Conversation callId={callId} ownerName={ownerName} />}
          </>
        )}
      </section>
      <OwnerConsole ownerName={ownerName} />
    </div>
  );
}
