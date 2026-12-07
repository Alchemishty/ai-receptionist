import { act, renderHook, waitFor } from "@testing-library/react";
import { createLocalAudioTrack, RoomEvent, type LocalAudioTrack } from "livekit-client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { cancelVoiceTicket, startVoiceCall } from "@/api/simulator";
import { FakeAudioTrack, FakeRemoteParticipant, FakeRoom, latestRoom } from "@/testing/FakeLiveKitRoom";

import { SPEAKER_VOLUME } from "./playbackVolume";
import { AGENT_NEVER_JOINED_MESSAGE, useRoomCall } from "./useRoomCall";

vi.mock("livekit-client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("livekit-client")>()),
  createLocalAudioTrack: vi.fn(),
  Room: (await import("@/testing/FakeLiveKitRoom")).FakeRoom,
}));
vi.mock("@/api/simulator", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/simulator")>()),
  startVoiceCall: vi.fn(),
  cancelVoiceTicket: vi.fn(),
}));
const captureMock = vi.mocked(createLocalAudioTrack);
let microphone: { mediaStreamTrack: { getSettings: () => MediaTrackSettings; getCapabilities: () => MediaTrackCapabilities; applyConstraints: ReturnType<typeof vi.fn> }; stop: ReturnType<typeof vi.fn> };
const startMock = vi.mocked(startVoiceCall);
const cancelMock = vi.mocked(cancelVoiceTicket);

beforeEach(() => {
  FakeRoom.instances = [];
  microphone = { mediaStreamTrack: { getSettings: () => ({ echoCancellation: true }), getCapabilities: () => ({}), applyConstraints: vi.fn(async () => undefined) }, stop: vi.fn() };
  captureMock.mockReset();
  captureMock.mockResolvedValue(microphone as unknown as LocalAudioTrack);
  startMock.mockReset();
  cancelMock.mockReset();
  cancelMock.mockResolvedValue({ cancelled: true });
  startMock.mockResolvedValue({ room_name: "sim-1", participant_token: "jwt", livekit_url: "wss://lk.test", permit_id: null, agent_wait_seconds: 30 });
});
afterEach(() => {
  document.body.innerHTML = "";
});

async function started() {
  const hook = renderHook(() => useRoomCall());
  await act(async () => hook.result.current.start("98200"));
  return hook;
}

describe("useRoomCall", () => {
  it("publishes mic and plays agent audio (fails if the caller can't be heard or can't hear the receptionist)", async () => {
    const hook = await started();
    const room = latestRoom();
    expect(startMock).toHaveBeenCalledWith("98200");
    expect(room.connectedTo).toEqual({ url: "wss://lk.test", token: "jwt" });
    expect(captureMock).toHaveBeenCalledWith({ echoCancellation: true, noiseSuppression: true, autoGainControl: true, voiceIsolation: false });
    expect(room.localParticipant.publishTrack).toHaveBeenCalledWith(microphone, { source: "microphone" });
    expect(hook.result.current.state).toBe("ringing_agent");
    const track = new FakeAudioTrack();
    act(() => room.emit(RoomEvent.TrackSubscribed, track, {}, new FakeRemoteParticipant("agent")));
    const played = track.attached[0];
    expect(played?.isConnected).toBe(true); // attached to the page, so it plays
    act(() => room.emit(RoomEvent.Disconnected));
    expect(track.detachCount).toBe(1);
    expect(played?.isConnected).toBe(false);
  });

  it("plays the receptionist at speaker volume on speakers (fails if speaker audio stays loud enough to echo into the mic)", async () => {
    await started();
    const track = new FakeAudioTrack();
    act(() => latestRoom().emit(RoomEvent.TrackSubscribed, track, {}, new FakeRemoteParticipant("agent")));
    await act(async () => undefined); // let the output check settle
    expect(track.volume).toBe(SPEAKER_VOLUME);
  });

  it("plays at full volume on headphones, rechecked on device change (fails if headphone users are left at speaker volume)", async () => {
    let outputs = [{ kind: "audiooutput", deviceId: "default", label: "Default - MacBook Pro Speakers" }];
    const listeners: (() => void)[] = [];
    vi.stubGlobal("navigator", {
      mediaDevices: {
        enumerateDevices: async () => outputs,
        addEventListener: (_type: string, listener: () => void) => listeners.push(listener),
        removeEventListener: vi.fn(),
      },
    });
    try {
      await started();
      const track = new FakeAudioTrack();
      act(() => latestRoom().emit(RoomEvent.TrackSubscribed, track, {}, new FakeRemoteParticipant("agent")));
      await act(async () => undefined);
      expect(track.volume).toBe(SPEAKER_VOLUME);
      outputs = [{ kind: "audiooutput", deviceId: "default", label: "Default - AirPods Pro" }];
      await act(async () => listeners.forEach((listener) => listener()));
      expect(track.volume).toBe(1);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("reads call id from agent attributes (fails if the simulator can't show the transcript or trace for this call)", async () => {
    const hook = await started();
    act(() => { latestRoom().agentSets({ call_id: "call-9", call_status: "answered" }); });
    expect(hook.result.current.callId).toBe("call-9");
    expect(hook.result.current.state).toBe("in_call");
  });

  it("reads attributes already set when the agent's participant connects (fails if a fast agent's call id is missed)", async () => {
    const hook = await started();
    act(() => latestRoom().emit(RoomEvent.ParticipantConnected, new FakeRemoteParticipant("agent", { call_id: "call-3", call_status: "answered" })));
    expect(hook.result.current.callId).toBe("call-3");
    expect(hook.result.current.state).toBe("in_call");
  });

  it.each([
    ["declined", "declined"],
    ["unavailable", "unavailable"],
    ["failed", "failed"],
  ] as const)("a room closed after call_status=%s ends as %s (fails if a refused call reads as a normal end)", async (status, expected) => {
    const hook = await started();
    act(() => { latestRoom().agentSets({ call_status: status }); });
    act(() => latestRoom().emit(RoomEvent.Disconnected));
    expect(hook.result.current.state).toBe(expected);
    if (expected === "failed") expect(hook.result.current.error).toBe("Call couldn't start");
  });

  it("hang up disconnects and ends (fails if the room stays open after the tester hangs up)", async () => {
    const hook = await started();
    act(() => { latestRoom().agentSets({ call_id: "call-9", call_status: "answered" }); });
    await act(async () => hook.result.current.hangUp());
    expect(latestRoom().disconnectCount).toBe(1);
    expect(hook.result.current.state).toBe("ended");
    expect(hook.result.current.callId).toBe("call-9"); // kept for the trace link
  });

  it("mic denied shows failure (fails if a call without a microphone looks connected or keeps the room open)", async () => {
    startMock.mockResolvedValue({ room_name: "sim-1", participant_token: "jwt", livekit_url: "wss://lk.test", permit_id: null, agent_wait_seconds: 30 });
    const hook = renderHook(() => useRoomCall());
    captureMock.mockRejectedValue(new DOMException("Permission denied", "NotAllowedError"));
    await act(async () => hook.result.current.start("98200"));
    expect(hook.result.current.state).toBe("failed");
    expect(hook.result.current.error).toBe("Microphone unavailable: Permission denied");
    expect(latestRoom().disconnectCount).toBe(1);
  });

  it("a refused API request fails with the server's detail (fails if a 503 is hidden)", async () => {
    startMock.mockRejectedValue(new ApiError(503, "voice_unavailable", "LIVEKIT_URL: required for browser voice calls is not set"));
    const hook = renderHook(() => useRoomCall());
    await act(async () => hook.result.current.start("98200"));
    expect(hook.result.current.state).toBe("failed");
    expect(hook.result.current.error).toBe("LIVEKIT_URL: required for browser voice calls is not set (voice_unavailable)");
    expect(FakeRoom.instances).toHaveLength(0);
  });

  it("unmount disconnects a live room (fails if leaving the page keeps the mic and call open)", async () => {
    const hook = await started();
    hook.unmount();
    await waitFor(() => expect(latestRoom().disconnectCount).toBe(1));
  });
});

describe("useRoomCall cancellation during setup", () => {
  function deferredTicket() {
    let resolve: (ticket: { room_name: string; participant_token: string; livekit_url: string; permit_id: string | null; agent_wait_seconds: number }) => void = () => undefined;
    startMock.mockReturnValue(new Promise((done) => { resolve = done; }));
    return () => resolve({ room_name: "sim-1", participant_token: "jwt", livekit_url: "wss://lk.test", permit_id: null, agent_wait_seconds: 30 });
  }

  it("hang up before the ticket arrives never joins or opens the mic (fails if Hang up during Connecting is ignored)", async () => {
    const resolveTicket = deferredTicket();
    const hook = renderHook(() => useRoomCall());
    let starting: Promise<void> = Promise.resolve();
    act(() => { starting = hook.result.current.start("98200"); });
    await act(async () => hook.result.current.hangUp());
    expect(hook.result.current.state).toBe("ended");
    await act(async () => { resolveTicket(); await starting; });
    expect(FakeRoom.instances).toHaveLength(0);
    expect(hook.result.current.state).toBe("ended");
  });

  it("unmount before the ticket arrives never joins or opens the mic (fails if leaving the page leaks a call with a hot mic)", async () => {
    const resolveTicket = deferredTicket();
    const hook = renderHook(() => useRoomCall());
    let starting: Promise<void> = Promise.resolve();
    act(() => { starting = hook.result.current.start("98200"); });
    hook.unmount();
    await act(async () => { resolveTicket(); await starting; });
    expect(FakeRoom.instances).toHaveLength(0);
  });

  it("hang up while joining stops capture before publication (fails if a dead call keeps the microphone)", async () => {
    let finishConnect: () => void = () => undefined;
    vi.spyOn(FakeRoom.prototype, "connect").mockImplementation(function (this: FakeRoom) {
      return new Promise<void>((done) => { finishConnect = done; });
    });
    const hook = renderHook(() => useRoomCall());
    let starting: Promise<void> = Promise.resolve();
    await act(async () => { starting = hook.result.current.start("98200"); });
    await act(async () => hook.result.current.hangUp());
    await act(async () => { finishConnect(); await starting; });
    const room = latestRoom();
    expect(room.localParticipant.publishTrack).not.toHaveBeenCalled();
    expect(microphone.stop).toHaveBeenCalled();
    expect(room.disconnectCount).toBeGreaterThanOrEqual(1);
    expect(hook.result.current.state).toBe("ended");
  });

  it("a late disconnect from an earlier room doesn't end the next call (fails if calls share state)", async () => {
    const hook = await started();
    const first = latestRoom();
    act(() => { first.agentSets({ call_status: "declined" }); });
    await act(async () => hook.result.current.start("98201"));
    const second = latestRoom();
    act(() => { second.agentSets({ call_id: "call-2", call_status: "answered" }); });
    act(() => first.emit(RoomEvent.Disconnected));
    expect(hook.result.current.state).toBe("in_call");
    expect(hook.result.current.callId).toBe("call-2");
  });

  it("hang up while joining ends quietly when connect rejects as cancelled (fails if a deliberate hang-up shows a join failure)", async () => {
    // livekit-client 2.23 rejects the pending connect() when disconnect() cancels it.
    let rejectConnect: (error: Error) => void = () => undefined;
    vi.spyOn(FakeRoom.prototype, "connect").mockImplementation(function (this: FakeRoom) {
      return new Promise<void>((_, reject) => { rejectConnect = reject; });
    });
    vi.spyOn(FakeRoom.prototype, "disconnect").mockImplementation(async function (this: FakeRoom) {
      this.disconnectCount += 1;
      rejectConnect(new Error("Client initiated disconnect"));
      this.emit(RoomEvent.Disconnected);
    });
    const hook = renderHook(() => useRoomCall());
    let starting: Promise<void> = Promise.resolve();
    await act(async () => { starting = hook.result.current.start("98200"); });
    await act(async () => { await hook.result.current.hangUp(); await starting; });
    expect(hook.result.current.state).toBe("ended");
    expect(hook.result.current.error).toBeNull();
    expect(latestRoom().localParticipant.publishTrack).not.toHaveBeenCalled();
  });

  it("a ticket error after a hang-up stays ended (fails if a cancelled call reports the API's failure)", async () => {
    let rejectTicket: (error: Error) => void = () => undefined;
    startMock.mockReturnValue(new Promise((_, reject) => { rejectTicket = reject; }));
    const hook = renderHook(() => useRoomCall());
    let starting: Promise<void> = Promise.resolve();
    act(() => { starting = hook.result.current.start("98200"); });
    await act(async () => hook.result.current.hangUp());
    await act(async () => { rejectTicket(new Error("network down")); await starting; });
    expect(hook.result.current.state).toBe("ended");
    expect(hook.result.current.error).toBeNull();
  });

  it("a genuine join failure still shows failed (fails if the cancel guard swallows real errors)", async () => {
    vi.spyOn(FakeRoom.prototype, "connect").mockRejectedValue(new Error("could not establish signal connection"));
    const hook = renderHook(() => useRoomCall());
    await act(async () => hook.result.current.start("98200"));
    expect(hook.result.current.state).toBe("failed");
    expect(hook.result.current.error).toBe("Couldn't join the call: could not establish signal connection");
    expect(latestRoom().localParticipant.publishTrack).not.toHaveBeenCalled();
  });

  describe("bounded setup and pending tickets (Plan 3d Task 6)", () => {
    const guarded = { room_name: "sim-1", participant_token: "jwt", livekit_url: "wss://lk.test", permit_id: "p-1", agent_wait_seconds: 2 };

    afterEach(() => {
      vi.useRealTimers();
    });

    it("gives up when no agent joins and cancels the pending ticket (fails if the tester waits forever, L85)", async () => {
      vi.useFakeTimers();
      startMock.mockResolvedValue(guarded);
      const hook = await started();
      expect(hook.result.current.state).toBe("ringing_agent");
      await act(async () => { await vi.advanceTimersByTimeAsync(1999); });
      expect(hook.result.current.state).toBe("ringing_agent"); // not before the configured wait
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      expect(hook.result.current.state).toBe("failed");
      expect(hook.result.current.error).toBe(AGENT_NEVER_JOINED_MESSAGE);
      expect(latestRoom().disconnectCount).toBe(1);
      expect(cancelMock).toHaveBeenCalledWith("p-1");
      expect(startMock).toHaveBeenCalledTimes(1); // no automatic paid retry
      act(() => { latestRoom().agentSets({ call_id: "late", call_status: "answered" }); });
      expect(hook.result.current.state).toBe("failed"); // a late agent can't revive it
    });

    it("an answered call keeps going past the wait and is never cancelled (fails if the timer cuts a real call)", async () => {
      vi.useFakeTimers();
      startMock.mockResolvedValue(guarded);
      const hook = await started();
      act(() => { latestRoom().agentSets({ call_id: "call-1", call_status: "answered" }); });
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(hook.result.current.state).toBe("in_call");
      await act(async () => hook.result.current.hangUp());
      expect(cancelMock).not.toHaveBeenCalled();
    });

    it("hanging up before the agent joins cancels the pending ticket (fails if a given-up ticket holds capacity)", async () => {
      startMock.mockResolvedValue(guarded);
      const hook = await started();
      await act(async () => hook.result.current.hangUp());
      expect(cancelMock).toHaveBeenCalledWith("p-1");
    });

    it("a ticket that arrives after the hang-up is cancelled and never joined (fails if a late ticket starts a call)", async () => {
      let deliver: (ticket: typeof guarded) => void = () => undefined;
      startMock.mockReturnValue(new Promise((resolve) => { deliver = resolve; }));
      const hook = renderHook(() => useRoomCall());
      let starting: Promise<void> = Promise.resolve();
      act(() => { starting = hook.result.current.start("98200"); });
      await act(async () => hook.result.current.hangUp());
      await act(async () => { deliver(guarded); await starting; });
      expect(FakeRoom.instances).toHaveLength(0);
      expect(cancelMock).toHaveBeenCalledWith("p-1");
      expect(hook.result.current.state).toBe("ended");
    });

    it("without guardrails (no permit) nothing is cancelled", async () => {
      const hook = await started();
      await act(async () => hook.result.current.hangUp());
      expect(cancelMock).not.toHaveBeenCalled();
    });

    it("a failed cancellation doesn't change what the tester sees (fails if the hang-up shows an error)", async () => {
      startMock.mockResolvedValue(guarded);
      cancelMock.mockRejectedValue(new ApiError(503, "admission_unavailable", "down"));
      const hook = await started();
      await act(async () => hook.result.current.hangUp());
      expect(hook.result.current.state).toBe("ended");
      expect(hook.result.current.error).toBeNull();
    });
  });

  it("a busy demo's refusal shows the wait and opens no room (fails if a 429 voice start reads as a crash or joins anyway)", async () => {
    startMock.mockRejectedValue(new ApiError(429, "call_capacity_exceeded", "every call slot is in use", 9));
    const hook = renderHook(() => useRoomCall());
    await act(async () => hook.result.current.start("98200"));
    expect(hook.result.current.state).toBe("failed");
    expect(hook.result.current.error).toBe("The demo is busy. Try again in 9 seconds.");
    expect(FakeRoom.instances).toHaveLength(0);
    expect(startMock).toHaveBeenCalledTimes(1);
  });
});


describe("echo-cancelled capture before greeting", () => {
  it("waits for active echo cancellation before joining (fails if greeting playback races microphone setup)", async () => {
    let finishCapture: (track: LocalAudioTrack) => void = () => undefined;
    captureMock.mockReturnValue(new Promise((resolve) => { finishCapture = resolve; }));
    const hook = renderHook(() => useRoomCall());
    let starting: Promise<void> = Promise.resolve();
    await act(async () => { starting = hook.result.current.start("98200"); });
    expect(latestRoom().connectedTo).toBeNull();
    await act(async () => { finishCapture(microphone as unknown as LocalAudioTrack); await starting; });
    expect(latestRoom().connectedTo).not.toBeNull();
  });

  it.each([false, undefined])("refuses ineffective echo cancellation %s (fails if an unprocessed mic silently feeds STT)", async (echoCancellation) => {
    microphone.mediaStreamTrack.getSettings = () => ({ echoCancellation });
    const hook = await started();
    expect(hook.result.current.state).toBe("failed");
    expect(hook.result.current.error).toContain("Echo cancellation is unavailable");
    expect(latestRoom().connectedTo).toBeNull();
    expect(latestRoom().localParticipant.publishTrack).not.toHaveBeenCalled();
    expect(microphone.stop).toHaveBeenCalled();
  });

  it("stops a microphone granted after hang-up (fails if permission approval revives a cancelled call)", async () => {
    let finishCapture: (track: LocalAudioTrack) => void = () => undefined;
    captureMock.mockReturnValue(new Promise((resolve) => { finishCapture = resolve; }));
    const hook = renderHook(() => useRoomCall());
    let starting: Promise<void> = Promise.resolve();
    await act(async () => { starting = hook.result.current.start("98200"); });
    await act(async () => hook.result.current.hangUp());
    await act(async () => { finishCapture(microphone as unknown as LocalAudioTrack); await starting; });
    expect(microphone.stop).toHaveBeenCalled();
    expect(latestRoom().connectedTo).toBeNull();
    expect(hook.result.current.state).toBe("ended");
  });
});

it("selects peer-connection echo cancellation when advertised (fails if supported remote playback gets only the generic mode)", async () => {
  microphone.mediaStreamTrack.getCapabilities = () => ({ echoCancellation: [true, false, "remote-only"] } as unknown as MediaTrackCapabilities);
  const hook = await started();
  expect(microphone.mediaStreamTrack.applyConstraints).toHaveBeenCalledWith({ echoCancellation: { ideal: "remote-only" } });
  expect(hook.result.current.state).toBe("ringing_agent");
});

it("releases capture if selecting an advertised mode fails (fails if microphone setup errors leak a live mic)", async () => {
  microphone.mediaStreamTrack.getCapabilities = () => ({ echoCancellation: ["remote-only"] } as unknown as MediaTrackCapabilities);
  microphone.mediaStreamTrack.applyConstraints.mockRejectedValue(new DOMException("Mode unavailable", "OverconstrainedError"));
  const hook = await started();
  expect(hook.result.current.state).toBe("failed");
  expect(microphone.stop).toHaveBeenCalled();
  expect(latestRoom().connectedTo).toBeNull();
});
