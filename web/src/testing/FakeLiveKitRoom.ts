// livekit-client's Room, faked at the module boundary: tests drive room events by hand.
import { RoomEvent, Track } from "livekit-client";
import { vi } from "vitest";

type Listener = (...args: unknown[]) => void;

export class FakeRemoteParticipant {
  identity: string;
  attributes: Record<string, string>;
  constructor(identity: string, attributes: Record<string, string> = {}) {
    this.identity = identity;
    this.attributes = attributes;
  }
}

export class FakeAudioTrack {
  readonly kind = Track.Kind.Audio;
  readonly attached: HTMLMediaElement[] = [];
  detachCount = 0;
  volume = 1; // what setVolume last set (RemoteAudioTrack's default is full volume)
  setVolume(volume: number): void {
    this.volume = volume;
  }
  attach(): HTMLMediaElement {
    const element = document.createElement("audio");
    this.attached.push(element);
    return element;
  }
  detach(): HTMLMediaElement[] {
    this.detachCount += 1;
    return this.attached;
  }
}

export class FakeRoom {
  static instances: FakeRoom[] = [];
  readonly listeners = new Map<string, Listener[]>();
  readonly remoteParticipants = new Map<string, FakeRemoteParticipant>();
  connectedTo: { url: string; token: string } | null = null;
  connectError: Error | null = null;
  micError: Error | null = null;
  disconnectCount = 0;
  readonly localParticipant = {
    publishTrack: vi.fn(async () => {
      if (this.micError) throw this.micError;
    }),
    microphoneEnabled: false,
    setMicrophoneEnabled: vi.fn(async (enabled: boolean) => {
      if (this.micError) throw this.micError;
      this.localParticipant.microphoneEnabled = enabled;
      return undefined;
    }),
  };

  constructor() {
    FakeRoom.instances.push(this);
  }

  on(event: string, listener: Listener): this {
    this.listeners.set(event, [...(this.listeners.get(event) ?? []), listener]);
    return this;
  }

  emit(event: string, ...args: unknown[]): void {
    for (const listener of this.listeners.get(event) ?? []) listener(...args);
  }

  async connect(url: string, token: string): Promise<void> {
    if (this.connectError) throw this.connectError;
    this.connectedTo = { url, token };
  }

  async disconnect(): Promise<void> {
    this.disconnectCount += 1;
    this.emit(RoomEvent.Disconnected);
  }

  /** The agent joins and announces attributes, as the worker does after open(). */
  agentSets(attributes: Record<string, string>): FakeRemoteParticipant {
    const agent = this.remoteParticipants.get("agent") ?? new FakeRemoteParticipant("agent");
    this.remoteParticipants.set("agent", agent);
    agent.attributes = { ...agent.attributes, ...attributes };
    this.emit(RoomEvent.ParticipantAttributesChanged, attributes, agent);
    return agent;
  }
}

export function latestRoom(): FakeRoom {
  const room = FakeRoom.instances.at(-1);
  if (!room) throw new Error("livekit Room: none created by the test");
  return room;
}
