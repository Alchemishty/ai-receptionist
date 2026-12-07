// Browser EventSource test driver: no network; each mounted hook owns one connection.
import { vi } from "vitest";

export class FakeEventSource extends EventTarget {
  static instances: FakeEventSource[] = [];
  readonly url: string;
  isClosed = false;

  constructor(url: string) {
    super();
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  emit(type: string, payload: unknown = {}) {
    this.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(payload) }));
  }

  close() { this.isClosed = true; }
}

export function installFakeEventSource() {
  FakeEventSource.instances = [];
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubEnv("NEXT_PUBLIC_API_URL", "http://api.test/");
}

export function latestEventSource(): FakeEventSource {
  const source = FakeEventSource.instances.at(-1);
  if (!source) throw new Error("EventSource: no subscription created by the test");
  return source;
}
