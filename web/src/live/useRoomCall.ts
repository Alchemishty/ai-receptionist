"use client";
// One browser voice call in a LiveKit room (web design §4.5): ask the API for a ticket, join,
// publish the microphone and play the receptionist's audio. The agent participant announces
// the call through its attributes: `call_id`, and `call_status` (answered | declined |
// unavailable | failed). The browser sends only the number and its audio (A1).
import {
  Room,
  RoomEvent,
  Track,
  type LocalAudioTrack,
  type Participant,
  type RemoteAudioTrack,
  type RemoteTrack,
} from "livekit-client";
import { useCallback, useEffect, useRef, useState } from "react";

import { cancelVoiceTicket, startVoiceCall } from "@/api/simulator";
import { describeLoadError } from "@/app/traces/TraceList";

import { prepareMicrophone } from "./microphone";
import { currentPlaybackVolume, SPEAKER_VOLUME } from "./playbackVolume";

export type RoomCallState =
  | "idle"
  | "connecting"
  | "ringing_agent"
  | "in_call"
  | "declined"
  | "unavailable"
  | "ended"
  | "failed";

export type RoomCall = {
  state: RoomCallState;
  callId: string | null;
  error: string | null; // set with state "failed"
  start: (callerNumber: string) => Promise<void>;
  hangUp: () => Promise<void>;
};

export const SETUP_FAILED_MESSAGE = "Call couldn't start";
export const AGENT_NEVER_JOINED_MESSAGE = "The receptionist didn't join. Try again in a moment.";
const TERMINAL_BY_STATUS: Record<string, RoomCallState> = {
  declined: "declined",
  unavailable: "unavailable",
  failed: "failed",
};

function microphoneMessage(error: unknown): string {
  // A browser's DOMException carries the reason in `message` (not always an Error subclass).
  const hasMessage = typeof error === "object" && error !== null && "message" in error;
  const reason = hasMessage ? String(error.message) : String(error);
  return `Microphone unavailable: ${reason}`;
}

/** One call's own state, so a late event from an earlier room never touches the next call. */
type CallSession = {
  room: Room | null;
  microphone: LocalAudioTrack | null;
  status: string | null; // the agent's last call_status
  isCancelled: boolean; // hang-up, unmount or join timeout, possibly before the room exists
  hasFailedLocally: boolean; // our own failure: the disconnect mustn't overwrite it
  permitId: string | null; // the ticket's pending capacity slot (null when guardrails are off)
  hasCancelledPermit: boolean;
  joinTimer: ReturnType<typeof setTimeout> | null;
};

/** Free the ticket's pending slot if no agent ever reported (Plan 3d). Once per session; a
 * failure is ignored: the reservation lapses at its deadline, and an active call is never
 * freed by this (the server refuses). */
function cancelPendingTicket(session: CallSession): void {
  if (session.permitId === null || session.status !== null || session.hasCancelledPermit) return;
  session.hasCancelledPermit = true;
  cancelVoiceTicket(session.permitId).catch(() => undefined);
}

function stopJoinTimer(session: CallSession): void {
  if (session.joinTimer !== null) clearTimeout(session.joinTimer);
  session.joinTimer = null;
}

export function useRoomCall(): RoomCall {
  const [state, setState] = useState<RoomCallState>("idle");
  const [callId, setCallId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const current = useRef<CallSession | null>(null);

  const start = useCallback(async (callerNumber: string) => {
    if (current.current) {
      current.current.isCancelled = true;
      stopJoinTimer(current.current);
      cancelPendingTicket(current.current);
      current.current.microphone?.stop();
      void current.current.room?.disconnect();
    }
    const session: CallSession = {
      room: null,
      microphone: null,
      status: null,
      isCancelled: false,
      hasFailedLocally: false,
      permitId: null,
      hasCancelledPermit: false,
      joinTimer: null,
    };
    current.current = session;
    const isCurrent = () => current.current === session;
    setState("connecting");
    setCallId(null);
    setError(null);
    let ticket;
    try {
      ticket = await startVoiceCall(callerNumber.trim());
    } catch (failure: unknown) {
      if (!isCurrent() || session.isCancelled) return; // a hang-up isn't a failure
      setError(describeLoadError(failure));
      setState("failed");
      return;
    }
    session.permitId = ticket.permit_id;
    if (session.isCancelled) {
      cancelPendingTicket(session); // the ticket arrived after the hang-up: free its slot
      if (isCurrent()) setState("ended"); // hung up before the room existed: never join
      return;
    }
    const room = new Room();
    session.room = room;
    session.joinTimer = setTimeout(() => {
      // No agent status within the configured wait (worker down or busy, L85): give up.
      if (!isCurrent() || session.isCancelled || session.status !== null) return;
      session.isCancelled = true;
      session.hasFailedLocally = true;
      session.microphone?.stop();
      setError(AGENT_NEVER_JOINED_MESSAGE);
      setState("failed");
      cancelPendingTicket(session);
      void room.disconnect();
    }, ticket.agent_wait_seconds * 1000);
    const readAttributes = (participant: Participant) => {
      if (!isCurrent() || session.isCancelled) return;
      const attributes = participant.attributes;
      if (attributes.call_id) setCallId(attributes.call_id);
      const status = attributes.call_status;
      if (!status) return;
      session.status = status;
      stopJoinTimer(session); // an agent reported: the wait is over
      if (status === "answered") setState("in_call");
    };
    const playing: { track: RemoteTrack; elements: HTMLMediaElement[] }[] = [];
    // Half volume on speakers, full on headphones; re-checked when an output is plugged in.
    const applyPlaybackVolume = async () => {
      const volume = await currentPlaybackVolume();
      for (const { track } of playing) (track as RemoteAudioTrack).setVolume(volume);
    };
    const onDeviceChange = () => void applyPlaybackVolume();
    navigator.mediaDevices?.addEventListener("devicechange", onDeviceChange);
    room.on(RoomEvent.ParticipantConnected, readAttributes);
    room.on(RoomEvent.ParticipantAttributesChanged, (_changed: Record<string, string>, participant: Participant) => {
      readAttributes(participant);
    });
    room.on(RoomEvent.TrackSubscribed, (track: RemoteTrack) => {
      if (track.kind !== Track.Kind.Audio) return;
      const element = track.attach();
      element.hidden = true;
      document.body.appendChild(element);
      (track as RemoteAudioTrack).setVolume(SPEAKER_VOLUME); // until the outputs are checked
      playing.push({ track, elements: [element] });
      void applyPlaybackVolume();
    });
    room.on(RoomEvent.Disconnected, () => {
      stopJoinTimer(session);
      session.microphone?.stop();
      navigator.mediaDevices?.removeEventListener("devicechange", onDeviceChange);
      for (const { track, elements } of playing) {
        track.detach();
        for (const element of elements) element.remove();
      }
      playing.length = 0;
      if (!isCurrent() || session.hasFailedLocally) return;
      const terminal = TERMINAL_BY_STATUS[session.status ?? ""];
      if (terminal === "failed") setError(SETUP_FAILED_MESSAGE);
      setState(terminal ?? "ended");
    });
    // Prepare capture before joining: joining can immediately start the receptionist's
    // greeting. AEC must already be active when its first speaker audio reaches the mic.
    try {
      session.microphone = await prepareMicrophone();
      if (session.isCancelled) {
        session.microphone.stop();
        return;
      }
    } catch (failure: unknown) {
      session.microphone?.stop();
      if (session.isCancelled) return;
      session.hasFailedLocally = true;
      stopJoinTimer(session);
      cancelPendingTicket(session);
      if (isCurrent()) {
        setError(microphoneMessage(failure));
        setState("failed");
      }
      await room.disconnect();
      return;
    }
    try {
      await room.connect(ticket.livekit_url, ticket.participant_token);
    } catch (failure: unknown) {
      // livekit-client rejects connect() when disconnect() cancels it: a hang-up, not a failure.
      session.microphone.stop();
      if (session.isCancelled) return;
      stopJoinTimer(session);
      cancelPendingTicket(session);
      session.hasFailedLocally = true;
      if (isCurrent()) {
        setError(`Couldn't join the call: ${describeLoadError(failure)}`);
        setState("failed");
      }
      await room.disconnect();
      return;
    }
    if (session.isCancelled) {
      await room.disconnect(); // hung up while joining: leave before the mic is published
      return;
    }
    if (isCurrent()) setState((now) => (now === "connecting" ? "ringing_agent" : now));
    try {
      await room.localParticipant.publishTrack(session.microphone, { source: Track.Source.Microphone });
    } catch (failure: unknown) {
      session.microphone.stop();
      session.hasFailedLocally = true;
      if (isCurrent()) {
        setError(microphoneMessage(failure));
        setState("failed");
      }
      await room.disconnect();
      return;
    }
    if (session.isCancelled) await room.disconnect(); // hung up while the mic was starting
  }, []);

  const hangUp = useCallback(async () => {
    const session = current.current;
    if (!session) return;
    session.isCancelled = true;
    session.microphone?.stop();
    stopJoinTimer(session);
    cancelPendingTicket(session); // hung up before an agent reported: free the pending slot
    if (session.room) await session.room.disconnect();
    else setState("ended");
  }, []);

  useEffect(() => () => {
    const session = current.current;
    if (!session) return;
    session.isCancelled = true; // leaving the page ends the call and frees the mic
    session.microphone?.stop();
    stopJoinTimer(session);
    cancelPendingTicket(session);
    void session.room?.disconnect();
  }, []);

  return { state, callId, error, start, hangUp };
}
