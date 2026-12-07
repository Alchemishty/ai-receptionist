import { beforeEach, describe, expect, it, vi } from "vitest";

import { cancelVoiceTicket, startVoiceCall } from "./simulator";

const API_URL = "http://api.test";
const fetchMock = vi.fn<typeof fetch>();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubEnv("NEXT_PUBLIC_API_URL", API_URL);
  vi.stubGlobal("fetch", fetchMock);
});

describe("simulator API: call capacity (Plan 3d Task 4)", () => {
  it("keeps the ticket's permit (fails if the browser can't later cancel a pending ticket)", async () => {
    fetchMock.mockResolvedValue(
      new Response(
        JSON.stringify({ room_name: "sim-1", participant_token: "jwt", livekit_url: "wss://lk.test", permit_id: "p-1", agent_wait_seconds: 30 }),
        { status: 201 },
      ),
    );
    expect((await startVoiceCall("98200")).permit_id).toBe("p-1");
  });

  it("posts the cancel to the permit's route and validates the answer (fails if a malformed reply is trusted)", async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ cancelled: true }), { status: 200 }));
    await expect(cancelVoiceTicket("p/1")).resolves.toEqual({ cancelled: true });
    expect(fetchMock.mock.calls[0]?.[0]).toBe(`${API_URL}/api/simulator/voice-calls/p%2F1/cancel`);
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe("POST");
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ cancelled: "yes" }), { status: 200 }));
    await expect(cancelVoiceTicket("p-1")).rejects.toMatchObject({ error: "bad_response" });
  });
});
