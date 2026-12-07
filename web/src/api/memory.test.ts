import { beforeEach, describe, expect, it, vi } from "vitest";

import { confirmReplacement, deleteRule, forgetNumber, previewSpeech, updateNameToken } from "./memory";

const API_URL = "http://api.test";
const fetchMock = vi.fn<typeof fetch>();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubEnv("NEXT_PUBLIC_API_URL", API_URL);
  vi.stubGlobal("fetch", fetchMock);
});

describe("memory API", () => {
  it("sends deletes, forgets and token fixes to their routes (fails if a write goes to the wrong path)", async () => {
    fetchMock.mockImplementation(() => Promise.resolve(new Response(null, { status: 204 })));
    await deleteRule("rule-1");
    await forgetNumber("+919990000401");
    await updateNameToken("rahul", { devanagari: null, spoken_form: "Raahul" });
    expect(fetchMock.mock.calls.map(([url, init]) => [url, init?.method])).toEqual([
      [`${API_URL}/api/rules/rule-1`, "DELETE"],
      [`${API_URL}/api/memory/numbers/%2B919990000401`, "DELETE"],
      [`${API_URL}/api/memory/name-tokens/rahul`, "PUT"],
    ]);
  });

  it("validates the confirm-replacement pair (fails if a malformed response is shown as applied)", async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ rule: { rule_id: "x" } }), { status: 200 }));
    await expect(confirmReplacement("x")).rejects.toMatchObject({ error: "bad_response" });
  });

  it("returns preview audio as a blob and refuses a non-audio body (fails if JSON or HTML is played as sound)", async () => {
    fetchMock.mockResolvedValueOnce(new Response("RIFF", { status: 200, headers: { "Content-Type": "audio/wav" } }));
    const audio = await previewSpeech("Asha");
    expect(audio.size).toBe(4);
    fetchMock.mockResolvedValueOnce(new Response("<html>", { status: 200, headers: { "Content-Type": "text/html" } }));
    await expect(previewSpeech("Asha")).rejects.toMatchObject({ error: "bad_response" });
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ error: "speech_unavailable", detail: "CARTESIA_API_KEY: not set" }), { status: 503 }),
    );
    await expect(previewSpeech("Asha")).rejects.toMatchObject({ status: 503, detail: "CARTESIA_API_KEY: not set" });
  });
});
